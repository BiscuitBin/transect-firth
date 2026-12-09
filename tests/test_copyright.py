# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Tests verifying ruff's CPY001 copyright and SPDX header enforcement."""

import json
import shutil
import sys
from pathlib import Path

import anyio
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RUFF_CONFIG = REPO_ROOT / "ruff.toml"


def _ruff_bin() -> str:
    """Locate the `ruff` executable beside the active Python interpreter.

    Returns:
        Absolute path to `ruff`.
    """
    ruff = shutil.which("ruff", path=str(Path(sys.executable).parent))
    assert ruff is not None, f"ruff executable not found beside {sys.executable}"
    return ruff


async def _run_ruff_json(
    tmp_path: Path,
    filename: str,
    content: str,
    *,
    mode: int = 0o644,
) -> tuple[int, list[dict[str, object]], str]:
    """Run ruff with JSON output on a temporary module.

    Returns:
        Tuple of `(returncode, diagnostics, stderr)`.
    """
    pkg = tmp_path / "pkg"
    pkg.mkdir(exist_ok=True)
    init = pkg / "__init__.py"
    if not init.exists():
        init.write_text(
            '# Copyright 2026 Steven Cutting\n# SPDX-License-Identifier: Apache-2.0\n"""Pkg."""\n',
            encoding="utf-8",
        )
    target = pkg / filename
    target.write_text(content, encoding="utf-8")
    target.chmod(mode)
    result = await anyio.run_process(
        [
            _ruff_bin(),
            "check",
            "--no-cache",
            "--output-format",
            "json",
            "--config",
            str(RUFF_CONFIG),
            str(target),
        ],
        check=False,
    )
    stdout = result.stdout.decode("utf-8")
    stderr = result.stderr.decode("utf-8", errors="replace")
    diagnostics: list[dict[str, object]] = json.loads(stdout) if stdout.strip() else []
    return (result.returncode, diagnostics, stderr)


@pytest.mark.anyio
async def test_copyright_header_passes_with_and_without_shebang(tmp_path: Path) -> None:
    """Valid two-line headers pass with or without a leading shebang."""
    plain_rc, plain_diags, plain_err = await _run_ruff_json(
        tmp_path,
        "plain.py",
        '# Copyright 2026 Steven Cutting\n# SPDX-License-Identifier: Apache-2.0\n"""Ok."""\n',
    )
    assert plain_rc == 0, f"{plain_diags}\n{plain_err}"
    assert plain_diags == []

    shebang_rc, shebang_diags, shebang_err = await _run_ruff_json(
        tmp_path,
        "with_shebang.py",
        "#!/usr/bin/env python3\n"
        "# Copyright 2026 Steven Cutting\n"
        "# SPDX-License-Identifier: Apache-2.0\n"
        '"""Ok."""\n',
        mode=0o755,
    )
    assert shebang_rc == 0, f"{shebang_diags}\n{shebang_err}"
    assert shebang_diags == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("missing_notice.py", '"""Missing notice."""\n'),
        ("missing_spdx.py", '# Copyright 2026 Steven Cutting\n"""Missing SPDX."""\n'),
        (
            "wrong_holder.py",
            (
                "# Copyright 2026 Other Person\n"
                "# SPDX-License-Identifier: Apache-2.0\n"
                '"""Wrong holder."""\n'
            ),
        ),
        (
            "in_docstring.py",
            (
                '"""Notice inside docstring.\n\n'
                "# Copyright 2026 Steven Cutting\n"
                "# SPDX-License-Identifier: Apache-2.0\n"
                '"""\n'
            ),
        ),
    ],
)
async def test_copyright_header_rejects_invalid_headers(
    tmp_path: Path,
    name: str,
    content: str,
) -> None:
    """Missing notice, missing SPDX, wrong holder, and docstring-placed headers fail CPY001."""
    rc, diagnostics, stderr = await _run_ruff_json(tmp_path, name, content)

    assert rc == 1, f"expected rc=1, got {rc}: {diagnostics}\n{stderr}"
    codes = {diag.get("code") for diag in diagnostics}
    assert "CPY001" in codes, f"CPY001 not reported: {diagnostics}"
