# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract and behavioural tests for the GitHub Actions CI workflow and setup action."""

import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

import anyio
import pytest

from git_helpers import isolated_git_env, run_git

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SETUP_ACTION = REPO_ROOT / ".github" / "actions" / "setup" / "action.yml"
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check.py"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
PYTHON_VERSION_FILE = REPO_ROOT / ".python-version"

USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")
RUN_HEADER_RE = re.compile(r"^(?P<indent>\s*)(?:-\s*)?run:\s*(?P<rest>.*)$")
MATRIX_PAIR_RE = re.compile(
    r"^\s*-\s*os:\s*(?P<os>[A-Za-z0-9_.-]+)\s*\n"
    r"\s*python-version:\s*['\"](?P<py>[A-Za-z0-9_.-]+)['\"]\s*$",
    re.MULTILINE,
)
EXPECTED_LEGS_RE = re.compile(
    r"^\s*EXPECTED_LEGS:\s*\|\s*\n(?P<legs>(?:\s+[A-Za-z0-9_.-]+\s*\n)+)",
    re.MULTILINE,
)
VERIFY_STEP_RUN_RE = re.compile(
    r"-\s*name:\s*Verify every expected job and matrix leg succeeded\s*\n"
    r"(?:(?!\s*-\s*name:).*\n)*?"
    r"(?P<indent>[ \t]+)run:\s*\|\s*\n(?P<script>(?:(?P=indent)[ \t]+.*\n|\s*\n)+)",
    re.MULTILINE,
)
HEX_SHA_LEN = 40
REQUIRED_CHECK_STATUSES = ("'failure'", "'cancelled'", "'skipped'")
EXPECTED_MATRIX = (
    ("ubuntu-latest", "3.14"),
    ("ubuntu-latest", "3.15"),
    ("ubuntu-24.04-arm", "3.15"),
    ("macos-latest", "3.15"),
)
DISALLOWED_DIRECT_CI_TOOLS = (
    "ruff",
    "mypy",
    "pytest",
    "coverage",
    "alliumpy",
    "prek",
    "taplo",
    "gitleaks",
    "tach",
)


def _strip_yaml_comments(text: str) -> str:
    """Remove whole-line `#` comments for structural inspection.

    Returns:
        Text with comment-only lines omitted.
    """
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _unpin_external_action(text: str, action_repo: str) -> str:
    """Replace the current SHA pin for `action_repo` with an unpinned major version tag.

    Returns:
        Mutated YAML text with `action_repo` unpinned.
    """
    pattern = re.compile(
        rf"(^\s*-?\s*uses:\s*{re.escape(action_repo)})@[0-9a-f]{{40}}\s+#\s*(v\d+)[^\n]*",
        re.MULTILINE,
    )
    mutated, count = pattern.subn(r"\1@\2", text)
    assert count > 0, f"expected SHA-pinned reference to {action_repo!r}"
    return mutated


def _bump_external_action_pins(text: str) -> str:
    """Simulate Renovate bumping every SHA-pinned external `uses:` line to a new SHA and tag.

    Returns:
        Mutated YAML text with bumped SHA pins and version comments.
    """
    bumped_sha = "f" * HEX_SHA_LEN
    pattern = re.compile(
        r"(^\s*-?\s*uses:\s*[^@\s#]+)@[0-9a-f]{40}(\s+#\s*v)\d+(?:\.\d+)*([^\n]*)",
        re.MULTILINE,
    )
    bumped, count = pattern.subn(rf"\g<1>@{bumped_sha}\g<2>99.0.0\g<3>", text)
    assert count > 0, "expected at least one SHA-pinned external action"
    return bumped


def _remove_yaml_step(text: str, step_name: str) -> str:
    """Remove a single `- name: <step_name>` block from a workflow or action YAML string.

    Returns:
        Mutated YAML text with the named step removed.
    """
    pattern = re.compile(
        rf"^\s*-\s*name:\s*{re.escape(step_name)}\s*\n(?:(?!\s*-\s*name:).*\n)*",
        re.MULTILINE,
    )
    return pattern.sub("", text)


def _parse_gate_matrix_legs(body: str) -> list[str]:
    """Extract `<os>-py<python-version>` identifiers from `gate`'s matrix definition.

    Returns:
        Ordered list of matrix leg identifiers.
    """
    return [
        f"{match.group('os')}-py{match.group('py')}" for match in MATRIX_PAIR_RE.finditer(body)
    ]


def _parse_expected_legs(body: str) -> list[str]:
    """Extract expected leg identifiers declared in the `check` job's `EXPECTED_LEGS`.

    Returns:
        List of expected leg names, or empty list if not declared.
    """
    match = EXPECTED_LEGS_RE.search(body)
    if match is None:
        return []
    return match.group("legs").split()


def _extract_verify_script(text: str) -> str:
    """Extract the dedented bash script from `check`'s verification step.

    Returns:
        Dedented shell script body ready for execution under `bash -c`.
    """
    match = VERIFY_STEP_RUN_RE.search(text)
    assert match is not None, "could not locate check verification script in ci.yml"
    raw_lines = match.group("script").splitlines()
    non_empty = [line for line in raw_lines if line.strip()]
    min_indent = min(len(line) - len(line.lstrip(" ")) for line in non_empty)
    return "\n".join(line[min_indent:] if len(line) >= min_indent else "" for line in raw_lines)


def _find_run_block_expressions(text: str) -> list[str]:
    """Detect `${{ ... }}` interpolation inside single-line or multiline `run:` blocks.

    Returns:
        Validation error messages for any interpolated `run:` lines.
    """
    errors: list[str] = []
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.lstrip().startswith("#"):
            idx += 1
            continue
        match = RUN_HEADER_RE.match(line)
        if match is None:
            idx += 1
            continue
        rest = match.group("rest").strip()
        if "${{" in rest:
            errors.append(f"line {idx + 1}: run step must not interpolate GitHub expressions")
        if rest.startswith(("|", ">")):
            base_indent = len(match.group("indent"))
            idx += 1
            while idx < len(lines):
                body_line = lines[idx]
                if not body_line.strip():
                    idx += 1
                    continue
                line_indent = len(body_line) - len(body_line.lstrip(" "))
                if line_indent <= base_indent:
                    break
                if "${{" in body_line:
                    errors.append(
                        f"line {idx + 1}: multiline run block must not interpolate "
                        "GitHub expressions",
                    )
                idx += 1
            continue
        idx += 1
    return errors


def _validate_external_action_pins(text: str) -> list[str]:
    """Verify every external `uses:` reference is pinned to a 40-char SHA with a version tag.

    Returns:
        Validation error messages for any unpinned or uncommented external action.
    """
    errors: list[str] = []
    targets: list[str] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if raw_line.lstrip().startswith("#"):
            continue
        match = USES_PIN_RE.match(raw_line)
        if match is None:
            continue
        target, trailing = match.group(1), match.group(2)
        if target.startswith("./"):
            continue
        targets.append(target)
        if not SHA_USES_RE.match(target):
            errors.append(f"line {line_no}: external action {target!r} is not pinned to a 40-SHA")
        if not VERSION_COMMENT_RE.search(trailing):
            errors.append(
                f"line {line_no}: external action {target!r} is missing a '# vX.Y.Z' comment",
            )
    if not targets:
        errors.append("expected at least one pinned external action")
    return errors


def _validate_ci_triggers_and_security(body: str) -> list[str]:
    """Check CI triggers, permissions, secrets, and concurrency rules.

    Returns:
        Validation error messages for any violated workflow-level rule.
    """
    checks = (
        (
            bool(re.search(r"^\s*pull_request:\s*$", body, re.MULTILINE)),
            "workflow must trigger on pull_request",
        ),
        (
            bool(
                re.search(
                    r"^\s*push:\s*\n\s*branches:\s*\[['\"]main['\"]\]\s*$",
                    body,
                    re.MULTILINE,
                ),
            ),
            "workflow must trigger on push to main",
        ),
        (
            bool(re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", body, re.MULTILINE)),
            "workflow must declare read-only 'permissions: contents: read'",
        ),
        (
            not re.search(r":\s*write\b", body),
            "workflow must not grant write permissions",
        ),
        (
            "secrets." not in body,
            "workflow must not reference repository secrets",
        ),
        (
            "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in body,
            "concurrency must cancel in-progress runs only on pull_request",
        ),
        (
            "github.event_name == 'pull_request' && github.ref || github.run_id" in body,
            "concurrency group must isolate non-pull-request runs via github.run_id",
        ),
    )
    return [msg for ok, msg in checks if not ok]


def _validate_ci_gate_matrix(body: str) -> list[str]:
    """Check `gate`'s matrix legs and strategy flags.

    Returns:
        Validation error messages for missing or duplicate matrix legs.
    """
    errors: list[str] = []
    matrix_legs = _parse_gate_matrix_legs(body)
    if len(matrix_legs) != len(set(matrix_legs)):
        errors.append("matrix contains duplicate os/python-version entries")
    for os_name, py_ver in EXPECTED_MATRIX:
        leg = f"{os_name}-py{py_ver}"
        if leg not in matrix_legs:
            errors.append(f"matrix missing {os_name} with Python {py_ver}")
    return errors


def _validate_ci_gate_job(body: str) -> list[str]:
    """Check CI `gate` setup delegation, `just check` invocation, and leg signal upload.

    Returns:
        Validation error messages for any violated `gate` job invariant.
    """
    setup_re = re.compile(
        r"uses:\s*\./\.github/actions/setup\s*\n"
        r"\s+with:\s*\n"
        r"\s+python-version:\s*\$\{\{\s*matrix\.python-version\s*\}\}\s*$",
        re.MULTILINE,
    )
    record_re = re.compile(
        r"-\s*name:\s*Record leg success signal\s*\n"
        r"\s+env:\s*\n",
        re.MULTILINE,
    )
    upload_re = re.compile(
        r"-\s*name:\s*Upload leg success signal\s*\n"
        r"\s+uses:\s*actions/upload-artifact@[0-9a-f]{40}[^\n]*\n"
        r"\s+with:\s*\n"
        r"\s+name:\s*gate-ok-\$\{\{\s*matrix\.os\s*\}\}-py\$\{\{\s*matrix\.python-version\s*\}\}\s*\n"
        r"\s+path:\s*\$\{\{\s*runner\.temp\s*\}\}/"
        r"gate-ok-\$\{\{\s*matrix\.os\s*\}\}-py\$\{\{\s*matrix\.python-version\s*\}\}\s*\n"
        r"\s+if-no-files-found:\s*error\s*\n",
        re.MULTILINE,
    )
    checks = (
        ("persist-credentials: false" in body, "checkout must set persist-credentials: false"),
        ("fail-fast: false" in body, "matrix strategy must set fail-fast: false"),
        (
            not re.search(r"(?<![A-Za-z0-9_])\.python-version\b", body),
            "CI workflow must not reference or edit .python-version directly",
        ),
        (
            bool(setup_re.search(body)),
            "gate job must delegate setup to ./.github/actions/setup with matrix python",
        ),
        (
            bool(re.search(r"^\s*run:\s*just check\s*$", body, re.MULTILINE)),
            "gate job must run 'just check'",
        ),
        (
            bool(record_re.search(body)),
            "gate job must record per-leg signal only when just check passes",
        ),
        (
            bool(upload_re.search(body)),
            "gate job must upload per-leg success artifact after just check passes",
        ),
    )
    errors = _validate_ci_gate_matrix(body)
    errors.extend(msg for ok, msg in checks if not ok)
    errors.extend(
        f"CI workflow must not call {tool!r} directly outside just check"
        for tool in DISALLOWED_DIRECT_CI_TOOLS
        if re.search(rf"\b{re.escape(tool)}\b", body)
    )
    return errors


def _validate_ci_check_job(body: str) -> list[str]:
    """Check summary `check` job checks `needs.*.result` and every expected matrix leg.

    Returns:
        Validation error messages for any violated `check` job invariant.
    """
    errors: list[str] = []
    check_job_re = re.compile(
        r"^\s{2}check:\s*\n"
        r"\s+name:\s*check\s*\n"
        r"\s+needs:\s*\[[^\]]*\bgate\b[^\]]*\]\s*\n"
        r"\s+if:\s*always\(\)\s*$",
        re.MULTILINE,
    )
    if not check_job_re.search(body):
        errors.append("workflow must define summary job 'check' needing gate with if: always()")

    download_re = re.compile(
        r"-\s*name:\s*Download gate leg signals\s*\n"
        r"\s+if:\s*always\(\)\s*\n"
        r"\s+uses:\s*actions/download-artifact@[0-9a-f]{40}[^\n]*\n"
        r"\s+with:\s*\n"
        r"\s+pattern:\s*gate-ok-\*\s*\n"
        r"\s+path:\s*\$\{\{\s*runner\.temp\s*\}\}/gate-signals\s*\n"
        r"\s+merge-multiple:\s*true\s*$",
        re.MULTILINE,
    )
    if not download_re.search(body):
        errors.append("check job must download gate-ok-* artifacts under if: always()")

    verify_step_re = re.compile(
        r"-\s*name:\s*Verify every expected job and matrix leg succeeded\s*\n"
        r"\s+if:\s*always\(\)\s*$",
        re.MULTILINE,
    )
    if not verify_step_re.search(body):
        errors.append("check verification step must evaluate under if: always()")

    errors.extend(
        f"check job must fail when needs.*.result contains {status}"
        for status in REQUIRED_CHECK_STATUSES
        if f"contains(needs.*.result, {status})" not in body
    )

    matrix_legs = _parse_gate_matrix_legs(body)
    expected_legs = _parse_expected_legs(body)
    if not expected_legs:
        errors.append("check job must declare EXPECTED_LEGS")
    elif len(expected_legs) != len(set(expected_legs)):
        errors.append("check job EXPECTED_LEGS contains duplicate entries")
    elif sorted(expected_legs) != sorted(matrix_legs):
        errors.append(
            "check job EXPECTED_LEGS does not match gate matrix: "
            f"expected={sorted(expected_legs)} matrix={sorted(matrix_legs)}",
        )

    errors.extend(_find_run_block_expressions(body))
    return errors


def _validate_ci_workflow_text(text: str) -> list[str]:
    """Check ticket 09 invariants against a CI workflow YAML document.

    Returns:
        List of all validation error messages (empty when valid).
    """
    body = _strip_yaml_comments(text)
    return [
        *_validate_external_action_pins(text),
        *_validate_ci_triggers_and_security(body),
        *_validate_ci_gate_job(body),
        *_validate_ci_check_job(body),
    ]


def _validate_setup_action_text(text: str) -> list[str]:
    """Check ticket 09 invariants against the composite setup action YAML.

    Returns:
        List of all validation error messages (empty when valid).
    """
    body = _strip_yaml_comments(text)
    restore_step_re = re.compile(
        r"-\s*name:\s*Restore prek cache\s*\n"
        r"\s+id:\s*prek-cache\s*\n"
        r"\s+if:\s*inputs\.cache == 'true' && inputs\.initialize == 'true'\s*\n"
        r"\s+uses:\s*actions/cache/restore@[0-9a-f]{40}[^\n]*\n"
        r"\s+with:\s*\n"
        r"\s+path:\s*~/\.cache/prek\s*\n"
        r"\s+key:\s*[^\n]*runner\.os[^\n]*runner\.arch[^\n]*inputs\.python-version"
        r"[^\n]*\.pre-commit-\*\.yaml[^\n]*pyproject\.toml[^\n]*uv\.lock",
        re.MULTILINE,
    )
    populated_step_re = re.compile(
        r"-\s*name:\s*Check whether prek cache was populated\s*\n"
        r"\s+id:\s*prek-cache-state\s*\n"
        r"\s+if:\s*inputs\.cache == 'true' && inputs\.initialize == 'true'\s*\n"
        r"\s+shell:\s*bash\s*\n",
        re.MULTILINE,
    )
    save_step_re = re.compile(
        r"-\s*name:\s*Save prek cache\s*\n"
        r"\s+if:\s*inputs\.cache == 'true' && inputs\.initialize == 'true' "
        r"&& steps\.prek-cache\.outputs\.cache-hit != 'true' "
        r"&& steps\.prek-cache-state\.outputs\.populated == 'true'\s*\n"
        r"\s+uses:\s*actions/cache/save@[0-9a-f]{40}[^\n]*\n"
        r"\s+with:\s*\n"
        r"\s+path:\s*~/\.cache/prek\s*\n"
        r"\s+key:\s*\$\{\{\s*steps\.prek-cache\.outputs\.cache-primary-key\s*\}\}",
        re.MULTILINE,
    )
    uv_step_re = re.compile(
        r"-\s*name:\s*Set up uv\s*\n"
        r"\s+uses:\s*astral-sh/setup-uv@[0-9a-f]{40}[^\n]*\n"
        r"\s+with:\s*\n"
        r"\s+version:\s*['\"]\d+\.\d+\.\d+['\"]\s*\n"
        r"\s+python-version:\s*\$\{\{\s*inputs\.python-version\s*\}\}\s*\n"
        r"\s+enable-cache:\s*\$\{\{\s*inputs\.cache == 'true'\s*\}\}\s*\n"
        r"\s+cache-dependency-glob:\s*uv\.lock\s*$",
        re.MULTILINE,
    )
    checks = (
        (
            bool(re.search(r"^runs:\s*\n\s+using:\s*composite\s*$", body, re.MULTILINE)),
            "setup action must use 'using: composite'",
        ),
        (
            "secrets." not in body and "GITHUB_TOKEN" not in body,
            "setup action must not use secrets or pass GITHUB_TOKEN to initialize",
        ),
        (
            bool(uv_step_re.search(body)),
            "setup action must pin uv, set UV_PYTHON via python-version, and key cache on uv.lock",
        ),
        (
            bool(re.search(r"uv tool install rust-just==\d+\.\d+\.\d+\b", body)),
            "setup action must install rust-just at an exact pinned version",
        ),
        (
            'uv tool dir --bin >> "$GITHUB_PATH"' in body,
            "setup action must prepend uv tool bin dir to GITHUB_PATH",
        ),
        (
            'echo "PREK_HOME=$HOME/.cache/prek" >> "$GITHUB_ENV"' in body,
            "setup action must pin PREK_HOME outside the repository worktree",
        ),
        (
            bool(restore_step_re.search(body)),
            "setup action must restore ~/.cache/prek keyed on runner, python, hooks, and uv.lock",
        ),
        (
            bool(re.search(r"^\s*run:\s*just initialize\s*$", body, re.MULTILINE)),
            "setup action must run 'just initialize'",
        ),
        (
            bool(populated_step_re.search(body)),
            "setup action must verify whether ~/.cache/prek was populated before saving",
        ),
        (
            bool(save_step_re.search(body)),
            "setup action must save ~/.cache/prek under the restore step's primary key",
        ),
    )
    errors = [*_validate_external_action_pins(text), *_find_run_block_expressions(body)]
    errors.extend(msg for ok, msg in checks if not ok)
    return errors


def _ci_workflow_mutations(healthy: str) -> tuple[tuple[str, str], ...]:
    """Build negative-control mutations derived from a healthy CI workflow.

    Returns:
        Tuple of `(label, mutated_yaml)` pairs for deliberately broken workflows.
    """
    return (
        ("write-permission", healthy.replace("contents: read", "contents: write")),
        (
            "persist-credentials",
            healthy.replace("persist-credentials: false", "persist-credentials: true"),
        ),
        ("fail-fast-true", healthy.replace("fail-fast: false", "fail-fast: true")),
        (
            "cancel-on-main",
            healthy.replace(
                "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
                "cancel-in-progress: true",
            ),
        ),
        (
            "shared-main-group",
            healthy.replace(
                "github.event_name == 'pull_request' && github.ref || github.run_id",
                "github.ref",
            ),
        ),
        ("check-not-always", healthy.replace("\n    if: always()\n", "\n    if: success()\n")),
        (
            "download-not-always",
            healthy.replace(
                "      - name: Download gate leg signals\n        if: always()\n",
                "      - name: Download gate leg signals\n        if: success()\n",
            ),
        ),
        (
            "verify-not-always",
            healthy.replace(
                "      - name: Verify every expected job and matrix leg succeeded\n"
                "        if: always()\n",
                "      - name: Verify every expected job and matrix leg succeeded\n"
                "        if: success()\n",
            ),
        ),
        ("drop-cancelled-check", healthy.replace("'cancelled'", "'success'")),
        ("drop-skipped-check", healthy.replace("'skipped'", "'success'")),
        ("drop-failure-check", healthy.replace("'failure'", "'success'")),
        (
            "drop-arm64-leg",
            healthy.replace(
                "          - os: ubuntu-24.04-arm\n            python-version: '3.15'\n",
                "",
            ),
        ),
        (
            "drop-expected-arm64-leg",
            healthy.replace("            ubuntu-24.04-arm-py3.15\n", ""),
        ),
        ("direct-pytest", healthy.replace("run: just check", "run: uv run --frozen pytest")),
        (
            "edit-python-version-file",
            healthy.replace(
                "run: just check",
                "run: echo 3.14 > .python-version && just check",
            ),
        ),
        (
            "record-signal-always",
            healthy.replace(
                "      - name: Record leg success signal\n",
                "      - name: Record leg success signal\n        if: always()\n",
            ),
        ),
        (
            "upload-signal-always",
            healthy.replace(
                "      - name: Upload leg success signal\n",
                "      - name: Upload leg success signal\n        if: always()\n",
            ),
        ),
        (
            "upload-ignore-missing",
            healthy.replace("if-no-files-found: error", "if-no-files-found: ignore"),
        ),
        (
            "download-no-merge",
            healthy.replace("merge-multiple: true", "merge-multiple: false"),
        ),
        (
            "run-expr-injection",
            healthy.replace(
                "run: just check",
                "run: echo ${{ github.head_ref }} && just check",
            ),
        ),
        (
            "uses-secrets",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets.NPM_TOKEN }}\n        run: just check",
            ),
        ),
        ("unpin-checkout", _unpin_external_action(healthy, "actions/checkout")),
        ("unpin-upload", _unpin_external_action(healthy, "actions/upload-artifact")),
        ("unpin-download", _unpin_external_action(healthy, "actions/download-artifact")),
    )


def _setup_action_mutations(healthy: str) -> tuple[tuple[str, str], ...]:
    """Build negative-control mutations derived from a healthy composite setup action.

    Returns:
        Tuple of `(label, mutated_yaml)` pairs for deliberately broken setup actions.
    """
    return (
        ("unpin-just", re.sub(r"rust-just==\d+\.\d+\.\d+", "rust-just", healthy)),
        ("unpin-uv", re.sub(r"version:\s*['\"]\d+\.\d+\.\d+['\"]", "version: 'latest'", healthy)),
        (
            "disable-uv-cache",
            healthy.replace(
                "enable-cache: ${{ inputs.cache == 'true' }}",
                "enable-cache: false",
            ),
        ),
        (
            "wrong-uv-cache-glob",
            healthy.replace(
                "cache-dependency-glob: uv.lock",
                "cache-dependency-glob: pyproject.toml",
            ),
        ),
        ("in-tree-prek-home", healthy.replace("PREK_HOME=$HOME/.cache/prek", "PREK_HOME=.prek")),
        ("drop-prek-home-step", _remove_yaml_step(healthy, "Set PREK_HOME")),
        ("drop-prek-restore", _remove_yaml_step(healthy, "Restore prek cache")),
        (
            "drop-prek-populated-check",
            _remove_yaml_step(healthy, "Check whether prek cache was populated"),
        ),
        ("drop-prek-save", _remove_yaml_step(healthy, "Save prek cache")),
        ("unpin-setup-uv", _unpin_external_action(healthy, "astral-sh/setup-uv")),
        ("unpin-cache-restore", _unpin_external_action(healthy, "actions/cache/restore")),
        ("unpin-cache-save", _unpin_external_action(healthy, "actions/cache/save")),
        (
            "pass-github-token-to-init",
            healthy.replace(
                "run: just initialize",
                "env:\n        GITHUB_TOKEN: ${{ github.token }}\n      run: just initialize",
            ),
        ),
        (
            "run-expr-injection",
            healthy.replace(
                "run: just initialize",
                "run: UV_PYTHON=${{ inputs.python-version }} just initialize",
            ),
        ),
    )


def test_ci_workflow_meets_contract() -> None:
    """`.github/workflows/ci.yml` satisfies all ticket 09 security, matrix, and check rules."""
    assert CI_WORKFLOW.is_file(), f"missing {CI_WORKFLOW}"
    errors = _validate_ci_workflow_text(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_ci_workflow_validator_catches_regressions() -> None:
    """Negative controls prove CI validation rejects weakened permissions, matrix, or signals."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    for label, mutated in _ci_workflow_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter workflow"
        assert _validate_ci_workflow_text(mutated), f"mutation {label!r} escaped validation"


def test_ci_workflow_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate action SHA/tag bumps still pass while unpinned refs fail."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    bumped = _bump_external_action_pins(healthy)
    assert bumped != healthy
    assert _validate_ci_workflow_text(bumped) == []

    for repo in ("actions/checkout", "actions/upload-artifact", "actions/download-artifact"):
        unpinned = _unpin_external_action(bumped, repo)
        assert unpinned != bumped
        assert _validate_ci_workflow_text(unpinned)


def test_setup_action_meets_contract_and_matches_repo_pins() -> None:
    """`.github/actions/setup/action.yml` meets contract and matches repo uv/Python pins."""
    assert SETUP_ACTION.is_file(), f"missing {SETUP_ACTION}"
    text = SETUP_ACTION.read_text(encoding="utf-8")
    errors = _validate_setup_action_text(text)
    assert errors == [], "\n".join(errors)

    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    required_uv = pyproject["tool"]["uv"]["required-version"]
    assert isinstance(required_uv, str)
    assert required_uv.startswith("==")
    expected_uv = required_uv.removeprefix("==").strip()
    assert f"version: '{expected_uv}'" in text

    expected_py = PYTHON_VERSION_FILE.read_text(encoding="utf-8").strip()
    assert re.search(
        rf"^\s*python-version:\s*\n(?:[^\n]*\n){{1,4}}\s*default:\s*['\"]"
        rf"{re.escape(expected_py)}['\"]\s*$",
        text,
        re.MULTILINE,
    )


def test_setup_action_validator_catches_regressions() -> None:
    """Negative controls prove setup validation catches unpinned tools, secrets, or lost caches."""
    healthy = SETUP_ACTION.read_text(encoding="utf-8")
    for label, mutated in _setup_action_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter setup action"
        assert _validate_setup_action_text(mutated), f"mutation {label!r} escaped validation"


def test_setup_action_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate pin bumps in setup/action.yml pass and unpinned actions still fail."""
    healthy = SETUP_ACTION.read_text(encoding="utf-8")
    bumped = _bump_external_action_pins(healthy)
    bumped = re.sub(r"(version:\s*['\"])\d+\.\d+\.\d+(['\"])", r"\g<1>99.0.0\g<2>", bumped)
    bumped = re.sub(r"rust-just==\d+\.\d+\.\d+", "rust-just==99.0.0", bumped)

    assert bumped != healthy
    assert _validate_setup_action_text(bumped) == []

    for repo in ("astral-sh/setup-uv", "actions/cache/restore", "actions/cache/save"):
        unpinned = _unpin_external_action(bumped, repo)
        assert unpinned != bumped
        assert _validate_setup_action_text(unpinned)


@pytest.mark.anyio
async def test_check_summary_verification_script_enforces_results_and_leg_signals(
    tmp_path: Path,
) -> None:
    """The `check` job's bash script passes only when results and every leg signal are valid."""
    bash_bin = shutil.which("bash")
    assert bash_bin is not None, "bash executable not found on PATH"

    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    script = _extract_verify_script(ci_text)
    expected_legs = _parse_expected_legs(_strip_yaml_comments(ci_text))
    assert expected_legs

    signal_dir = tmp_path / "signals"
    await anyio.Path(signal_dir).mkdir()
    for leg in expected_legs:
        await anyio.Path(signal_dir / f"gate-ok-{leg}").write_text(
            f"gate-ok-{leg}\n",
            encoding="utf-8",
        )

    base_env = isolated_git_env(
        {
            "NEEDED_RESULTS": "success",
            "HAS_BAD_RESULT": "false",
            "SIGNAL_DIR": str(signal_dir),
            "EXPECTED_LEGS": "\n".join(expected_legs) + "\n",
        },
    )

    ok_proc = await anyio.run_process([bash_bin, "-c", script], env=base_env, check=False)
    assert ok_proc.returncode == 0, ok_proc.stderr.decode("utf-8", errors="replace")

    bad_result_env = {**base_env, "NEEDED_RESULTS": "failure", "HAS_BAD_RESULT": "true"}
    bad_result_proc = await anyio.run_process(
        [bash_bin, "-c", script],
        env=bad_result_env,
        check=False,
    )
    assert bad_result_proc.returncode != 0
    assert "required job did not succeed" in bad_result_proc.stderr.decode("utf-8")

    empty_results_env = {**base_env, "NEEDED_RESULTS": ""}
    empty_results_proc = await anyio.run_process(
        [bash_bin, "-c", script],
        env=empty_results_env,
        check=False,
    )
    assert empty_results_proc.returncode != 0

    dropped_leg = expected_legs[-1]
    dropped_file = anyio.Path(signal_dir / f"gate-ok-{dropped_leg}")
    await dropped_file.unlink()
    missing_proc = await anyio.run_process([bash_bin, "-c", script], env=base_env, check=False)
    assert missing_proc.returncode != 0
    assert dropped_leg in missing_proc.stderr.decode("utf-8")

    await dropped_file.write_text("gate-ok-tampered\n", encoding="utf-8")
    tampered_proc = await anyio.run_process([bash_bin, "-c", script], env=base_env, check=False)
    assert tampered_proc.returncode != 0
    assert dropped_leg in tampered_proc.stderr.decode("utf-8")


@pytest.mark.anyio
@pytest.mark.parametrize("github_actions_val", ["true", None])
async def test_check_runner_logs_python_version_and_forwards_github_annotations(
    tmp_path: Path,
    github_actions_val: str | None,
) -> None:
    """`scripts/check.py` logs Python version, forwards `GITHUB_ACTIONS`, and preserves stdout."""
    repo = tmp_path / "repo"
    await anyio.Path(repo).mkdir()
    await run_git(repo, "init")
    await anyio.Path(repo / "tracked.txt").write_text("ok\n", encoding="utf-8")
    await run_git(repo, "add", "tracked.txt")
    await run_git(repo, "commit", "-m", "initial")

    annotation = "::warning file=docs/specs/receiver.allium,line=1::example finding"
    env_log = tmp_path / "ga.log"
    fake_just_py = tmp_path / "fake_just.py"
    await anyio.Path(fake_just_py).write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(env_log)!r}).write_text("
        "str(os.environ.get('GITHUB_ACTIONS')), encoding='utf-8')\n"
        "if os.environ.get('GITHUB_ACTIONS'):\n"
        f"    sys.stdout.write({annotation!r} + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    fake_just = tmp_path / "fake-just"
    await anyio.Path(fake_just).write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake_just_py))} "$@"\n',
        encoding="utf-8",
    )
    fake_just.chmod(0o755)

    env = isolated_git_env()
    if github_actions_val is not None:
        env["GITHUB_ACTIONS"] = github_actions_val
    else:
        env.pop("GITHUB_ACTIONS", None)

    proc = await anyio.run_process(
        [sys.executable, str(CHECK_SCRIPT), "--just", str(fake_just), "spec-gate"],
        cwd=repo,
        env=env,
        check=False,
    )

    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, stderr
    assert re.search(r"^Python \d+\.\d+\.\d+$", stdout, re.MULTILINE)
    assert await anyio.Path(env_log).read_text(encoding="utf-8") == str(github_actions_val)
    if github_actions_val is not None:
        assert annotation in stdout.splitlines()
    else:
        assert annotation not in stdout
