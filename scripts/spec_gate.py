# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Run `alliumpy gate` using the shared policy in `docs/specs/spec-gate.toml`."""

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import deque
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
    targets = [_normalize_cli_path(path) for path in (effective_paths or [config.specs_dir])]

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


def _prescan_env(base_env: Mapping[str, str], *, strip_git: bool = False) -> dict[str, str]:
    env = dict(base_env)
    for var in _PRESCAN_STRIP_VARS:
        env.pop(var, None)
    if strip_git:
        for key in [k for k in env if k.startswith("GIT_")]:
            env.pop(key, None)
    env["UV_OFFLINE"] = "1"
    return env


def _list_git_paths(cwd: Path, base_env: Mapping[str, str], *git_args: str) -> set[str]:
    git_bin = _resolve_tool("git")
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed args, no shell
        [git_bin, *git_args],
        cwd=cwd,
        env=dict(base_env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"spec-gate: git {' '.join(git_args)} failed: {detail}"
        raise RuntimeError(msg)
    return {os.fsdecode(entry) for entry in proc.stdout.split(b"\x00") if entry}


def _stat_dir_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _is_readable_allium_entry(entry: os.DirEntry[str], entry_path: Path) -> bool:
    if not entry.name.endswith(".allium"):
        return False
    try:
        is_file = entry.is_file(follow_symlinks=True)
    except OSError:
        return False
    return is_file and os.access(entry_path, os.R_OK)


def _record_allium_target(
    entry_path: Path,
    *,
    via_symlink: bool,
    repo_root_resolved: Path,
    in_repo_regular: list[str],
    symlink_or_external: list[Path],
) -> None:
    if via_symlink:
        symlink_or_external.append(entry_path)
        return
    try:
        rel = entry_path.resolve().relative_to(repo_root_resolved).as_posix()
    except ValueError:
        symlink_or_external.append(entry_path)
        return
    in_repo_regular.append(rel)


def _collect_readable_specs(
    repo_root: Path,
    specs_dir: Path,
) -> tuple[list[str], list[Path]]:
    """Collect readable `.allium` files under `specs_dir`, following symlinks safely.

    Follows directory symlinks with `(st_dev, st_ino)` cycle detection so symlinked trees
    checked by `alliumpy gate` never bypass secret pre-scanning. Symlinked files, files under
    symlinked directories, and files outside `repo_root` are returned separately so they can
    be materialized as regular files for `gitleaks` (which skips symlink targets).

    Returns:
        Tuple of `(in_repo_regular_rel_paths, symlink_or_external_paths)`.
    """
    root_key = _stat_dir_key(specs_dir)
    if root_key is None or not specs_dir.is_dir():
        return ([], [])

    repo_root_resolved = repo_root.resolve()
    in_repo_regular: list[str] = []
    symlink_or_external: list[Path] = []
    visited_dirs: set[tuple[int, int]] = {root_key}
    pending: deque[tuple[Path, bool]] = deque([(specs_dir, specs_dir.is_symlink())])

    while pending:
        current_dir, via_symlink = pending.popleft()
        try:
            with os.scandir(current_dir) as entries:
                sorted_entries = sorted(entries, key=lambda item: item.name)
        except OSError:
            continue

        for entry in sorted_entries:
            entry_path = Path(entry.path)
            entry_via_symlink = via_symlink or entry.is_symlink()
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
            if is_dir:
                dir_key = _stat_dir_key(entry_path)
                if dir_key is not None and dir_key not in visited_dirs:
                    visited_dirs.add(dir_key)
                    pending.append((entry_path, entry_via_symlink))
            elif _is_readable_allium_entry(entry, entry_path):
                _record_allium_target(
                    entry_path,
                    via_symlink=entry_via_symlink,
                    repo_root_resolved=repo_root_resolved,
                    in_repo_regular=in_repo_regular,
                    symlink_or_external=symlink_or_external,
                )

    return (sorted(in_repo_regular), symlink_or_external)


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


def _prescan_materialized_targets(
    prek_bin: str,
    config_src: Path,
    base_env: Mapping[str, str],
    targets: Sequence[Path],
) -> None:
    """Copy symlinked or external `.allium` targets into a temp repo and scan them redacted.

    Raises:
        RuntimeError: If temporary Git initialization or secret scanning fails.
    """
    git_bin = _resolve_tool("git")
    clean_env = _prescan_env(base_env, strip_git=True)
    with tempfile.TemporaryDirectory(prefix="transect-firth-spec-scan-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        policy_copy = tmp_root / "policy.yaml"
        policy_copy.write_bytes(config_src.read_bytes())

        tmp_repo = tmp_root / "repo"
        tmp_repo.mkdir()
        init_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved git executable, fixed init args, no shell
            [git_bin, "init", "--quiet"],
            cwd=tmp_repo,
            env=clean_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if init_proc.returncode != 0:
            detail = init_proc.stderr.decode("utf-8", errors="replace").strip()
            msg = f"spec-gate: failed to initialize secret pre-scan dir: {detail}"
            raise RuntimeError(msg)

        materialized: list[str] = []
        for idx, source_path in enumerate(targets):
            try:
                payload = source_path.read_bytes()
            except OSError:
                continue
            rel_name = f"target_{idx:04d}.allium"
            (tmp_repo / rel_name).write_bytes(payload)
            materialized.append(rel_name)

        if materialized:
            _run_secret_hooks(prek_bin, policy_copy, tmp_repo, clean_env, materialized)


def _prescan_unscanned_specs(
    repo_root: Path,
    specs_dir: str,
    scope: str,
    base_env: Mapping[str, str],
) -> None:
    """Pre-scan `.allium` files under `specs_dir` not already scanned by earlier commit hooks.

    Raises:
        RuntimeError: If secret scanning detects a leak or fails.
    """
    in_repo_regular, symlink_or_external = _collect_readable_specs(
        repo_root,
        repo_root / specs_dir,
    )
    if not in_repo_regular and not symlink_or_external:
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

    pending_regular = [path for path in in_repo_regular if path not in already_scanned]
    if not pending_regular and not symlink_or_external:
        return

    config_path = repo_root / ".pre-commit-config.yaml"
    if not config_path.is_file():
        msg = "spec-gate: missing .pre-commit-config.yaml for secret pre-scan"
        raise RuntimeError(msg)

    prek_bin = _resolve_tool("prek")
    if pending_regular:
        _run_secret_hooks(
            prek_bin,
            config_path,
            repo_root,
            _prescan_env(base_env),
            pending_regular,
        )
    if symlink_or_external:
        _prescan_materialized_targets(prek_bin, config_path, base_env, symlink_or_external)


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
    if not effective_paths and (
        scope in {"staged", "tracked"} or active_env.get("PRE_COMMIT") == "1"
    ):
        try:
            _prescan_unscanned_specs(work_dir, config.specs_dir, scope, active_env)
        except (RuntimeError, ValueError) as exc:
            sys.stderr.write(f"{exc}\n")
            return 1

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
