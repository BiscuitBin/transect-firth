# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Verify uv.lock contains no denied distributions after PEP 503 normalization."""

import argparse
import re
import sys
import tomllib
from pathlib import Path

DENIED_PACKAGES: frozenset[str] = frozenset(
    {
        "asynctest",
        "biscuit-games-tooling",
        "httpx",
        "mock",
        "pytest-mock",
        "respx",
    }
)
REPO_ROOT = Path(__file__).resolve().parent.parent


def normalize_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503.

    Returns:
        Lowercase distribution name with runs of `-`, `_`, or `.` collapsed to `-`.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def find_denied_packages(lock_path: Path) -> list[tuple[str, str]]:
    """Return sorted `(name, version)` pairs for any denied distribution in `uv.lock`.

    Returns:
        Sorted list of `(raw_name, version)` pairs matching `DENIED_PACKAGES`.

    Raises:
        TypeError: If the lockfile `package` table is missing, empty, or malformed.
    """
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = data.get("package")
    if not isinstance(packages, list) or not packages:
        msg = f"missing or empty 'package' table in {lock_path}"
        raise TypeError(msg)

    findings: list[tuple[str, str]] = []
    for entry in packages:
        if not isinstance(entry, dict):
            msg = f"unexpected non-table entry in 'package' list of {lock_path}"
            raise TypeError(msg)
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            msg = f"missing package 'name' in {lock_path}"
            raise TypeError(msg)
        if normalize_name(raw_name) in DENIED_PACKAGES:
            version = entry.get("version")
            findings.append((raw_name, str(version) if version is not None else "unknown"))

    return sorted(findings)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check uv.lock against the package deny list.")
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=REPO_ROOT / "uv.lock",
        help="Path to the uv.lock file to inspect.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Exit non-zero if `uv.lock` resolves any denied distribution.

    Returns:
        0 if no denied packages are present, 1 if any denied package is found, 2 on error.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    lock_path: Path = args.lockfile
    try:
        findings = find_denied_packages(lock_path)
    except (OSError, tomllib.TOMLDecodeError, TypeError) as exc:
        sys.stderr.write(f"lock-check: failed to read {lock_path}: {exc}\n")
        return 2

    if findings:
        sys.stderr.write(f"lock-check: denied distribution(s) resolved in {lock_path}:\n")
        for raw_name, version in findings:
            canonical = normalize_name(raw_name)
            sys.stderr.write(f"  - {raw_name}=={version} (normalized: {canonical})\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
