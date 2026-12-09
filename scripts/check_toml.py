# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Check or format TOML files offline using the SHA-256-verified taplo binary."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

EMPTY_SCHEMA_JSON = "{}\n"
INSTALL_HOOKS_SCRIPT = Path(__file__).resolve().with_name("install_hooks.py")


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


def run_toml_check(cwd: Path, *, taplo_bin: str | None = None) -> None:
    """Verify TOML formatting and lint rules using an offline empty override schema.

    Raises:
        RuntimeError: If verification, formatting, or linting fails.
    """
    taplo = taplo_bin or _resolve_verified_taplo()
    env, config_args = _taplo_env_and_config_args(cwd)

    fmt_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  verified taplo executable, fixed args, no shell
        [taplo, "format", "--check", *config_args],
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
            [taplo, "lint", *config_args, "--schema", empty_schema.resolve().as_uri()],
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
    try:
        if args.format:
            run_toml_format(cwd)
        else:
            run_toml_check(cwd)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
