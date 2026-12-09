# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Check TOML formatting and linting offline without honoring document schemas."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EMPTY_SCHEMA_JSON = "{}\n"


def _resolve_taplo() -> str:
    """Resolve `taplo` from the current Python environment before falling back to PATH.

    Returns:
        Absolute path to the `taplo` executable.

    Raises:
        RuntimeError: If `taplo` cannot be found.
    """
    sibling = Path(sys.executable).parent / "taplo"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    resolved = shutil.which("taplo")
    if resolved is None:
        msg = "toml-check: executable not found: taplo"
        raise RuntimeError(msg)
    return str(Path(resolved).absolute())


def run_toml_check(cwd: Path, *, taplo_bin: str | None = None) -> None:
    """Verify TOML formatting and lint rules using an offline empty override schema.

    Raises:
        RuntimeError: If formatting or linting fails, or if `taplo` cannot be found.
    """
    taplo = taplo_bin or _resolve_taplo()
    env = os.environ.copy()
    env.pop("TAPLO_CONFIG", None)

    config_args: list[str] = []
    repo_config = cwd / "taplo.toml"
    if repo_config.is_file():
        config_args = ["--config", str(repo_config)]

    fmt_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved taplo executable, fixed args, no shell
        [taplo, "format", "--check", *config_args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if fmt_proc.returncode != 0:
        msg = f"toml-check: taplo format --check failed with exit code {fmt_proc.returncode}"
        raise RuntimeError(msg)

    # taplo 0.9.3 (and upstream 0.10.0) still honours `#:schema` and `$schema` under
    # `--no-schema` (`add_from_document` at priority 75/70), which attempts network fetches.
    # Passing an empty local schema via `--schema` assigns priority 999, overriding document
    # schemas and builtins completely offline while keeping `taplo.toml` verbatim and retaining
    # syntax and duplicate-key checks.
    with tempfile.TemporaryDirectory(prefix="transect-firth-taplo-") as tmp_dir:
        empty_schema = Path(tmp_dir) / "empty-schema.json"
        empty_schema.write_text(EMPTY_SCHEMA_JSON, encoding="utf-8")
        lint_proc = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]  resolved taplo executable, local schema URI, no shell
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
        description="Check TOML formatting and linting offline without honoring document schemas.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Optional directory to run taplo in (defaults to current working directory).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run TOML formatting and schema-isolated lint checks.

    Returns:
        Zero on success, or 1 if formatting or linting fails.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    cwd = (args.cwd or Path.cwd()).resolve()
    try:
        run_toml_check(cwd)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
