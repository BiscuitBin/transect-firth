# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Verify mypy file discovery and strict-mode positive control."""

import argparse
import configparser
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_ROOT_FILES: tuple[str, ...] = (
    "src/transect_firth/__init__.py",
    "src/transect_firth/cli.py",
    "tests/test_async.py",
    "scripts/check.py",
)

EXPECTED_STRICT_LINE = 6
EXPECTED_STRICT_CODE = "[no-untyped-def]"
_FOUND_SOURCE_RE = re.compile(r"Found source:\s+BuildSource\(path='([^']+)'")
_STRICT_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "strict",
        "disallow_untyped_defs",
        "disallow_incomplete_defs",
        "check_untyped_defs",
        "disallow_any_generics",
        "disallow_untyped_calls",
        "no_implicit_reexport",
        "strict_equality",
        "warn_redundant_casts",
        "warn_unused_ignores",
        "warn_unreachable",
    }
)


def _require_mypy() -> str:
    """Resolve the mypy executable living beside the active Python interpreter.

    Returns:
        Absolute path to `mypy`.

    Raises:
        RuntimeError: If `mypy` cannot be found.
    """
    resolved = shutil.which("mypy", path=str(Path(sys.executable).parent))
    if resolved is None:
        resolved = shutil.which("mypy")
    if resolved is None:
        msg = "py-typecheck: mypy executable not found"
        raise RuntimeError(msg)
    return str(Path(resolved).resolve())


def check_mypy_config_invariants(repo_root: Path) -> list[str]:
    """Verify `mypy.ini` keeps `strict = True` and no `[mypy-*]` section relaxes strict flags.

    Returns:
        List of configuration error messages; empty if clean.
    """
    cfg_path = repo_root / "mypy.ini"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        read_files = parser.read(cfg_path, encoding="utf-8")
    except (OSError, configparser.Error) as exc:
        return [f"py-typecheck: failed to parse {cfg_path}: {exc}"]
    if not read_files or not parser.has_section("mypy"):
        return [f"py-typecheck: missing [mypy] section in {cfg_path}"]

    errors: list[str] = []
    if not parser.getboolean("mypy", "strict", fallback=False):
        errors.append("py-typecheck: mypy.ini [mypy] must keep strict = True")

    for section in parser.sections():
        if section != "mypy" and not section.startswith("mypy-"):
            continue
        errors.extend(
            f"py-typecheck: mypy.ini [{section}] weakens strict checking via {key} = False"
            for key in sorted(_STRICT_BOOL_KEYS)
            if parser.has_option(section, key) and not parser.getboolean(section, key)
        )
        if parser.has_option(section, "ignore_errors") and parser.getboolean(
            section, "ignore_errors"
        ):
            errors.append(
                f"py-typecheck: mypy.ini [{section}] silences type errors via ignore_errors = True"
            )
    return errors


def check_mypy_discovered_files(mypy_bin: str, repo_root: Path) -> list[str]:
    """Verify normal mypy discovery checks every source root and excludes fixtures.

    Returns:
        List of discovery error messages; empty if clean.
    """
    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved mypy executable, fixed flags and repo config, no shell
        [mypy_bin, "-v", "--config-file", str(repo_root / "mypy.ini")],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    if proc.returncode != 0:
        return [f"py-typecheck: mypy -v failed (exit {proc.returncode}):\n{combined.strip()}"]

    discovered = {
        (repo_root / match.group(1)).resolve() for match in _FOUND_SOURCE_RE.finditer(combined)
    }
    errors = [
        f"py-typecheck: mypy did not discover required root file {rel}"
        for rel in REQUIRED_ROOT_FILES
        if (repo_root / rel).resolve() not in discovered
    ]

    fixtures_dir = (repo_root / "tests" / "fixtures" / "py-lint-violation").resolve()
    errors.extend(
        f"py-typecheck: mypy normal discovery unexpectedly included fixture {path.name}"
        for path in sorted(discovered)
        if fixtures_dir in path.parents
    )
    return errors


def check_mypy_positive_control(mypy_bin: str, repo_root: Path) -> list[str]:
    """Verify mypy exits 1 (never 2) on mypy.py and reports strict no-untyped-def on line 6.

    Returns:
        List of positive-control error messages; empty if the control fired as expected.
    """
    fixture = repo_root / "tests" / "fixtures" / "py-lint-violation" / "mypy.py"
    if not fixture.is_file():
        return [f"py-typecheck: missing positive-control fixture {fixture}"]

    proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved mypy executable, fixed flags and fixture path, no shell
        [
            mypy_bin,
            "--config-file",
            str(repo_root / "mypy.ini"),
            "--no-incremental",
            "--no-error-summary",
            str(fixture),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    if proc.returncode != 1:
        msg = (
            f"py-typecheck: expected mypy exit 1 on {fixture.name}, "
            f"got {proc.returncode}:\n{combined.strip()}"
        )
        return [msg]

    expected_rel = fixture.relative_to(repo_root).as_posix()
    line_pattern = re.compile(
        rf"(?:^|[\\/]){re.escape(expected_rel)}:{EXPECTED_STRICT_LINE}: error: .*"
        rf"{re.escape(EXPECTED_STRICT_CODE)}$",
        re.MULTILINE,
    )
    if line_pattern.search(proc.stdout.replace("\\", "/")) is None:
        msg = (
            "py-typecheck: positive control did not report strict "
            f"{EXPECTED_STRICT_CODE} at {expected_rel}:{EXPECTED_STRICT_LINE}:\n{combined.strip()}"
        )
        return [msg]
    return []


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify mypy root coverage and positive control.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run all mypy guards and exit non-zero on any failure.

    Returns:
        0 if every check passes, 1 on any violation, 2 if mypy is unavailable.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root: Path = args.repo_root.resolve()
    try:
        mypy_bin = _require_mypy()
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    errors = [
        *check_mypy_config_invariants(repo_root),
        *check_mypy_discovered_files(mypy_bin, repo_root),
        *check_mypy_positive_control(mypy_bin, repo_root),
    ]
    if errors:
        for line in errors:
            sys.stderr.write(f"{line}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
