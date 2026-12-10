# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run `alliumpy gate` using the shared policy in `docs/specs/spec-gate.toml`."""

import os
import shutil
import subprocess
import sys
import tomllib
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SPECS_DIR = "docs/specs"
DEFAULT_CONFIG_PATH = REPO_ROOT / "docs" / "specs" / "spec-gate.toml"
SEVERITIES: tuple[str, ...] = ("error", "warning", "info")
SCOPE_ENV_VAR = "TRANSECT_FIRTH_HOOK_SCOPE"
SECRET_HOOK_IDS: tuple[str, ...] = ("gitleaks", "detect-private-key")
BATCH_SIZE = 200
_ALLOWED_POLICY_KEYS = frozenset({"fail_on", "fail_on_findings"})
_ALLOWED_ALLIUMPY_KEYS = frozenset({"distribution_version", "allium_version"})
_FALSY_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})
_PRESCAN_STRIP_VARS: tuple[str, ...] = (
    "GITLEAKS_CONFIG",
    "GITLEAKS_CONFIG_TOML",
    SCOPE_ENV_VAR,
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
)


@dataclass(frozen=True)
class SpecGateConfig:
    """Shared Allium specification gate policy and pinned `alliumpy` versions."""

    fail_on: str
    fail_on_findings: bool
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
        ValueError: If unexpected keys appear in `[policy]` or `[alliumpy]`.
    """
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    policy = raw.get("policy")
    alliumpy_cfg = raw.get("alliumpy")
    if not isinstance(policy, dict) or not isinstance(alliumpy_cfg, dict):
        msg = f"spec-gate: missing [policy] or [alliumpy] table in {config_path}"
        raise TypeError(msg)

    extra_policy = sorted(set(policy) - _ALLOWED_POLICY_KEYS)
    if extra_policy:
        msg = f"spec-gate: unexpected [policy] key(s) in {config_path}: {extra_policy}"
        raise ValueError(msg)
    extra_alliumpy = sorted(set(alliumpy_cfg) - _ALLOWED_ALLIUMPY_KEYS)
    if extra_alliumpy:
        msg = f"spec-gate: unexpected [alliumpy] key(s) in {config_path}: {extra_alliumpy}"
        raise ValueError(msg)

    fail_on = _require_non_empty_str(policy, "fail_on", config_path)
    failing_severities(fail_on)

    fail_on_findings = policy.get("fail_on_findings")
    if not isinstance(fail_on_findings, bool):
        msg = f"spec-gate: expected boolean for 'fail_on_findings' in {config_path}"
        raise TypeError(msg)

    distribution_version = _require_non_empty_str(
        alliumpy_cfg,
        "distribution_version",
        config_path,
    )
    allium_version = _require_non_empty_str(alliumpy_cfg, "allium_version", config_path)

    return SpecGateConfig(
        fail_on=fail_on,
        fail_on_findings=fail_on_findings,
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


def _strip_leading_separator(paths: Sequence[str]) -> list[str]:
    effective = list(paths)
    if effective and effective[0] == "--":
        return effective[1:]
    return effective


def _normalize_cli_path(raw_path: str) -> str:
    return f"./{raw_path}" if raw_path.startswith("-") else raw_path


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
    effective_paths = _strip_leading_separator(paths)
    targets = [_normalize_cli_path(path) for path in (effective_paths or [DEFAULT_SPECS_DIR])]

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


def _prescan_env(base_env: Mapping[str, str]) -> dict[str, str]:
    env = dict(base_env)
    for var in _PRESCAN_STRIP_VARS:
        env.pop(var, None)
    env["UV_OFFLINE"] = "1"
    return env


def _run_git(
    cwd: Path,
    base_env: Mapping[str, str],
    *git_args: str,
) -> subprocess.CompletedProcess[bytes]:
    git_bin = _resolve_tool("git")
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *git_args],
        cwd=cwd,
        env=dict(base_env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )


def _list_git_paths(cwd: Path, base_env: Mapping[str, str], *git_args: str) -> set[str]:
    proc = _run_git(cwd, base_env, *git_args)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"spec-gate: git {' '.join(git_args)} failed: {detail}"
        raise RuntimeError(msg)
    return {os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry}


def _list_scanned_repo_paths(repo_root: Path, base_env: Mapping[str, str]) -> set[str]:
    """Return tracked and non-ignored untracked paths matching `scripts/secret_scan.py`.

    Honours only the repository root `.gitignore` (ignoring global excludes and nested
    `.gitignore` files) so the allowed `.allium` set matches `just secret-scan` exactly.

    Returns:
        Set of repo-relative POSIX paths covered by secret scanning.
    """
    ls_args = [
        "-c",
        f"core.excludesFile={os.devnull}",
        "ls-files",
        "-z",
        "--cached",
        "--others",
    ]
    root_gitignore = repo_root / ".gitignore"
    if root_gitignore.is_file():
        ls_args.append(f"--exclude-from={root_gitignore}")
    return _list_git_paths(repo_root, base_env, *ls_args)


def _is_spec_related_path(rel_path: str) -> bool:
    return (
        rel_path.endswith(".allium")
        or rel_path == DEFAULT_SPECS_DIR
        or rel_path.startswith(f"{DEFAULT_SPECS_DIR}/")
    )


def _staged_index_changes(repo_root: Path, base_env: Mapping[str, str]) -> set[str]:
    """Return all paths added, modified, deleted, or renamed in the active commit index.

    Uses `--no-renames` so both the source and destination paths of any rename are included.
    Falls back to `git ls-files --cached` on unborn `HEAD`.

    Returns:
        Set of repo-relative paths changed in the staged index.
    """
    head_proc = _run_git(repo_root, base_env, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode != 0:
        return _list_git_paths(repo_root, base_env, "ls-files", "-z", "--cached")
    return _list_git_paths(
        repo_root,
        base_env,
        "diff",
        "--cached",
        "--no-renames",
        "--name-only",
        "-z",
    )


def _staged_index_has_specs(repo_root: Path, base_env: Mapping[str, str]) -> bool:
    tracked = _list_git_paths(repo_root, base_env, "ls-files", "-z", "--cached")
    prefix = f"{DEFAULT_SPECS_DIR}/"
    return any(path.startswith(prefix) and path.endswith(".allium") for path in tracked)


def _check_ancestor_symlinks(repo_root: Path) -> None:
    ancestor = repo_root
    for part in Path(DEFAULT_SPECS_DIR).parts:
        ancestor /= part
        if ancestor.is_symlink():
            rel_ancestor = ancestor.relative_to(repo_root).as_posix()
            msg = f"spec-gate: refusing symlink under {DEFAULT_SPECS_DIR}: {rel_ancestor}"
            raise RuntimeError(msg)


def _inspect_spec_entry(
    entry: os.DirEntry[str],
    repo_root: Path,
    scanned_paths: set[str],
    pending: deque[Path],
    readable_regular: list[str],
) -> None:
    entry_path = Path(entry.path)
    rel = entry_path.relative_to(repo_root).as_posix()
    if entry.is_symlink():
        msg = f"spec-gate: refusing symlink under {DEFAULT_SPECS_DIR}: {rel}"
        raise RuntimeError(msg)
    if entry.is_dir(follow_symlinks=False):
        pending.append(entry_path)
        return
    if not entry.name.endswith(".allium"):
        return
    if not entry.is_file(follow_symlinks=False):
        msg = f"spec-gate: refusing non-regular .allium entry under {DEFAULT_SPECS_DIR}: {rel}"
        raise RuntimeError(msg)
    if rel not in scanned_paths:
        msg = f"spec-gate: refusing git-ignored .allium file under {DEFAULT_SPECS_DIR}: {rel}"
        raise RuntimeError(msg)
    if os.access(entry_path, os.R_OK):
        readable_regular.append(rel)


def _validate_default_specs_tree(repo_root: Path, base_env: Mapping[str, str]) -> list[str]:
    """Reject symlinks and git-ignored `.allium` files under `docs/specs/` before Allium runs.

    Every regular `.allium` file under `docs/specs/` must belong to the same non-ignored
    file set that `just secret-scan` scans, and symlinks are refused so credentials in
    symlink targets or git-ignored drafts can never be echoed by Allium diagnostics.

    Returns:
        Sorted list of repo-relative readable regular `.allium` paths under `docs/specs/`.
    """
    _check_ancestor_symlinks(repo_root)
    specs_root = repo_root / DEFAULT_SPECS_DIR
    if not specs_root.is_dir():
        return []

    scanned_paths = _list_scanned_repo_paths(repo_root, base_env)
    readable_regular: list[str] = []
    pending: deque[Path] = deque([specs_root])

    while pending:
        current_dir = pending.popleft()
        try:
            with os.scandir(current_dir) as entries:
                sorted_entries = sorted(entries, key=lambda item: item.name)
        except OSError:
            # Leave unsearchable directories for `alliumpy gate` to report with exit 1.
            continue
        for entry in sorted_entries:
            _inspect_spec_entry(entry, repo_root, scanned_paths, pending, readable_regular)

    return sorted(readable_regular)


def _run_secret_hooks(
    prek_bin: str,
    config_path: Path,
    cwd: Path,
    env: dict[str, str],
    files: list[str],
) -> None:
    """Run redacted `gitleaks` and `detect-private-key` hooks over `files`.

    Raises:
        RuntimeError: If any secret hook fails.
    """
    for hook_id in SECRET_HOOK_IDS:
        for start in range(0, len(files), BATCH_SIZE):
            batch = [_normalize_cli_path(path) for path in files[start : start + BATCH_SIZE]]
            proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved prek executable, explicit config and file batch, no shell
                [prek_bin, "run", "--config", str(config_path), hook_id, "--files", *batch],
                cwd=cwd,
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


def _prescan_unscanned_specs(
    repo_root: Path,
    readable_regular: Sequence[str],
    scope: str,
    base_env: Mapping[str, str],
) -> None:
    """Pre-scan regular `.allium` files not already scanned by earlier commit hooks.

    Raises:
        RuntimeError: If secret scanning detects a leak or fails.
    """
    if not readable_regular:
        return

    if scope == "staged":
        already_scanned = _list_git_paths(
            repo_root,
            base_env,
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
        )
    elif scope == "tracked":
        already_scanned = _list_git_paths(repo_root, base_env, "ls-files", "-z", "--cached")
    else:
        # Direct `prek run spec-gate` (`PRE_COMMIT=1`, unset scope) does not run `gitleaks` first.
        already_scanned = set()

    pending_regular = [path for path in readable_regular if path not in already_scanned]
    if not pending_regular:
        return

    config_path = repo_root / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "spec-gate: missing .pre-commit-config.yaml for secret pre-scan"
        raise RuntimeError(msg)

    prek_bin = _resolve_tool("prek")
    _run_secret_hooks(
        prek_bin,
        config_path,
        repo_root,
        _prescan_env(base_env),
        pending_regular,
    )


def _prepare_default_spec_run(
    work_dir: Path,
    scope: str,
    active_env: Mapping[str, str],
) -> int | None:
    """Apply staged-index filtering, scanned-set enforcement, and hook secret pre-scanning.

    Returns:
        `None` to continue running `alliumpy gate`, or an early exit status (`0`, `1`, or `2`).
    """
    if scope == "staged":
        try:
            changed = _staged_index_changes(work_dir, active_env)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1
        if not any(_is_spec_related_path(path) for path in changed):
            return 0
        try:
            has_specs = _staged_index_has_specs(work_dir, active_env)
        except RuntimeError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1
        if not has_specs:
            sys.stderr.write(
                f"spec-gate: no .allium files remain under {DEFAULT_SPECS_DIR} "
                "in the staged index\n"
            )
            return 2

    try:
        readable_regular = _validate_default_specs_tree(work_dir, active_env)
        if scope in {"staged", "tracked"} or active_env.get("PRE_COMMIT") == "1":
            _prescan_unscanned_specs(work_dir, readable_regular, scope, active_env)
    except (RuntimeError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return None


def run_spec_gate(
    paths: Sequence[str],
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Invoke `alliumpy gate` with the shared policy and return its exit status unmasked.

    Returns:
        Exact exit code returned by `alliumpy gate` (or 1/2 on pre-scan/config/policy error).
    """
    active_env = os.environ if env is None else env
    effective_paths = _strip_leading_separator(paths)
    if cwd is not None:
        work_dir = cwd
    elif effective_paths:
        work_dir = Path.cwd()
    else:
        work_dir = REPO_ROOT

    try:
        config = load_config(config_path)
        alliumpy_bin = _resolve_tool("alliumpy")
    except (OSError, tomllib.TOMLDecodeError, TypeError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    scope = active_env.get(SCOPE_ENV_VAR, "").strip()
    if not effective_paths:
        early_status = _prepare_default_spec_run(work_dir, scope, active_env)
        if early_status is not None:
            return early_status

    output_format = select_output_format(active_env)
    cmd = build_gate_command(alliumpy_bin, config, effective_paths, output_format=output_format)
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved alliumpy executable, explicit policy args, no shell
        cmd,
        cwd=work_dir,
        env=dict(active_env),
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
