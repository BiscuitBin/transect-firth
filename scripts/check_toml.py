# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Check or format TOML files offline using the SHA-256-verified taplo binary."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EMPTY_SCHEMA_JSON = "{}\n"
SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
BATCH_SIZE = 200
SECRET_HOOK_IDS = ("gitleaks", "detect-private-key")
_TAPLO_GLOB_METACHARS = frozenset("*?[]{}")
INSTALL_HOOKS_SCRIPT = Path(__file__).resolve().with_name("install_hooks.py")


def _resolve_tool(name: str) -> str:
    """Resolve an executable from the active Python environment before falling back to PATH.

    Returns:
        Absolute path to the requested executable.

    Raises:
        RuntimeError: If the executable cannot be found.
    """
    sibling = Path(sys.executable).parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"toml-check: executable not found: {name}"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def _resolve_verified_taplo() -> str:
    """Resolve and SHA-256-verify the cached `taplo` binary via `scripts/install_hooks.py`.

    Returns:
        Absolute path to the verified `taplo` executable.

    Raises:
        RuntimeError: If the verified `taplo` binary is missing or fails checksum verification.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  current python interpreter, fixed script path, no shell
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--verify-taplo", "--print-path"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        msg = detail or f"toml-check: taplo verification failed with exit code {proc.returncode}"
        raise RuntimeError(msg)
    resolved = proc.stdout.strip()
    if not resolved:
        msg = "toml-check: taplo verification returned an empty path"
        raise RuntimeError(msg)
    return resolved


def _taplo_env_and_config_args(cwd: Path) -> tuple[dict[str, str], list[str]]:
    """Build an isolated environment and explicit config args for `taplo`.

    Returns:
        Tuple of `(sanitized_env, config_cli_args)` isolating `TAPLO_CONFIG` and parent discovery.
    """
    env = os.environ.copy()
    env.pop("TAPLO_CONFIG", None)
    repo_config = cwd / "taplo.toml"
    if repo_config.is_file():
        return (env, ["--config", str(repo_config)])
    return (env, ["--no-auto-config"])


def _normalize_cli_path(rel_path: str) -> str:
    """Prefix leading-dash paths with `./` so `taplo` never parses them as flags.

    Returns:
        Safe relative path string.
    """
    return f"./{rel_path}" if rel_path.startswith("-") else rel_path


def _list_git_paths(cwd: Path, *git_args: str) -> list[str]:
    """List existing regular files from Git preserving active commit-hook index vars.

    Returns:
        Sorted list of existing regular repo-relative file paths.

    Raises:
        RuntimeError: If the Git command fails.
    """
    git_bin = _resolve_tool("git")
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *git_args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"toml-check: git {' '.join(git_args)} failed: {detail}"
        raise RuntimeError(msg)
    paths = sorted({os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry})
    return [path for path in paths if not (cwd / path).is_symlink() and (cwd / path).is_file()]


def _prescan_toml_secrets(cwd: Path, files: list[str]) -> None:
    """Run redacted `gitleaks` and `detect-private-key` over `files` using explicit root config.

    Raises:
        RuntimeError: If secret scanning detects a leak or fails.
    """
    if not files:
        return
    config_path = cwd / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "toml-check: missing .pre-commit-config.yaml for secret pre-scan"
        raise RuntimeError(msg)
    prek_bin = _resolve_tool("prek")
    env = os.environ.copy()
    env.pop("GITLEAKS_CONFIG", None)
    env.pop("GITLEAKS_CONFIG_TOML", None)
    env.pop(SCOPE_ENV_VAR, None)
    env["UV_OFFLINE"] = "1"

    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [_normalize_cli_path(path) for path in files[start : start + BATCH_SIZE]]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, explicit config and batch, no shell
                [prek_bin, "run", "--config", str(config_path), hook_id, "--files", *batch],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                msg = (
                    f"toml-check: secret pre-scan ({hook_id}) "
                    f"failed with exit code {proc.returncode}"
                )
                raise RuntimeError(msg)


def _scoped_toml_targets(cwd: Path, scope: str) -> list[str] | None:
    """Resolve explicit TOML targets for hook scopes, or `None` for full-repo checking.

    Returns:
        List of relative `.toml` paths when scoped, or `None` for full-repo checking.
    """
    if scope not in {"staged", "tracked", "tracked-prescan"}:
        return None
    if scope == "staged":
        staged = _list_git_paths(
            cwd,
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
        )
        if "taplo.toml" in staged:
            targets = [
                path
                for path in _list_git_paths(cwd, "ls-files", "-z", "--cached")
                if path.endswith(".toml")
            ]
            _prescan_toml_secrets(cwd, targets)
            return targets
        return [path for path in staged if path.endswith(".toml")]
    targets = [
        path
        for path in _list_git_paths(cwd, "ls-files", "-z", "--cached")
        if path.endswith(".toml")
    ]
    if scope == "tracked-prescan":
        _prescan_toml_secrets(cwd, targets)
    return targets


def run_toml_format(cwd: Path, *, taplo_bin: str | None = None) -> None:
    """Format TOML files using the repository's `taplo.toml` without ambient overrides.

    Raises:
        RuntimeError: If verification or formatting fails.
    """
    taplo = taplo_bin or _resolve_verified_taplo()
    env, config_args = _taplo_env_and_config_args(cwd)

    fmt_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified taplo executable, fixed args, no shell
        [taplo, "format", *config_args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if fmt_proc.returncode != 0:
        msg = f"toml-check: taplo format failed with exit code {fmt_proc.returncode}"
        raise RuntimeError(msg)


def _validate_scoped_toml_paths(targets: list[str]) -> None:
    """Reject TOML paths with glob metacharacters that `taplo 0.10.0` would expand after `--`.

    Raises:
        RuntimeError: If any target path contains a glob metacharacter.
    """
    for rel_path in targets:
        if any(char in _TAPLO_GLOB_METACHARS for char in rel_path):
            msg = (
                "toml-check: refusing TOML path containing glob metacharacter(s) "
                f"(taplo expands CLI globs): {rel_path}"
            )
            raise RuntimeError(msg)


def run_toml_check(
    cwd: Path,
    *,
    taplo_bin: str | None = None,
    scope: str = "",
) -> None:
    """Verify TOML formatting and lint rules using an offline empty override schema.

    Raises:
        RuntimeError: If verification, formatting, or linting fails.
    """
    targets = _scoped_toml_targets(cwd, scope)
    if targets is not None:
        if not targets:
            return
        _validate_scoped_toml_paths(targets)

    taplo = taplo_bin or _resolve_verified_taplo()
    env, config_args = _taplo_env_and_config_args(cwd)
    file_args = (
        ["--", *(_normalize_cli_path(path) for path in targets)] if targets is not None else []
    )

    fmt_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified taplo executable, fixed args, no shell
        [taplo, "format", "--check", *config_args, *file_args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if fmt_proc.returncode != 0:
        msg = f"toml-check: taplo format --check failed with exit code {fmt_proc.returncode}"
        raise RuntimeError(msg)

    # taplo 0.10.0 still honours `#:schema` and `$schema` under `--no-schema`
    # (`add_from_document` at priority 75/70), which attempts network fetches.
    # Passing an empty local schema via `--schema` assigns priority 999, overriding document
    # schemas and builtins completely offline while keeping `taplo.toml` verbatim and retaining
    # syntax and duplicate-key checks.
    with tempfile.TemporaryDirectory(prefix="transect-firth-taplo-") as tmp_dir:
        empty_schema = Path(tmp_dir) / "empty-schema.json"
        empty_schema.write_text(EMPTY_SCHEMA_JSON, encoding="utf-8")
        lint_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified taplo executable, local schema URI, no shell
            [taplo, "lint", *config_args, "--schema", empty_schema.resolve().as_uri(), *file_args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if lint_proc.returncode != 0:
            msg = f"toml-check: taplo lint failed with exit code {lint_proc.returncode}"
            raise RuntimeError(msg)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check or format TOML files offline using the verified taplo binary.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Optional directory to run taplo in (defaults to current working directory).",
    )
    parser.add_argument(
        "--format",
        action="store_true",
        help="Format TOML files in place instead of checking.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run TOML formatting or schema-isolated lint checks.

    Returns:
        Zero on success, or 1 if verification, formatting, or linting fails.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    cwd = (args.cwd or Path.cwd()).resolve()
    if args.cwd is not None:
        scope = ""
    else:
        scope = os.environ.get(SCOPE_ENV_VAR, "").strip()
        if not scope and os.environ.get("PRE_COMMIT") == "1":
            scope = "tracked-prescan"
    try:
        if args.format:
            run_toml_format(cwd)
        else:
            run_toml_check(cwd, scope=scope)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
