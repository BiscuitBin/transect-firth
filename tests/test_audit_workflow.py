# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract and negative-control tests for `just audit` and `.github/workflows/audit.yml`."""

import re
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

REPO_ROOT = Path(__file__).resolve().parent.parent
AUDIT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "audit.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
JUSTFILE = REPO_ROOT / "Justfile"

USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")
RECIPE_HEADER_RE = re.compile(r"^(?P<name>[A-Za-z0-9_-]+)(?:\s+[^:]*)?:")
EXPECTED_CRON_FIELDS = 5
MONDAY_DOW_TOKENS = frozenset({"1", "mon"})
HEX_SHA_LEN = 40
EXPECTED_AUDIT_CONCURRENCY_GROUP = (
    "audit-${{ github.workflow }}-"
    "${{ github.event_name == 'pull_request' && github.ref || github.run_id }}"
)
EXPECTED_CANCEL_IN_PROGRESS = "${{ github.event_name == 'pull_request' }}"
ALLOWED_AUDIT_TRIGGERS = frozenset({"pull_request", "schedule", "workflow_dispatch"})
FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"\bsecrets\s*\.", re.IGNORECASE),
    re.compile(r"\bsecrets\s*\[", re.IGNORECASE),
    re.compile(r"\btojson\s*\(\s*secrets\b", re.IGNORECASE),
    re.compile(r"\bGITHUB_TOKEN\b"),
    re.compile(r"\bgithub\.token\b", re.IGNORECASE),
)
EXPECTED_AUDIT_STEP_NAMES = (
    "Check out repository",
    "Set up uv and just",
    "Audit locked dependencies",
)


def _load_yaml(text: str) -> object:
    """Parse YAML 1.2 safely using `ruamel.yaml` while rejecting duplicate mapping keys.

    Returns:
        Parsed YAML document object.
    """
    loader = YAML(typ="safe", pure=True)
    loader.allow_duplicate_keys = False
    parsed: object = loader.load(text)
    return parsed


def _as_dict(value: object) -> dict[str, object] | None:
    """Narrow a parsed YAML object to a string-keyed mapping when possible.

    Returns:
        A `dict[str, object]` if `value` is a string-keyed mapping, otherwise `None`.
    """
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return {str(key): item for key, item in value.items()}


def _as_step_list(value: object) -> list[dict[str, object]] | None:
    """Narrow a parsed YAML `steps` value to a list of string-keyed step mappings.

    Returns:
        List of step dicts if valid, otherwise `None`.
    """
    if not isinstance(value, list):
        return None
    steps: list[dict[str, object]] = []
    for item in value:
        step = _as_dict(item)
        if step is None:
            return None
        steps.append(step)
    return steps


def _walk_yaml_strings(value: object) -> list[str]:
    """Collect every string key and scalar string value in a parsed YAML tree.

    Returns:
        Flat list of all string keys and string values.
    """
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, list):
        for item in value:
            found.extend(_walk_yaml_strings(item))
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                found.append(key)
            found.extend(_walk_yaml_strings(item))
    return found


def _collect_parsed_uses(value: object) -> list[str]:
    """Collect every `uses` value from parsed YAML mappings.

    Returns:
        List of string `uses` targets.
    """
    found: list[str] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_collect_parsed_uses(item))
    elif isinstance(value, dict):
        uses = value.get("uses")
        if isinstance(uses, str):
            found.append(uses)
        for item in value.values():
            found.extend(_collect_parsed_uses(item))
    return found


def _extract_recipe_block(justfile_text: str, recipe_name: str) -> str | None:
    """Extract the body of one top-level Justfile recipe, or `None` if absent.

    Returns:
        Full recipe header and indented body lines, or `None` when not defined.
    """
    lines = justfile_text.splitlines()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        match = RECIPE_HEADER_RE.match(line)
        if match is not None and match.group("name") == recipe_name:
            start_idx = idx
            break
    if start_idx is None:
        return None

    collected = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        if line and not line[0].isspace():
            break
        collected.append(line)
    return "\n".join(collected)


def _validate_justfile_audit(justfile_text: str) -> list[str]:
    """Verify `Justfile` defines `audit` with `uv audit --locked` and keeps it out of `check`.

    Returns:
        Validation error messages for missing or misconfigured `audit` recipes.
    """
    errors: list[str] = []
    audit_block = _extract_recipe_block(justfile_text, "audit")
    if audit_block is None:
        errors.append("Justfile must define an 'audit' recipe")
    else:
        body_lines = [
            line.strip()
            for line in audit_block.splitlines()[1:]
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if body_lines != ["uv audit --locked"]:
            errors.append(
                f"Justfile 'audit' recipe must run only 'uv audit --locked', got {body_lines!r}",
            )

    check_block = _extract_recipe_block(justfile_text, "check")
    if check_block is None:
        errors.append("Justfile must define a 'check' recipe")
    elif re.search(r"\baudit\b", check_block):
        errors.append("Justfile 'check' recipe must not include 'audit'")
    return errors


def _validate_external_action_pins(text: str, parsed: dict[str, object]) -> list[str]:
    """Verify every external `uses:` is pinned to a 40-char SHA with a `# vX.Y.Z` comment.

    Returns:
        Validation error messages for any unpinned or uncommented external action.
    """
    errors: list[str] = []
    raw_targets: list[str] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if raw_line.lstrip().startswith("#"):
            continue
        match = USES_PIN_RE.match(raw_line)
        if match is None:
            continue
        target, trailing = match.group(1).strip("'\""), match.group(2)
        if target.startswith("./"):
            continue
        raw_targets.append(target)
        if not SHA_USES_RE.match(target):
            errors.append(f"line {line_no}: external action {target!r} is not pinned to a 40-SHA")
        if not VERSION_COMMENT_RE.search(trailing):
            errors.append(
                f"line {line_no}: external action {target!r} is missing a '# vX.Y.Z' comment",
            )
    if not raw_targets:
        errors.append("expected at least one pinned external action")

    parsed_external = [
        target for target in _collect_parsed_uses(parsed) if not target.startswith("./")
    ]
    errors.extend(
        f"parsed external action {target!r} is not pinned to a 40-SHA"
        for target in parsed_external
        if not SHA_USES_RE.match(target)
    )
    if len(raw_targets) != len(parsed_external):
        errors.append(
            "every external 'uses:' must be a single-line pinned reference with '# vX.Y.Z'",
        )
    return errors


def _validate_schedule_entry(entry: object) -> list[str]:
    """Validate one `schedule:` entry is a fixed-time weekly Monday cron expression.

    Returns:
        Validation error messages for a malformed or non-Monday cron entry.
    """
    entry_dict = _as_dict(entry)
    cron = entry_dict.get("cron") if entry_dict is not None else None
    if not isinstance(cron, str) or not cron.strip():
        return ["schedule entry must define a non-empty cron string"]
    fields = cron.strip().split()
    if len(fields) != EXPECTED_CRON_FIELDS:
        return [f"cron {cron!r} must have {EXPECTED_CRON_FIELDS} fields"]
    minute, hour, dom, month, dow = fields
    checks = (
        (
            minute.isdigit() and hour.isdigit(),
            f"audit schedule {cron!r} must specify fixed minute and hour",
        ),
        (
            dom == "*" and month == "*",
            f"audit schedule {cron!r} must run weekly (dom='*', month='*')",
        ),
        (
            dow.lower() in MONDAY_DOW_TOKENS,
            f"audit schedule {cron!r} must run on Mondays (dow=1), got {dow!r}",
        ),
    )
    return [msg for ok, msg in checks if not ok]


def _validate_audit_triggers(doc: dict[str, object]) -> list[str]:
    """Require unfiltered `pull_request`, weekly Monday `schedule`, and `workflow_dispatch`.

    Returns:
        Validation error messages for missing, filtered, or non-Monday triggers.
    """
    triggers = _as_dict(doc.get("on"))
    if triggers is None:
        return ["audit workflow must define an 'on' trigger mapping"]

    extra = sorted(set(triggers) - ALLOWED_AUDIT_TRIGGERS)
    checks = (
        (not extra, f"audit workflow declares unexpected trigger(s): {extra}"),
        (
            "pull_request" in triggers and triggers["pull_request"] in (None, {}),
            "audit workflow must declare an unfiltered 'pull_request:' trigger",
        ),
        (
            "workflow_dispatch" in triggers and triggers["workflow_dispatch"] in (None, {}),
            "audit workflow must declare an unfiltered 'workflow_dispatch:' trigger",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]

    raw_schedule = triggers.get("schedule")
    if not isinstance(raw_schedule, list) or not raw_schedule:
        return [*errors, "audit workflow must declare a non-empty 'schedule:' list"]
    for entry in raw_schedule:
        errors.extend(_validate_schedule_entry(entry))
    return errors


def _validate_job_security(job_id: str, raw_job: object) -> list[str]:
    """Verify a job does not override concurrency, escalate permissions, or interpolate `run:`.

    Returns:
        Validation error messages for job-level security regressions.
    """
    job = _as_dict(raw_job)
    if job is None:
        return [f"job {job_id!r} must be a mapping"]
    job_perms = job.get("permissions")
    checks = (
        ("concurrency" not in job, f"job {job_id!r} must not override top-level concurrency"),
        (
            job_perms is None or job_perms == {"contents": "read"},
            f"job {job_id!r} must not escalate token permissions",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]
    steps = _as_step_list(job.get("steps")) or []
    errors.extend(
        f"job {job_id!r} step {idx}: run must not interpolate expressions"
        for idx, step in enumerate(steps, start=1)
        if isinstance(step.get("run"), str) and "${{" in str(step.get("run"))
    )
    return errors


def _validate_audit_security_and_concurrency(
    doc: dict[str, object],
    jobs: dict[str, object],
) -> list[str]:
    """Verify read-only token permissions, PR-only concurrency cancellation, and no secrets.

    Returns:
        Validation error messages for security or concurrency regressions.
    """
    errors: list[str] = [
        f"audit workflow must not reference secrets or tokens ({pattern.pattern})"
        for text in _walk_yaml_strings(doc)
        for pattern in FORBIDDEN_SECRET_PATTERNS
        if pattern.search(text)
    ]

    concurrency = _as_dict(doc.get("concurrency"))
    top_checks = (
        (doc.get("name") != "CI", "audit workflow must not share the 'CI' workflow name"),
        (
            doc.get("permissions") == {"contents": "read"},
            "audit workflow must declare read-only 'permissions: contents: read'",
        ),
        (concurrency is not None, "audit workflow must declare top-level concurrency"),
        (
            concurrency is None or concurrency.get("group") == EXPECTED_AUDIT_CONCURRENCY_GROUP,
            "audit concurrency group must isolate scheduled and manual runs via github.run_id",
        ),
        (
            concurrency is None
            or concurrency.get("cancel-in-progress") == EXPECTED_CANCEL_IN_PROGRESS,
            "audit concurrency must cancel in-progress runs only on pull_request",
        ),
    )
    errors.extend(msg for ok, msg in top_checks if not ok)
    for job_id, raw_job in jobs.items():
        errors.extend(_validate_job_security(job_id, raw_job))
    return errors


def _validate_audit_steps(steps: list[dict[str, object]]) -> list[str]:
    """Validate step names, checkout safety, setup delegation, and `just audit` invocation.

    Returns:
        Validation error messages for step-level audit regressions.
    """
    names = tuple(step.get("name") for step in steps)
    if names != EXPECTED_AUDIT_STEP_NAMES:
        return [f"audit job steps must match {EXPECTED_AUDIT_STEP_NAMES!r}, got {names!r}"]

    errors = [
        f"audit step {idx} must not declare {forbidden!r}"
        for idx, step in enumerate(steps, start=1)
        for forbidden in ("continue-on-error", "if")
        if forbidden in step
    ]
    checkout_step, setup_step, audit_step = steps
    checkout_uses = checkout_step.get("uses")
    checkout_with = _as_dict(checkout_step.get("with"))
    setup_with = _as_dict(setup_step.get("with"))
    run_cmd = audit_step.get("run")

    checks = (
        (
            isinstance(checkout_uses, str) and checkout_uses.startswith("actions/checkout@"),
            "audit first step must use actions/checkout",
        ),
        (
            checkout_with is not None and checkout_with.get("persist-credentials") is False,
            "audit checkout step must set persist-credentials: false",
        ),
        (
            setup_step.get("uses") == "./.github/actions/setup",
            "audit setup step must use ./.github/actions/setup",
        ),
        (
            setup_with is not None and setup_with.get("initialize") == "false",
            "audit setup step must pass initialize: 'false'",
        ),
        (
            isinstance(run_cmd, str) and run_cmd.strip() == "just audit",
            f"audit step must run 'just audit', got {run_cmd!r}",
        ),
    )
    errors.extend(msg for ok, msg in checks if not ok)
    return errors


def _validate_audit_job(jobs: dict[str, object]) -> list[str]:
    """Validate the single `audit` job delegates setup and runs `just audit`.

    Returns:
        Validation error messages for job-level or step-level audit regressions.
    """
    job_checks = (
        ("check" not in jobs, "audit workflow must not define a job named 'check'"),
        (
            set(jobs) == {"audit"},
            f"audit workflow must define only the 'audit' job, got {sorted(jobs)!r}",
        ),
    )
    errors = [msg for ok, msg in job_checks if not ok]

    job = _as_dict(jobs.get("audit"))
    if job is None:
        return [*errors, "audit workflow must define job 'audit'"]

    meta_checks = (
        (job.get("name") == "audit", f"audit job must set name: audit, got {job.get('name')!r}"),
        (
            job.get("runs-on") == "ubuntu-latest",
            f"audit job must run on 'ubuntu-latest', got {job.get('runs-on')!r}",
        ),
        ("if" not in job, "audit job must not declare a conditional 'if:'"),
        (
            "continue-on-error" not in job,
            "audit job must not silence vulnerabilities with 'continue-on-error'",
        ),
    )
    errors.extend(msg for ok, msg in meta_checks if not ok)

    steps = _as_step_list(job.get("steps"))
    if steps is None:
        return [*errors, "audit job must define a steps list"]
    errors.extend(_validate_audit_steps(steps))
    return errors


def _normalize_needs(raw_needs: object) -> list[str]:
    """Normalize a job's `needs` value to a list of strings.

    Returns:
        List of needed job names.
    """
    if isinstance(raw_needs, str):
        return [raw_needs]
    if isinstance(raw_needs, list) and all(isinstance(item, str) for item in raw_needs):
        return [str(item) for item in raw_needs]
    return []


def _validate_ci_does_not_require_audit(ci_text: str) -> list[str]:
    """Verify `.github/workflows/ci.yml` never includes `audit` in `check.needs` or its jobs.

    Returns:
        Validation error messages if `audit` leaked into the required CI workflow.
    """
    try:
        parsed = _load_yaml(ci_text)
    except YAMLError as exc:
        return [f"invalid CI YAML: {exc}"]
    doc = _as_dict(parsed)
    jobs = _as_dict(doc.get("jobs")) if doc is not None else None
    if jobs is None:
        return ["CI workflow must define a 'jobs' mapping"]
    errors: list[str] = []
    if "audit" in jobs:
        errors.append("CI workflow must not define an 'audit' job")
    check_job = _as_dict(jobs.get("check"))
    if check_job is None:
        errors.append("CI workflow must define summary job 'check'")
    elif "audit" in _normalize_needs(check_job.get("needs")):
        errors.append("CI required 'check' job must not depend on 'audit'")
    return errors


def _validate_audit_workflow_text(text: str, ci_text: str) -> list[str]:
    """Parse and validate `.github/workflows/audit.yml` against all ticket 11 invariants.

    Returns:
        List of validation error messages (empty when valid).
    """
    try:
        parsed = _load_yaml(text)
    except YAMLError as exc:
        return [f"invalid audit YAML: {exc}"]
    doc = _as_dict(parsed)
    if doc is None:
        return ["audit workflow root must be a YAML mapping"]
    jobs = _as_dict(doc.get("jobs"))
    if jobs is None:
        return ["audit workflow must define a 'jobs' mapping"]

    return [
        *_validate_external_action_pins(text, doc),
        *_validate_audit_triggers(doc),
        *_validate_audit_security_and_concurrency(doc, jobs),
        *_validate_audit_job(jobs),
        *_validate_ci_does_not_require_audit(ci_text),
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


def _audit_workflow_mutations(healthy: str) -> tuple[tuple[str, str], ...]:
    """Build negative-control mutations derived from a healthy audit workflow.

    Returns:
        Tuple of `(label, mutated_yaml)` pairs for deliberately broken audit workflows.
    """
    return (
        ("name-ci", healthy.replace("name: Vulnerability Audit", "name: CI")),
        (
            "pr-paths-filter",
            healthy.replace("  pull_request:\n", "  pull_request:\n    paths: ['uv.lock']\n"),
        ),
        ("drop-workflow-dispatch", healthy.replace("  workflow_dispatch:\n", "")),
        ("non-monday-cron", healthy.replace("cron: '15 4 * * 1'", "cron: '15 4 * * 5'")),
        ("daily-cron", healthy.replace("cron: '15 4 * * 1'", "cron: '15 4 * * *'")),
        ("monthly-cron", healthy.replace("cron: '15 4 * * 1'", "cron: '15 4 1 * 1'")),
        ("write-permission", healthy.replace("contents: read", "contents: write")),
        (
            "persist-credentials",
            healthy.replace("persist-credentials: false", "persist-credentials: true"),
        ),
        (
            "cancel-scheduled",
            healthy.replace(
                "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
                "cancel-in-progress: true",
            ),
        ),
        (
            "shared-schedule-group",
            healthy.replace(
                "github.event_name == 'pull_request' && github.ref || github.run_id",
                "github.ref",
            ),
        ),
        ("job-named-check", healthy.replace("  audit:\n", "  check:\n")),
        ("job-conditional-if", healthy.replace("  audit:\n", "  audit:\n    if: false\n")),
        (
            "job-continue-on-error",
            healthy.replace("  audit:\n", "  audit:\n    continue-on-error: true\n"),
        ),
        (
            "setup-step-conditional-if",
            healthy.replace(
                "      - name: Set up uv and just\n",
                "      - name: Set up uv and just\n        if: false\n",
            ),
        ),
        (
            "step-conditional-if",
            healthy.replace(
                "      - name: Audit locked dependencies\n",
                "      - name: Audit locked dependencies\n        if: false\n",
            ),
        ),
        (
            "step-continue-on-error",
            healthy.replace(
                "      - name: Audit locked dependencies\n",
                "      - name: Audit locked dependencies\n        continue-on-error: true\n",
            ),
        ),
        ("direct-uv-audit", healthy.replace("run: just audit", "run: uv audit --locked")),
        (
            "run-expr-injection",
            healthy.replace("run: just audit", "run: echo ${{ github.ref }} && just audit"),
        ),
        (
            "uses-secrets",
            healthy.replace(
                "run: just audit",
                "env:\n          TOK: ${{ secrets.AUDIT_TOKEN }}\n        run: just audit",
            ),
        ),
        ("initialize-true", healthy.replace("initialize: 'false'", "initialize: 'true'")),
        ("unpin-checkout", _unpin_external_action(healthy, "actions/checkout")),
        (
            "duplicate-yaml-key",
            healthy.replace(
                "timeout-minutes: 10\n",
                "timeout-minutes: 10\n    timeout-minutes: 5\n",
            ),
        ),
    )


def test_justfile_audit_recipe_is_locked_and_excluded_from_check() -> None:
    """`Justfile` defines `audit` running `uv audit --locked` and keeps it outside `check`."""
    errors = _validate_justfile_audit(JUSTFILE.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_justfile_audit_validator_catches_regressions() -> None:
    """Negative controls prove Justfile checks reject unlocked audit or leaking into `check`."""
    healthy = JUSTFILE.read_text(encoding="utf-8")
    mutations = (
        ("unlocked-audit", healthy.replace("uv audit --locked", "uv audit")),
        (
            "audit-in-check",
            healthy.replace(
                'scripts/check.py --just "{{just_executable()}}" \\\n',
                'scripts/check.py --just "{{just_executable()}}" \\\n        audit \\\n',
            ),
        ),
        (
            "missing-audit",
            re.sub(r"^audit:\n\s+uv audit --locked\n", "", healthy, flags=re.MULTILINE),
        ),
    )
    for label, mutated in mutations:
        assert mutated != healthy, f"mutation {label!r} did not alter Justfile"
        assert _validate_justfile_audit(mutated), f"mutation {label!r} escaped validation"


def test_audit_workflow_meets_contract() -> None:
    """`.github/workflows/audit.yml` meets trigger, security, and non-required rules."""
    assert AUDIT_WORKFLOW.is_file(), f"missing {AUDIT_WORKFLOW}"
    errors = _validate_audit_workflow_text(
        AUDIT_WORKFLOW.read_text(encoding="utf-8"),
        CI_WORKFLOW.read_text(encoding="utf-8"),
    )
    assert errors == [], "\n".join(errors)


def test_audit_workflow_validator_catches_regressions() -> None:
    """Negative controls prove audit validation rejects trigger, cron, and security drift."""
    healthy = AUDIT_WORKFLOW.read_text(encoding="utf-8")
    ci_healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    for label, mutated in _audit_workflow_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter audit workflow"
        assert _validate_audit_workflow_text(mutated, ci_healthy), (
            f"mutation {label!r} escaped validation"
        )

    ci_with_audit_need = ci_healthy.replace(
        "      - macos-arm64-py315\n",
        "      - macos-arm64-py315\n      - audit\n",
    )
    assert ci_with_audit_need != ci_healthy
    assert _validate_audit_workflow_text(healthy, ci_with_audit_need)


def test_audit_workflow_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate action SHA/tag bumps still pass while unpinned refs and mutations fail."""
    healthy = AUDIT_WORKFLOW.read_text(encoding="utf-8")
    ci_healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    bumped = _bump_external_action_pins(healthy)
    assert bumped != healthy
    assert _validate_audit_workflow_text(bumped, ci_healthy) == []

    unpinned = _unpin_external_action(bumped, "actions/checkout")
    assert unpinned != bumped
    assert _validate_audit_workflow_text(unpinned, ci_healthy)

    for label, mutated in _audit_workflow_mutations(bumped):
        assert mutated != bumped, f"mutation {label!r} did not alter bumped audit workflow"
        assert _validate_audit_workflow_text(mutated, ci_healthy), (
            f"mutation {label!r} escaped validation after Renovate bump"
        )
