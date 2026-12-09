# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run `alliumpy gate` using the shared policy in `docs/specs/spec-gate.toml`."""

import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "docs" / "specs" / "spec-gate.toml"
SEVERITIES: tuple[str, ...] = ("error", "warning", "info")
SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
SECRET_HOOK_IDS: tuple[str, ...] = ("gitleaks", "detect-private-key")
BATCH_SIZE = 200
_FALSY_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})


@dataclass(frozen=True)
class SpecGateConfig:
    """Shared Allium specification gate policy and pinned `alliumpy` versions."""

    fail_on: str
    fail_on_findings: bool
    specs_dir: str
    distribution_version: str
    allium_version: str


def _require_non_empty_str(table: dict[str, object], key: str, source: Path) -> str:
    value = table.get(key)
    if not isinstance(value, str):
        msg = f"spec-gate: expected string for {key!r} in {source}"
        raise TypeError(msg)
    if not value.strip():
        msg = f"spec-gate: expected non-empty string for {key!r} in {source}"
        raise ValueError(msg)
    return value.strip()


def failing_severities(threshold: str) -> frozenset[str]:
    """Return every diagnostic severity at or above `threshold`.

    Returns:
        Frozen set of severity names that fail under `threshold`.

    Raises:
        ValueError: If `threshold` is not one of `SEVERITIES`.
    """
    if threshold not in SEVERITIES:
        msg = f"spec-gate: unknown severity threshold {threshold!r}; expected one of {SEVERITIES}"
        raise ValueError(msg)
    return frozenset(SEVERITIES[: SEVERITIES.index(threshold) + 1])


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> SpecGateConfig:
    """Load and validate the shared policy and version record from TOML.

    Returns:
        Validated `SpecGateConfig` loaded from `config_path`.

    Raises:
        TypeError: If expected tables or fields have the wrong TOML type.
    """
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    policy = raw.get("policy")
    alliumpy_cfg = raw.get("alliumpy")
    if not isinstance(policy, dict) or not isinstance(alliumpy_cfg, dict):
        msg = f"spec-gate: missing [policy] or [alliumpy] table in {config_path}"
        raise TypeError(msg)

    fail_on = _require_non_empty_str(policy, "fail_on", config_path)
    failing_severities(fail_on)

    fail_on_findings = policy.get("fail_on_findings")
    if not isinstance(fail_on_findings, bool):
        msg = f"spec-gate: expected boolean for 'fail_on_findings' in {config_path}"
        raise TypeError(msg)

    specs_dir = _require_non_empty_str(policy, "specs_dir", config_path)
    distribution_version = _require_non_empty_str(
        alliumpy_cfg,
        "distribution_version",
        config_path,
    )
    allium_version = _require_non_empty_str(alliumpy_cfg, "allium_version", config_path)

    return SpecGateConfig(
        fail_on=fail_on,
        fail_on_findings=fail_on_findings,
        specs_dir=specs_dir,
        distribution_version=distribution_version,
        allium_version=allium_version,
    )


def select_output_format(env: Mapping[str, str]) -> str:
    """Select `github` when `GITHUB_ACTIONS` is set to a truthy value, otherwise `text`.

    Returns:
        `"github"` under GitHub Actions, else `"text"`.
    """
    raw = env.get("GITHUB_ACTIONS", "").strip().lower()
    return "github" if raw not in _FALSY_ENV_VALUES else "text"


def build_gate_command(
    alliumpy_bin: str,
    config: SpecGateConfig,
    paths: Sequence[str],
    *,
    output_format: str,
) -> list[str]:
    """Build the `alliumpy gate` command line with explicit policy flags and target paths.

    Returns:
        Argument vector ready for `subprocess.run`.
    """
    effective_paths = list(paths)
    if effective_paths and effective_paths[0] == "--":
        effective_paths = effective_paths[1:]
    targets = effective_paths or [config.specs_dir]

    cmd = [
        alliumpy_bin,
        "gate",
        "--fail-on",
        config.fail_on,
    ]
    if config.fail_on_findings:
        cmd.append("--fail-on-findings")
    cmd.extend(["--format", output_format, "--", *targets])
    return cmd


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
        msg = f"spec-gate: executable not found: {name}"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def _normalize_cli_path(rel_path: str) -> str:
    return f"./{rel_path}" if rel_path.startswith("-") else rel_path


def _list_git_paths(cwd: Path, *git_args: str) -> set[str]:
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
        msg = f"spec-gate: git {' '.join(git_args)} failed: {detail}"
        raise RuntimeError(msg)
    return {os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry}


def _collect_readable_specs(repo_root: Path, specs_dir: Path) -> list[str]:
    """Collect readable `.allium` files under `specs_dir` for commit-hook secret pre-scanning.

    Returns:
        Sorted list of repo-relative readable `.allium` file paths.
    """
    if not specs_dir.is_dir():
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(specs_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for name in filenames:
            if not name.endswith(".allium"):
                continue
            candidate = current / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if not os.access(candidate, os.R_OK):
                continue
            found.append(candidate.relative_to(repo_root).as_posix())
    return sorted(found)


def _prescan_unscanned_specs(repo_root: Path, specs_dir: str, scope: str) -> None:
    """Pre-scan `.allium` files under `specs_dir` not already scanned by earlier commit hooks.

    Raises:
        RuntimeError: If secret scanning detects a leak or fails.
    """
    spec_files = _collect_readable_specs(repo_root, repo_root / specs_dir)
    if not spec_files:
        return

    if scope == "staged":
        already_scanned = _list_git_paths(
            repo_root,
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
        )
    else:
        already_scanned = _list_git_paths(repo_root, "ls-files", "-z", "--cached")

    pending = [path for path in spec_files if path not in already_scanned]
    if not pending:
        return

    config_path = repo_root / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "spec-gate: missing .pre-commit-config.yaml for secret pre-scan"
        raise RuntimeError(msg)

    prek_bin = _resolve_tool("prek")
    env = os.environ.copy()
    env.pop("GITLEAKS_CONFIG", None)
    env.pop("GITLEAKS_CONFIG_TOML", None)
    env.pop(SCOPE_ENV_VAR, None)
    env["UV_OFFLINE"] = "1"

    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(pending), BATCH_SIZE):
            batch = [_normalize_cli_path(path) for path in pending[start : start + BATCH_SIZE]]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, explicit config and file batch, no shell
                [prek_bin, "run", "--config", str(config_path), hook_id, "--files", *batch],
                cwd=repo_root,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if proc.returncode != 0:
                msg = (
                    f"spec-gate: secret pre-scan ({hook_id}) "
                    f"failed with exit code {proc.returncode}"
                )
                raise RuntimeError(msg)


def run_spec_gate(
    paths: Sequence[str],
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Invoke `alliumpy gate` with the shared policy and return its exit status unmasked.

    Returns:
        Exact exit code returned by `alliumpy gate` (or 1/2 on pre-scan/config error).
    """
    active_env = os.environ if env is None else env
    work_dir = REPO_ROOT if cwd is None else cwd
    try:
        config = load_config(config_path)
        alliumpy_bin = _resolve_tool("alliumpy")
    except (OSError, tomllib.TOMLDecodeError, TypeError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    scope = active_env.get(SCOPE_ENV_VAR, "").strip()
    if not paths and (scope in {"staged", "tracked"} or active_env.get("PRE_COMMIT") == "1"):
        try:
            _prescan_unscanned_specs(work_dir, config.specs_dir, scope)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1

    output_format = select_output_format(active_env)
    cmd = build_gate_command(alliumpy_bin, config, paths, output_format=output_format)
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved alliumpy executable, explicit policy args, no shell
        cmd,
        cwd=work_dir,
        check=False,
    )
    return proc.returncode


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `just spec-gate`.

    Returns:
        Exit status from `alliumpy gate`, passed through unmasked.
    """
    raw_paths = list(sys.argv[1:] if argv is None else argv)
    return run_spec_gate(raw_paths)


if __name__ == "__main__":
    raise SystemExit(main())
