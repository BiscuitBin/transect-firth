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
JUSTFILE = REPO_ROOT / "Justfile"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
PYTHON_VERSION_FILE = REPO_ROOT / ".python-version"

USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")
RUN_HEADER_RE = re.compile(r"^(?P<indent>[ \t]*)(?:-\s*)?run:[ \t]*(?P<rest>.*)$")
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
FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"\bsecrets\s*\.", re.IGNORECASE),
    re.compile(r"\bsecrets\s*\[", re.IGNORECASE),
    re.compile(r"\btojson\s*\(\s*secrets\b", re.IGNORECASE),
    re.compile(r"\bGITHUB_TOKEN\b"),
    re.compile(r"\bgithub\.token\b", re.IGNORECASE),
)
HAS_BAD_RESULT_LINE = (
    "HAS_BAD_RESULT: ${{ contains(needs.*.result, 'failure') "
    "|| contains(needs.*.result, 'cancelled') "
    "|| contains(needs.*.result, 'skipped') }}"
)
HEX_SHA_LEN = 40
EXPECTED_MATRIX = (
    ("ubuntu-latest", "3.14"),
    ("ubuntu-latest", "3.15"),
    ("ubuntu-24.04-arm", "3.15"),
    ("macos-latest", "3.15"),
)
EXPECTED_GATE_STEP_NAMES = (
    "Check out repository",
    "Set up toolchain and worktree",
    "Run full check",
    "Record leg success signal",
    "Upload leg success signal",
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
    """Remove whole-line `#` comments for structural YAML inspection.

    Returns:
        Text with comment-only lines omitted.
    """
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _extract_jobs(text: str) -> dict[str, str]:
    """Split a workflow's `jobs:` mapping into `{job_id: raw_job_text}` entries.

    Returns:
        Mapping from job ID to its raw indented YAML block.
    """
    lines = text.splitlines(keepends=True)
    jobs_start: int | None = None
    for idx, line in enumerate(lines):
        if re.match(r"^jobs:\s*(?:#.*)?$", line):
            jobs_start = idx + 1
            break
    if jobs_start is None:
        return {}

    jobs: dict[str, list[str]] = {}
    current_job: str | None = None
    for line in lines[jobs_start:]:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.strip() and not stripped.startswith("#") and indent == 0:
            break
        job_match = re.match(r"^  ([A-Za-z_][A-Za-z0-9_-]*):\s*(?:#.*)?$", line)
        if job_match is not None:
            current_job = job_match.group(1)
            jobs[current_job] = [line]
        elif current_job is not None:
            jobs[current_job].append(line)
    return {name: "".join(chunk) for name, chunk in jobs.items()}


def _extract_steps(block: str) -> list[str]:
    """Split a job or composite action `steps:` sequence into individual step blocks.

    Returns:
        Ordered list of raw YAML step strings.
    """
    lines = block.splitlines(keepends=True)
    steps_idx: int | None = None
    steps_indent = 0
    for idx, line in enumerate(lines):
        match = re.match(r"^([ ]*)steps:\s*(?:#.*)?$", line)
        if match is not None:
            steps_idx = idx + 1
            steps_indent = len(match.group(1))
            break
    if steps_idx is None:
        return []

    steps: list[list[str]] = []
    step_indent: int | None = None
    for line in lines[steps_idx:]:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.strip() and not stripped.startswith("#") and indent <= steps_indent:
            break
        if step_indent is None and stripped.startswith("- "):
            step_indent = indent
        if step_indent is not None and indent == step_indent and stripped.startswith("- "):
            steps.append([line])
        elif steps:
            steps[-1].append(line)
    return ["".join(step) for step in steps]


def _collect_indented_lines(
    lines: list[str],
    start: int,
    base_indent: int,
    *,
    stop_on_blank_or_comment: bool,
) -> tuple[int, list[str]]:
    """Collect lines more indented than `base_indent` starting at `start`.

    Returns:
        Tuple of `(next_index, collected_lines)`.
    """
    collected: list[str] = []
    idx = start
    while idx < len(lines):
        body_line = lines[idx]
        if not body_line.strip():
            if stop_on_blank_or_comment:
                break
            collected.append("")
            idx += 1
            continue
        if stop_on_blank_or_comment and body_line.lstrip().startswith("#"):
            break
        line_indent = len(body_line) - len(body_line.lstrip(" "))
        if line_indent <= base_indent:
            break
        collected.append(body_line.strip() if stop_on_blank_or_comment else body_line)
        idx += 1
    return (idx, collected)


def _extract_run_blocks(text: str) -> list[tuple[int, str]]:
    """Extract every `run:` scalar (single-line, block, or plain multiline) from raw YAML.

    Returns:
        List of `(1-based start line, raw run content)` pairs including `#` shell comments.
    """
    blocks: list[tuple[int, str]] = []
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = None if line.lstrip().startswith("#") else RUN_HEADER_RE.match(line)
        if match is None:
            idx += 1
            continue
        start_line = idx + 1
        base_indent = len(match.group("indent"))
        rest = match.group("rest").strip()
        is_block_scalar = bool(re.match(r"^[|>][+-]?\d*(?:\s+#.*)?$", rest))
        if is_block_scalar or not rest:
            idx, collected = _collect_indented_lines(
                lines,
                idx + 1,
                base_indent,
                stop_on_blank_or_comment=False,
            )
            blocks.append((start_line, "\n".join(collected)))
            continue
        idx, tail = _collect_indented_lines(
            lines,
            idx + 1,
            base_indent,
            stop_on_blank_or_comment=True,
        )
        blocks.append((start_line, "\n".join([rest, *tail])))
    return blocks


def _find_run_block_expressions(text: str) -> list[str]:
    """Detect `${{ ... }}` interpolation inside any `run:` block, including `#` comment lines.

    Returns:
        Validation error messages for any interpolated `run:` block.
    """
    return [
        f"line {start_line}: run block must not interpolate GitHub expressions"
        for start_line, content in _extract_run_blocks(text)
        if "${{" in content
    ]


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


def _parse_gate_matrix_legs(gate_body: str) -> list[str]:
    """Extract `<os>-py<python-version>` identifiers from `gate`'s matrix definition.

    Returns:
        Ordered list of matrix leg identifiers.
    """
    return [
        f"{match.group('os')}-py{match.group('py')}"
        for match in MATRIX_PAIR_RE.finditer(gate_body)
    ]


def _parse_expected_legs(check_body: str) -> list[str]:
    """Extract expected leg identifiers declared in the `check` job's `EXPECTED_LEGS`.

    Returns:
        List of expected leg names, or empty list if not declared.
    """
    match = EXPECTED_LEGS_RE.search(check_body)
    if match is None:
        return []
    return match.group("legs").split()


def _parse_needs(job_body: str) -> list[str]:
    """Parse `needs:` from a job block supporting scalar, flow list, and block list forms.

    Returns:
        List of job IDs named in `needs:`.
    """
    flow_match = re.search(r"^    needs:\s*\[([^\]]+)\]\s*$", job_body, re.MULTILINE)
    if flow_match is not None:
        return [
            item.strip().strip("'\"") for item in flow_match.group(1).split(",") if item.strip()
        ]
    scalar_match = re.search(
        r"^    needs:\s*([A-Za-z_][A-Za-z0-9_-]*)\s*$",
        job_body,
        re.MULTILINE,
    )
    if scalar_match is not None:
        return [scalar_match.group(1)]
    block_match = re.search(
        r"^    needs:\s*\n(?P<items>(?:      -\s*[A-Za-z_][A-Za-z0-9_-]*\s*\n)+)",
        job_body,
        re.MULTILINE,
    )
    if block_match is not None:
        return re.findall(
            r"^\s*-\s*([A-Za-z_][A-Za-z0-9_-]*)\s*$",
            block_match.group("items"),
            re.MULTILINE,
        )
    return []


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


def _validate_no_secrets_or_tokens(body: str, label: str) -> list[str]:
    """Ensure neither repository secrets nor explicit GitHub tokens are referenced.

    Returns:
        Validation error messages for any forbidden secret or token reference.
    """
    return [
        f"{label} must not reference secrets or tokens ({pattern.pattern})"
        for pattern in FORBIDDEN_SECRET_PATTERNS
        if pattern.search(body)
    ]


def _validate_ci_triggers_and_security(body: str, jobs: dict[str, str]) -> list[str]:
    """Check CI triggers, permissions, secrets, concurrency, and every checkout step.

    Returns:
        Validation error messages for any violated workflow-level rule.
    """
    concurrency_blocks = re.findall(r"^\s*concurrency:\s*$", body, re.MULTILINE)
    has_single_top_concurrency = len(concurrency_blocks) == 1 and bool(
        re.search(r"^concurrency:\s*$", body, re.MULTILINE),
    )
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
            bool(re.search(r"^permissions:\s*\n  contents:\s*read\s*$", body, re.MULTILINE)),
            "workflow must declare read-only 'permissions: contents: read'",
        ),
        (
            not re.search(r":\s*write\b", body),
            "workflow must not grant write permissions",
        ),
        (
            has_single_top_concurrency,
            "workflow must declare a single top-level concurrency block",
        ),
        (
            bool(
                re.search(
                    r"^  group:\s*ci-\$\{\{\s*github\.workflow\s*\}\}-"
                    r"\$\{\{\s*github\.event_name == 'pull_request' && github\.ref \|\| "
                    r"github\.run_id\s*\}\}\s*$",
                    body,
                    re.MULTILINE,
                ),
            ),
            "concurrency group must isolate non-pull-request runs via github.run_id",
        ),
        (
            bool(
                re.search(
                    r"^  cancel-in-progress:\s*"
                    r"\$\{\{\s*github\.event_name == 'pull_request'\s*\}\}\s*$",
                    body,
                    re.MULTILINE,
                ),
            ),
            "concurrency must cancel in-progress runs only on pull_request",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]
    errors.extend(_validate_no_secrets_or_tokens(body, "workflow"))
    for job_name, job_text in jobs.items():
        errors.extend(
            f"job {job_name!r} checkout step must set persist-credentials: false"
            for step in _extract_steps(_strip_yaml_comments(job_text))
            if re.search(r"\buses:\s*actions/checkout@", step)
            and not re.search(r"^\s+persist-credentials:\s*false\s*$", step, re.MULTILINE)
        )
    return errors


def _validate_ci_gate_matrix(gate_body: str) -> list[str]:
    """Check `gate`'s matrix legs and `fail-fast: false`.

    Returns:
        Validation error messages for missing or duplicate matrix legs.
    """
    errors: list[str] = []
    if not re.search(r"^\s+fail-fast:\s*false\s*$", gate_body, re.MULTILINE):
        errors.append("gate matrix strategy must set fail-fast: false")
    matrix_legs = _parse_gate_matrix_legs(gate_body)
    if len(matrix_legs) != len(set(matrix_legs)):
        errors.append("gate matrix contains duplicate os/python-version entries")
    for os_name, py_ver in EXPECTED_MATRIX:
        leg = f"{os_name}-py{py_ver}"
        if leg not in matrix_legs:
            errors.append(f"gate matrix missing {os_name} with Python {py_ver}")
    return errors


def _step_name(step: str) -> str:
    """Extract the `- name:` value from a step block.

    Returns:
        Step display name, or empty string if unnamed.
    """
    first_line = step.splitlines()[0] if step else ""
    match = re.match(r"^\s*-\s*name:\s*(.+?)\s*$", first_line)
    return match.group(1) if match is not None else ""


def _validate_gate_run_commands(gate_text: str) -> list[str]:
    """Verify `gate` runs only `just check`, no direct tools, and never edits `.python-version`.

    Returns:
        Validation error messages for disallowed commands in `gate` `run:` blocks.
    """
    errors: list[str] = []
    for line_no, run_content in _extract_run_blocks(gate_text):
        if re.search(r"(?<![A-Za-z0-9_])\.python-version\b", run_content):
            errors.append(
                f"line {line_no}: gate must not reference or edit .python-version directly",
            )
        errors.extend(
            f"line {line_no}: gate must not call {tool!r} directly outside just check"
            for tool in DISALLOWED_DIRECT_CI_TOOLS
            if re.search(rf"\b{re.escape(tool)}\b", run_content)
        )
        errors.extend(
            f"line {line_no}: gate must run 'just check', not 'just {just_call.group(1)}'"
            for just_call in re.finditer(r"\bjust\s+([A-Za-z0-9_-]+)", run_content)
            if just_call.group(1) != "check"
        )
    return errors


def _validate_ci_gate_job(gate_text: str) -> list[str]:
    """Check CI `gate` matrix, ordered steps, no bypasses, `just check`, and leg signal upload.

    Returns:
        Validation error messages for any violated `gate` job invariant.
    """
    gate_body = _strip_yaml_comments(gate_text)
    errors = _validate_ci_gate_matrix(gate_body)
    errors.extend(_validate_gate_run_commands(gate_text))

    steps = _extract_steps(gate_body)
    step_names = tuple(_step_name(step) for step in steps)
    if step_names != EXPECTED_GATE_STEP_NAMES:
        errors.append(
            f"gate steps must match {EXPECTED_GATE_STEP_NAMES!r}, found {step_names!r}",
        )
        return errors

    for name, step in zip(step_names, steps, strict=True):
        if re.search(r"^\s+if:\s*", step, re.MULTILINE):
            errors.append(f"gate step {name!r} must not declare an 'if:' condition")
        if re.search(r"^\s+continue-on-error:\s*true\s*$", step, re.MULTILINE):
            errors.append(f"gate step {name!r} must not set continue-on-error: true")

    _, setup_step, check_step, record_step, upload_step = steps
    step_checks = (
        (
            bool(
                re.search(
                    r"uses:\s*\./\.github/actions/setup\s*\n"
                    r"\s+with:\s*\n"
                    r"\s+python-version:\s*\$\{\{\s*matrix\.python-version\s*\}\}\s*$",
                    setup_step,
                    re.MULTILINE,
                ),
            ),
            "gate setup step must invoke ./.github/actions/setup with matrix.python-version",
        ),
        (
            bool(re.search(r"^\s+run:\s*just check\s*$", check_step, re.MULTILINE)),
            "gate check step must run 'just check'",
        ),
        (
            "printf '%s\\n' \"gate-ok-${LEG_OS}-py${LEG_PYTHON}\" "
            '> "${SIGNAL_DIR}/gate-ok-${LEG_OS}-py${LEG_PYTHON}"' in record_step,
            "gate record step must write gate-ok-<os>-py<python> into SIGNAL_DIR",
        ),
        (
            bool(
                re.search(
                    r"uses:\s*actions/upload-artifact@[0-9a-f]{40}[^\n]*\n"
                    r"\s+with:\s*\n"
                    r"\s+name:\s*gate-ok-\$\{\{\s*matrix\.os\s*\}\}-"
                    r"py\$\{\{\s*matrix\.python-version\s*\}\}\s*\n"
                    r"\s+path:\s*\$\{\{\s*runner\.temp\s*\}\}/"
                    r"gate-ok-\$\{\{\s*matrix\.os\s*\}\}-"
                    r"py\$\{\{\s*matrix\.python-version\s*\}\}\s*\n"
                    r"\s+if-no-files-found:\s*error\s*\n"
                    r"\s+overwrite:\s*true\s*\n",
                    upload_step,
                    re.MULTILINE,
                ),
            ),
            "gate upload step must upload per-leg signal with error-on-missing and overwrite",
        ),
    )
    errors.extend(msg for ok, msg in step_checks if not ok)
    return errors


def _validate_check_expected_legs(check_body: str, gate_body: str) -> list[str]:
    """Compare `check`'s `EXPECTED_LEGS` against `gate`'s declared matrix legs.

    Returns:
        Validation error messages if `EXPECTED_LEGS` is missing, duplicated, or out of sync.
    """
    matrix_legs = _parse_gate_matrix_legs(gate_body)
    expected_legs = _parse_expected_legs(check_body)
    if not expected_legs:
        return ["check job must declare EXPECTED_LEGS"]
    if len(expected_legs) != len(set(expected_legs)):
        return ["check job EXPECTED_LEGS contains duplicate entries"]
    if sorted(expected_legs) != sorted(matrix_legs):
        msg = (
            "check job EXPECTED_LEGS does not match gate matrix: "
            f"expected={sorted(expected_legs)} matrix={sorted(matrix_legs)}"
        )
        return [msg]
    return []


def _validate_ci_check_job(check_text: str, gate_body: str) -> list[str]:
    """Check summary `check` job enforces `needs.*.result` and every expected matrix leg.

    Returns:
        Validation error messages for any violated `check` job invariant.
    """
    check_body = _strip_yaml_comments(check_text)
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
    verify_step_re = re.compile(
        r"-\s*name:\s*Verify every expected job and matrix leg succeeded\s*\n"
        r"\s+if:\s*always\(\)\s*$",
        re.MULTILINE,
    )
    checks = (
        (
            bool(re.search(r"^    name:\s*check\s*$", check_body, re.MULTILINE)),
            "check job must set name: check",
        ),
        ("gate" in _parse_needs(check_body), "check job must include 'gate' in needs"),
        (
            bool(re.search(r"^    if:\s*always\(\)\s*$", check_body, re.MULTILINE)),
            "check job must set job-level 'if: always()'",
        ),
        (
            bool(download_re.search(check_body)),
            "check job must download gate-ok-* artifacts under if: always()",
        ),
        (
            bool(verify_step_re.search(check_body)),
            "check verification step must evaluate under if: always()",
        ),
        (
            bool(
                re.search(
                    rf"^\s+{re.escape(HAS_BAD_RESULT_LINE)}\s*$",
                    check_body,
                    re.MULTILINE,
                ),
            ),
            "check job must compute HAS_BAD_RESULT with '||' across failure, cancelled, skipped",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]
    errors.extend(
        "check steps must not set continue-on-error: true"
        for step in _extract_steps(check_body)
        if re.search(r"^\s+continue-on-error:\s*true\s*$", step, re.MULTILINE)
    )
    errors.extend(_validate_check_expected_legs(check_body, gate_body))
    return errors


def _validate_ci_workflow_text(text: str) -> list[str]:
    """Check ticket 09 invariants against a CI workflow YAML document.

    Returns:
        List of all validation error messages (empty when valid).
    """
    body = _strip_yaml_comments(text)
    jobs = _extract_jobs(text)
    errors = [
        *_validate_external_action_pins(text),
        *_find_run_block_expressions(text),
        *_validate_ci_triggers_and_security(body, jobs),
    ]
    gate_text = jobs.get("gate")
    check_text = jobs.get("check")
    if gate_text is None:
        errors.append("workflow must define a 'gate' job")
    else:
        errors.extend(_validate_ci_gate_job(gate_text))
    if check_text is None:
        errors.append("workflow must define a 'check' job")
    elif gate_text is not None:
        errors.extend(_validate_ci_check_job(check_text, _strip_yaml_comments(gate_text)))
    return errors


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
        r"[^\n]*\.pre-commit-\*\.yaml[^\n]*Justfile[^\n]*pyproject\.toml[^\n]*uv\.lock"
        r"[^\n]*scripts/\*\.py[^\n]*scripts/\*\.sh",
        re.MULTILINE,
    )
    populated_step_re = re.compile(
        r"-\s*name:\s*Check whether prek cache was populated\s*\n"
        r"\s+id:\s*prek-cache-state\s*\n"
        r"\s+if:\s*inputs\.cache == 'true' && inputs\.initialize == 'true'\s*\n"
        r"\s+shell:\s*bash\s*\n"
        r"\s+run:\s*\|\s*\n"
        r'\s+if \[ -d "\$HOME/\.cache/prek" \] '
        r'&& \[ -n "\$\(ls -A "\$HOME/\.cache/prek"\)" \]; then',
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
    cache_default_re = re.compile(
        r"^  cache:\s*\n(?:    [^\n]+\n){1,5}    default:\s*['\"]true['\"]\s*$",
        re.MULTILINE,
    )
    init_default_re = re.compile(
        r"^  initialize:\s*\n(?:    [^\n]+\n){1,5}    default:\s*['\"]true['\"]\s*$",
        re.MULTILINE,
    )
    checks = (
        (
            bool(re.search(r"^runs:\s*\n  using:\s*composite\s*$", body, re.MULTILINE)),
            "setup action must use 'using: composite'",
        ),
        (bool(cache_default_re.search(body)), "setup action cache input must default to 'true'"),
        (
            bool(init_default_re.search(body)),
            "setup action initialize input must default to 'true'",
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
            "setup action must restore ~/.cache/prek keyed on runner, python, hooks, and scripts",
        ),
        (
            bool(re.search(r"^\s*run:\s*just initialize\s*$", body, re.MULTILINE)),
            "setup action must run 'just initialize'",
        ),
        (
            bool(populated_step_re.search(body)),
            "setup action must inspect $HOME/.cache/prek before saving cache",
        ),
        (
            bool(save_step_re.search(body)),
            "setup action must save ~/.cache/prek under the restore step's primary key",
        ),
    )
    errors = [
        *_validate_external_action_pins(text),
        *_find_run_block_expressions(text),
        *_validate_no_secrets_or_tokens(body, "setup action"),
    ]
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
        ("has-bad-result-and", healthy.replace(" || ", " && ")),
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
        ("just-subrecipe", healthy.replace("run: just check", "run: just py-test")),
        (
            "gate-continue-on-error",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        continue-on-error: true\n"
                "        run: just check\n",
            ),
        ),
        (
            "edit-python-version-file",
            healthy.replace(
                "run: just check",
                "run: echo 3.14 > .python-version && just check",
            ),
        ),
        (
            "record-signal-always-before-env",
            healthy.replace(
                "      - name: Record leg success signal\n",
                "      - name: Record leg success signal\n        if: always()\n",
            ),
        ),
        (
            "record-signal-always-after-env",
            healthy.replace(
                "        run: printf '%s\\n'",
                "        if: always()\n        run: printf '%s\\n'",
            ),
        ),
        (
            "upload-signal-always-after-with",
            healthy.replace(
                "          retention-days: 1\n",
                "          retention-days: 1\n        if: always()\n",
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
            "run-expr-injection-inline",
            healthy.replace(
                "run: just check",
                "run: echo ${{ github.head_ref }} && just check",
            ),
        ),
        (
            "run-expr-injection-comment-in-block",
            healthy.replace(
                "          set -euo pipefail\n",
                "          # ${{ github.event.pull_request.title }}\n"
                "          set -euo pipefail\n",
            ),
        ),
        (
            "run-expr-injection-plain-multiline",
            healthy.replace(
                "        run: just check\n",
                "        run:\n          echo ${{ github.head_ref }}\n",
            ),
        ),
        (
            "uses-secrets-dot",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets.NPM_TOKEN }}\n        run: just check",
            ),
        ),
        (
            "uses-secrets-index",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets['NPM_TOKEN'] }}\n        run: just check",
            ),
        ),
        (
            "uses-tojson-secrets",
            healthy.replace(
                "run: just check",
                "env:\n          DUMP: ${{ toJSON(secrets) }}\n        run: just check",
            ),
        ),
        (
            "uses-github-token",
            healthy.replace(
                "run: just check",
                "env:\n          GITHUB_TOKEN: ${{ github.token }}\n        run: just check",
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
        ("cache-default-false", healthy.replace("default: 'true'", "default: 'false'", 1)),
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
        (
            "fake-prek-populated-check",
            healthy.replace(
                'if [ -d "$HOME/.cache/prek" ] && [ -n "$(ls -A "$HOME/.cache/prek")" ]; then',
                "if true; then",
            ),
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
        (
            "run-expr-injection-in-block-comment",
            healthy.replace(
                "        uv tool install rust-just==1.59.0\n",
                "        # ${{ inputs.python-version }}\n"
                "        uv tool install rust-just==1.59.0\n",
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


def test_ci_workflow_allows_future_jobs_and_enforces_checkout_safety() -> None:
    """Adding a later ticket's job (e.g. ticket 13 image) passes; unsafe checkouts still fail."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    extra_job = (
        "  image:\n"
        "    name: image\n"
        "    strategy:\n"
        "      matrix:\n"
        "        include:\n"
        "          - os: ubuntu-latest\n"
        "            python-version: '3.15'\n"
        "    runs-on: ${{ matrix.os }}\n"
        "    steps:\n"
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n"
        "          persist-credentials: false\n"
        "      - name: Build and smoke image\n"
        "        run: just image-smoke\n\n"
    )
    flow_needs = healthy.replace("  check:\n", f"{extra_job}  check:\n").replace(
        "    needs: [gate]\n",
        "    needs: [gate, image]\n",
    )
    assert _validate_ci_workflow_text(flow_needs) == []

    block_needs = flow_needs.replace(
        "    needs: [gate, image]\n",
        "    needs:\n      - gate\n      - image\n",
    )
    assert _validate_ci_workflow_text(block_needs) == []

    unsafe_checkout = flow_needs.replace(
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n"
        "          persist-credentials: false\n",
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n",
    )
    assert _validate_ci_workflow_text(unsafe_checkout)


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
    assert re.search(
        rf"^\s*version:\s*['\"]{re.escape(expected_uv)}['\"]\s*$",
        text,
        re.MULTILINE,
    )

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


def test_justfile_preserves_ci_and_python_override_env_vars() -> None:
    """`Justfile` must preserve `GITHUB_ACTIONS`, `UV_PYTHON`, and `PREK_HOME` for CI."""
    justfile_text = JUSTFILE.read_text(encoding="utf-8")
    for var in ("GITHUB_ACTIONS", "UV_PYTHON", "PREK_HOME"):
        assert not re.search(rf"^\s*unexport\s+{var}\b", justfile_text, re.MULTILINE)
        assert f"-u {var}" not in justfile_text


async def _run_verify_script(script: str, env: dict[str, str]) -> tuple[int, str]:
    """Run the `check` verification bash script with `env` and return `(returncode, stderr)`.

    Returns:
        Tuple of process exit code and decoded stderr output.
    """
    bash_bin = shutil.which("bash")
    assert bash_bin is not None, "bash executable not found on PATH"
    proc = await anyio.run_process([bash_bin, "-c", script], env=env, check=False)
    return (proc.returncode, proc.stderr.decode("utf-8", errors="replace"))


@pytest.mark.anyio
async def test_check_summary_verification_script_enforces_results_and_leg_signals(
    tmp_path: Path,
) -> None:
    """The `check` job's bash script passes only when results and every leg signal are valid."""
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    script = _extract_verify_script(ci_text)
    expected_legs = _parse_gate_matrix_legs(_strip_yaml_comments(_extract_jobs(ci_text)["gate"]))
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

    rc, err = await _run_verify_script(script, base_env)
    assert rc == 0, err

    rc, err = await _run_verify_script(
        script,
        {**base_env, "NEEDED_RESULTS": "failure", "HAS_BAD_RESULT": "true"},
    )
    assert rc != 0
    assert "required job did not succeed" in err

    rc, _ = await _run_verify_script(script, {**base_env, "NEEDED_RESULTS": ""})
    assert rc != 0

    dropped_leg = expected_legs[-1]
    dropped_file = anyio.Path(signal_dir / f"gate-ok-{dropped_leg}")
    await dropped_file.unlink()
    rc, err = await _run_verify_script(script, base_env)
    assert rc != 0
    assert dropped_leg in err

    await dropped_file.write_text("gate-ok-tampered\n", encoding="utf-8")
    rc, err = await _run_verify_script(script, base_env)
    assert rc != 0
    assert dropped_leg in err


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("github_actions_val", "exit_code"),
    [("true", 0), ("true", 1), (None, 0)],
)
async def test_check_runner_logs_python_version_and_forwards_github_annotations(
    tmp_path: Path,
    github_actions_val: str | None,
    exit_code: int,
) -> None:
    """`scripts/check.py` logs Python version, forwards `GITHUB_ACTIONS`, and preserves stdout."""
    repo = tmp_path / "repo"
    await anyio.Path(repo).mkdir()
    await run_git(repo, "init")
    await anyio.Path(repo / "tracked.txt").write_text("ok\n", encoding="utf-8")
    await run_git(repo, "add", "tracked.txt")
    await run_git(repo, "commit", "-m", "initial")

    annotation = "::error file=docs/specs/receiver.allium,line=1::example finding"
    env_log = tmp_path / "ga.log"
    fake_just_py = tmp_path / "fake_just.py"
    await anyio.Path(fake_just_py).write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(env_log)!r}).write_text("
        "str(os.environ.get('GITHUB_ACTIONS')), encoding='utf-8')\n"
        "if os.environ.get('GITHUB_ACTIONS'):\n"
        f"    sys.stdout.write({annotation!r} + '\\n')\n"
        "    sys.stdout.flush()\n"
        f"raise SystemExit({exit_code})\n",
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
    assert proc.returncode == exit_code, stderr
    assert re.search(r"^Python \d+\.\d+\.\d+$", stdout, re.MULTILINE)
    assert await anyio.Path(env_log).read_text(encoding="utf-8") == str(github_actions_val)
    if github_actions_val is not None:
        assert annotation in stdout.splitlines()
    else:
        assert annotation not in stdout
