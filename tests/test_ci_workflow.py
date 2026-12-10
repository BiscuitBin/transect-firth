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
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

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
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"\bsecrets\s*\.", re.IGNORECASE),
    re.compile(r"\bsecrets\s*\[", re.IGNORECASE),
    re.compile(r"\btojson\s*\(\s*secrets\b", re.IGNORECASE),
    re.compile(r"\bGITHUB_TOKEN\b"),
    re.compile(r"\bgithub\.token\b", re.IGNORECASE),
)
EXPECTED_CONCURRENCY_GROUP = (
    "ci-${{ github.workflow }}-"
    "${{ github.event_name == 'pull_request' && github.ref || github.run_id }}"
)
EXPECTED_CANCEL_IN_PROGRESS = "${{ github.event_name == 'pull_request' }}"
EXPECTED_NEEDED_RESULTS_EXPR = "${{ join(needs.*.result, ' ') }}"
EXPECTED_HAS_NON_SUCCESS_EXPR = (
    "${{ contains(needs.*.result, 'failure') "
    "|| contains(needs.*.result, 'cancelled') "
    "|| contains(needs.*.result, 'skipped') }}"
)
EXPECTED_SAVE_PREK_IF = (
    "inputs.cache == 'true' && inputs.initialize == 'true' "
    "&& steps.prek-cache.outputs.cache-hit != 'true' "
    "&& steps.prek-cache-state.outputs.populated == 'true'"
)
HEX_SHA_LEN = 40
REQUIRED_GATE_JOBS: dict[str, tuple[str, str]] = {
    "linux-x86_64-py314": ("ubuntu-latest", "3.14"),
    "linux-x86_64-py315": ("ubuntu-latest", "3.15"),
    "linux-aarch64-py315": ("ubuntu-24.04-arm", "3.15"),
    "macos-arm64-py315": ("macos-latest", "3.15"),
}
EXPECTED_GATE_STEP_NAMES = (
    "Check out repository",
    "Set up toolchain and worktree",
    "Run full check",
)
REQUIRED_IMAGE_JOBS: dict[str, tuple[str, str]] = {
    "image-linux-amd64": ("ubuntu-latest", "linux/amd64"),
    "image-linux-arm64": ("ubuntu-24.04-arm", "linux/arm64"),
}
EXPECTED_IMAGE_STEP_NAMES = (
    "Check out repository",
    "Set up uv and just",
    "Build and smoke container image",
)
EXPECTED_SETUP_STEPS: tuple[tuple[str, str | None], ...] = (
    ("Set up uv", None),
    ("Set PREK_HOME", "inputs.initialize == 'true'"),
    ("Install just", None),
    ("Restore prek cache", "inputs.cache == 'true' && inputs.initialize == 'true'"),
    ("Initialize worktree", "inputs.initialize == 'true'"),
    ("Verify Python version", "inputs.initialize == 'true'"),
    (
        "Check whether prek cache was populated",
        "inputs.cache == 'true' && inputs.initialize == 'true'",
    ),
    ("Save prek cache", EXPECTED_SAVE_PREK_IF),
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
DISALLOWED_SIGNAL_ACTIONS = ("actions/upload-artifact", "actions/download-artifact")
ALLOWED_TRIGGERS = frozenset({"pull_request", "push", "workflow_dispatch"})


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


def _validate_no_secrets_or_tokens(parsed: dict[str, object], label: str) -> list[str]:
    """Ensure no parsed YAML string references repository secrets or explicit GitHub tokens.

    Returns:
        Validation error messages for any forbidden secret or token reference.
    """
    errors: list[str] = []
    for text in _walk_yaml_strings(parsed):
        errors.extend(
            f"{label} must not reference secrets or tokens ({pattern.pattern})"
            for pattern in FORBIDDEN_SECRET_PATTERNS
            if pattern.search(text)
        )
    return errors


def _validate_no_run_expressions(steps: list[dict[str, object]], owner: str) -> list[str]:
    """Reject `${{ ... }}` interpolation inside any parsed step `run:` scalar.

    Returns:
        Validation error messages for any interpolated `run:` string.
    """
    errors: list[str] = []
    for idx, step in enumerate(steps, start=1):
        run_cmd = step.get("run")
        if isinstance(run_cmd, str) and "${{" in run_cmd:
            errors.append(f"{owner} step {idx}: run script must not interpolate expressions")
    return errors


def _validate_ci_triggers(doc: dict[str, object]) -> list[str]:
    """Require an unfiltered `pull_request` trigger and a `push` trigger scoped only to `main`.

    Returns:
        Validation error messages for invalid or filtered trigger configuration.
    """
    triggers = _as_dict(doc.get("on"))
    if triggers is None:
        return ["workflow must define an 'on' trigger mapping"]

    errors: list[str] = []
    extra_triggers = sorted(set(triggers) - ALLOWED_TRIGGERS)
    if extra_triggers:
        errors.append(f"workflow declares unexpected trigger(s): {extra_triggers}")
    if "pull_request" not in triggers or triggers["pull_request"] not in (None, {}):
        errors.append("workflow must declare an unfiltered 'pull_request:' trigger")
    if triggers.get("push") != {"branches": ["main"]}:
        errors.append("workflow 'push' trigger must be scoped solely to branches: ['main']")
    if "workflow_dispatch" in triggers and triggers["workflow_dispatch"] not in (None, {}):
        errors.append("workflow_dispatch trigger must not declare unexpected filters")
    return errors


def _validate_job_checkouts_and_artifacts(
    job_id: str,
    steps: list[dict[str, object]],
) -> list[str]:
    """Verify every checkout sets `persist-credentials: false` and no artifact signal is used.

    Returns:
        Validation error messages for unsafe checkouts or forbidden artifact steps.
    """
    errors: list[str] = []
    for step in steps:
        uses = step.get("uses")
        if not isinstance(uses, str):
            continue
        if uses.startswith("actions/checkout@"):
            with_cfg = _as_dict(step.get("with"))
            if with_cfg is None or with_cfg.get("persist-credentials") is not False:
                errors.append(f"job {job_id!r} checkout step must set persist-credentials: false")
        if any(uses.startswith(f"{repo}@") for repo in DISALLOWED_SIGNAL_ACTIONS):
            errors.append(f"job {job_id!r} must not use {uses!r} for check signaling")
    return errors


def _validate_ci_security_and_concurrency(
    doc: dict[str, object],
    jobs: dict[str, object],
) -> list[str]:
    """Verify read-only permissions, PR-only concurrency, no secrets, and safe checkouts.

    Returns:
        Validation error messages for security or concurrency regressions.
    """
    errors = _validate_no_secrets_or_tokens(doc, "workflow")
    if doc.get("permissions") != {"contents": "read"}:
        errors.append("workflow must declare read-only 'permissions: contents: read'")

    concurrency = _as_dict(doc.get("concurrency"))
    if concurrency is None:
        errors.append("workflow must declare top-level concurrency")
    else:
        if concurrency.get("group") != EXPECTED_CONCURRENCY_GROUP:
            errors.append("concurrency group must isolate non-pull-request runs via github.run_id")
        if concurrency.get("cancel-in-progress") != EXPECTED_CANCEL_IN_PROGRESS:
            errors.append("concurrency must cancel in-progress runs only on pull_request")

    for job_id, raw_job in jobs.items():
        job = _as_dict(raw_job)
        if job is None:
            errors.append(f"job {job_id!r} must be a mapping")
            continue
        if "concurrency" in job:
            errors.append(f"job {job_id!r} must not override top-level concurrency")
        job_perms = job.get("permissions")
        if job_perms is not None and job_perms != {"contents": "read"}:
            errors.append(f"job {job_id!r} must not escalate token permissions")
        steps = _as_step_list(job.get("steps"))
        if steps is None:
            continue
        errors.extend(_validate_no_run_expressions(steps, f"job {job_id!r}"))
        errors.extend(_validate_job_checkouts_and_artifacts(job_id, steps))
    return errors


def _validate_gate_all_runs(job_id: str, steps: list[dict[str, object]]) -> list[str]:
    """Reject direct CI tool calls, non-`check` just recipes, or `.python-version` edits.

    Returns:
        Validation error messages for any disallowed command in `steps`.
    """
    errors: list[str] = []
    for step in steps:
        run_cmd = step.get("run")
        if not isinstance(run_cmd, str):
            continue
        if re.search(r"(?<![A-Za-z0-9_])\.python-version\b", run_cmd):
            errors.append(f"job {job_id!r} must not reference or edit .python-version directly")
        errors.extend(
            f"job {job_id!r} must not call {tool!r} directly outside just check"
            for tool in DISALLOWED_DIRECT_CI_TOOLS
            if re.search(rf"\b{re.escape(tool)}\b", run_cmd)
        )
        errors.extend(
            f"job {job_id!r} must invoke 'just check', not 'just {match.group(1)}'"
            for match in re.finditer(r"\bjust\s+([A-Za-z0-9_-]+)", run_cmd)
            if match.group(1) != "check"
        )
    return errors


def _validate_required_gate_steps(
    job_id: str,
    steps: list[dict[str, object]],
    expected_python: str,
) -> list[str]:
    """Validate step order, forbidden keys, setup delegation, and `just check` on a gate job.

    Returns:
        Validation error messages for step-level gate regressions.
    """
    errors = _validate_gate_all_runs(job_id, steps)
    for idx, step in enumerate(steps, start=1):
        if "if" in step:
            errors.append(f"required job {job_id!r} step {idx} must not declare 'if:'")
        if "continue-on-error" in step:
            errors.append(
                f"required job {job_id!r} step {idx} must not declare 'continue-on-error'",
            )

    names = tuple(step.get("name") for step in steps)
    if names != EXPECTED_GATE_STEP_NAMES:
        errors.append(
            f"required job {job_id!r} steps must match {EXPECTED_GATE_STEP_NAMES!r}, "
            f"got {names!r}",
        )
        return errors

    checkout_step, setup_step, check_step = steps
    uses_checkout = checkout_step.get("uses")
    if not isinstance(uses_checkout, str) or not uses_checkout.startswith("actions/checkout@"):
        errors.append(f"required job {job_id!r} first step must use actions/checkout")

    setup_with = _as_dict(setup_step.get("with"))
    if setup_step.get("uses") != "./.github/actions/setup":
        errors.append(f"required job {job_id!r} setup step must use ./.github/actions/setup")
    if setup_with is None or setup_with.get("python-version") != expected_python:
        actual_py = None if setup_with is None else setup_with.get("python-version")
        errors.append(
            f"required job {job_id!r} must pass python-version {expected_python!r} to setup, "
            f"got {actual_py!r}",
        )

    run_cmd = check_step.get("run")
    if not isinstance(run_cmd, str) or run_cmd.strip() != "just check":
        errors.append(f"job {job_id!r} check step must run 'just check', got {run_cmd!r}")
    return errors


def _validate_required_gate_job(
    job_id: str,
    raw_job: object,
    expected_runner: str,
    expected_python: str,
) -> list[str]:
    """Validate one required platform/Python job is bound to its exact runner and Python pin.

    Returns:
        Validation error messages for any violated required-job invariant.
    """
    job = _as_dict(raw_job)
    if job is None:
        return [f"required job {job_id!r} is missing or not a mapping"]

    runner_msg = (
        f"required job {job_id!r} must bind runs-on to {expected_runner!r}, "
        f"got {job.get('runs-on')!r}"
    )
    checks = (
        (
            "strategy" not in job,
            f"required job {job_id!r} must be a standalone job without strategy/matrix",
        ),
        ("if" not in job, f"required job {job_id!r} must not declare a conditional 'if:'"),
        (
            "continue-on-error" not in job,
            f"required job {job_id!r} must not declare 'continue-on-error'",
        ),
        (job.get("runs-on") == expected_runner, runner_msg),
    )
    errors = [msg for ok, msg in checks if not ok]
    steps = _as_step_list(job.get("steps"))
    if steps is None:
        errors.append(f"required job {job_id!r} must define a steps sequence")
        return errors
    errors.extend(_validate_required_gate_steps(job_id, steps, expected_python))
    return errors


def _normalize_needs(raw_needs: object) -> list[str]:
    """Normalize a job's `needs` value (string or list of strings) to a list of job IDs.

    Returns:
        List of needed job names, or empty list if invalid/absent.
    """
    if isinstance(raw_needs, str):
        return [raw_needs]
    if isinstance(raw_needs, list) and all(isinstance(item, str) for item in raw_needs):
        return [str(item) for item in raw_needs]
    return []


def _validate_check_step(step: dict[str, object]) -> list[str]:
    """Validate the single verification step inside the `check` summary job.

    Returns:
        Validation error messages for any violated `check` step invariant.
    """
    env = _as_dict(step.get("env"))
    run_cmd = step.get("run")
    checks = (
        ("continue-on-error" not in step, "check step must not declare 'continue-on-error'"),
        (step.get("if") == "always()", "check verification step must set 'if: always()'"),
        (step.get("shell") == "bash", "check verification step must declare 'shell: bash'"),
        (
            env is not None and env.get("NEEDED_RESULTS") == EXPECTED_NEEDED_RESULTS_EXPR,
            "check step must pass join(needs.*.result, ' ') in NEEDED_RESULTS",
        ),
        (
            env is not None and env.get("HAS_NON_SUCCESS") == EXPECTED_HAS_NON_SUCCESS_EXPR,
            "check step must check failure, cancelled, and skipped with '||' in HAS_NON_SUCCESS",
        ),
        (
            isinstance(run_cmd, str) and "exit 1" in run_cmd,
            "check verification step must fail with 'exit 1' on non-success",
        ),
    )
    return [msg for ok, msg in checks if not ok]


def _validate_required_image_steps(
    job_id: str,
    steps: list[dict[str, object]],
    expected_platform: str,
) -> list[str]:
    """Validate step order, setup delegation, bash shell, and no-push image commands.

    Returns:
        Validation error messages for step-level image job regressions.
    """
    errors = [
        f"required image job {job_id!r} step {idx} must not declare {key!r}"
        for idx, step in enumerate(steps, start=1)
        for key in ("if", "continue-on-error")
        if key in step
    ]
    names = tuple(step.get("name") for step in steps)
    if names != EXPECTED_IMAGE_STEP_NAMES:
        errors.append(
            f"required image job {job_id!r} steps must match {EXPECTED_IMAGE_STEP_NAMES!r}, "
            f"got {names!r}",
        )
        return errors

    checkout_step, setup_step, run_step = steps
    uses_checkout = checkout_step.get("uses")
    setup_with = _as_dict(setup_step.get("with"))
    run_cmd = run_step.get("run")
    expected_lines = [
        f"just image --platform {expected_platform}",
        f"just image-smoke --platform {expected_platform}",
    ]
    actual_lines = (
        [line.strip() for line in run_cmd.splitlines() if line.strip()]
        if isinstance(run_cmd, str)
        else []
    )
    checks = (
        (
            isinstance(uses_checkout, str) and uses_checkout.startswith("actions/checkout@"),
            f"required image job {job_id!r} first step must use actions/checkout",
        ),
        (
            setup_step.get("uses") == "./.github/actions/setup",
            f"required image job {job_id!r} setup step must use ./.github/actions/setup",
        ),
        (
            setup_with is not None
            and setup_with.get("python-version") == "3.15"
            and setup_with.get("initialize") == "false",
            (
                f"required image job {job_id!r} setup must set python-version '3.15' and "
                "initialize 'false'"
            ),
        ),
        (
            run_step.get("shell") == "bash",
            f"required image job {job_id!r} build/smoke step must declare 'shell: bash'",
        ),
        (
            actual_lines == expected_lines,
            f"required image job {job_id!r} must run {expected_lines!r}, got {actual_lines!r}",
        ),
        (
            not (isinstance(run_cmd, str) and "--push" in run_cmd),
            f"required image job {job_id!r} must never push container images",
        ),
    )
    errors.extend(msg for ok, msg in checks if not ok)
    return errors


def _validate_required_image_job(
    job_id: str,
    raw_job: object,
    expected_runner: str,
    expected_platform: str,
) -> list[str]:
    """Validate one required native Linux image build-and-smoke job.

    Returns:
        Validation error messages for any violated image-job invariant.
    """
    job = _as_dict(raw_job)
    if job is None:
        return [f"required image job {job_id!r} is missing or not a mapping"]

    runner_msg = (
        f"required image job {job_id!r} must bind runs-on to {expected_runner!r}, "
        f"got {job.get('runs-on')!r}"
    )
    checks = (
        (
            "strategy" not in job,
            f"required image job {job_id!r} must be a standalone job without strategy/matrix",
        ),
        ("if" not in job, f"required image job {job_id!r} must not declare a conditional 'if:'"),
        (
            "continue-on-error" not in job,
            f"required image job {job_id!r} must not declare 'continue-on-error'",
        ),
        (job.get("runs-on") == expected_runner, runner_msg),
    )
    errors = [msg for ok, msg in checks if not ok]
    steps = _as_step_list(job.get("steps"))
    if steps is None:
        errors.append(f"required image job {job_id!r} must define a steps sequence")
        return errors
    errors.extend(_validate_required_image_steps(job_id, steps, expected_platform))
    return errors


def _validate_ci_check_job(raw_check: object) -> list[str]:
    """Validate the single required `check` summary job derives its verdict from `needs.*.result`.

    Returns:
        Validation error messages for any violated `check` job invariant.
    """
    check = _as_dict(raw_check)
    if check is None:
        return ["workflow must define summary job 'check'"]

    needs = _normalize_needs(check.get("needs"))
    required_needs = set(REQUIRED_GATE_JOBS) | set(REQUIRED_IMAGE_JOBS)
    missing_needs = sorted(required_needs - set(needs))
    checks = (
        (check.get("name") == "check", "check job must set name: check"),
        (check.get("if") == "always()", "check job must set job-level 'if: always()'"),
        ("continue-on-error" not in check, "check job must not declare 'continue-on-error'"),
        (
            not missing_needs,
            f"check job needs is missing required gate job(s): {missing_needs}",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]
    steps = _as_step_list(check.get("steps"))
    if steps is None or len(steps) != 1:
        errors.append("check job must contain exactly one verification step")
        return errors
    errors.extend(_validate_check_step(steps[0]))
    return errors


def _validate_ci_workflow_text(text: str) -> list[str]:
    """Parse and validate a CI workflow YAML document against all ticket 09 and 13 invariants.

    Returns:
        List of all validation error messages (empty when valid).
    """
    try:
        parsed = _load_yaml(text)
    except YAMLError as exc:
        return [f"invalid YAML: {exc}"]

    doc = _as_dict(parsed)
    if doc is None:
        return ["CI workflow root must be a YAML mapping"]

    jobs = _as_dict(doc.get("jobs"))
    if jobs is None:
        return ["CI workflow must define a 'jobs' mapping"]

    errors = [
        *_validate_external_action_pins(text, doc),
        *_validate_ci_triggers(doc),
        *_validate_ci_security_and_concurrency(doc, jobs),
    ]
    for job_id, (expected_runner, expected_python) in REQUIRED_GATE_JOBS.items():
        errors.extend(
            _validate_required_gate_job(
                job_id,
                jobs.get(job_id),
                expected_runner,
                expected_python,
            ),
        )
    for job_id, (expected_runner, expected_platform) in REQUIRED_IMAGE_JOBS.items():
        errors.extend(
            _validate_required_image_job(
                job_id,
                jobs.get(job_id),
                expected_runner,
                expected_platform,
            ),
        )
    errors.extend(_validate_ci_check_job(jobs.get("check")))
    check_doc = _as_dict(jobs.get("check"))
    if check_doc is not None:
        for needed_id in _normalize_needs(check_doc.get("needs")):
            needed_job = _as_dict(jobs.get(needed_id))
            if needed_job is None:
                errors.append(f"check job needs unknown job {needed_id!r}")
                continue
            if "continue-on-error" in needed_job:
                errors.append(f"needed job {needed_id!r} must not declare 'continue-on-error'")
            needed_steps = _as_step_list(needed_job.get("steps")) or []
            errors.extend(
                f"needed job {needed_id!r} step {idx} must not declare 'continue-on-error'"
                for idx, step in enumerate(needed_steps, start=1)
                if "continue-on-error" in step
            )
    return errors


def _validate_setup_uv_and_just(
    uv_step: dict[str, object],
    prek_home: dict[str, object],
    just_step: dict[str, object],
) -> list[str]:
    """Validate `Set up uv`, `Set PREK_HOME`, and `Install just` steps in the setup action.

    Returns:
        Validation error messages for uv, PREK_HOME, or rust-just step regressions.
    """
    errors: list[str] = []
    uv_with = _as_dict(uv_step.get("with"))
    uv_uses = uv_step.get("uses")
    uv_ok = all(
        (
            isinstance(uv_uses, str) and uv_uses.startswith("astral-sh/setup-uv@"),
            uv_with is not None,
            uv_with is not None and isinstance(uv_with.get("version"), str),
            uv_with is not None and bool(SEMVER_RE.match(str(uv_with.get("version")))),
            uv_with is not None
            and uv_with.get("python-version") == "${{ inputs.python-version }}",
            uv_with is not None and uv_with.get("enable-cache") == "${{ inputs.cache == 'true' }}",
            uv_with is not None and uv_with.get("cache-dependency-glob") == "uv.lock",
        ),
    )
    if not uv_ok:
        errors.append(
            "setup action must pin uv, export UV_PYTHON via python-version, "
            "and key uv cache on uv.lock",
        )

    if prek_home.get("run") != 'echo "PREK_HOME=$HOME/.cache/prek" >> "$GITHUB_ENV"':
        errors.append("setup action must export PREK_HOME=$HOME/.cache/prek outside worktree")

    just_run = just_step.get("run")
    just_lines = (
        [line.strip() for line in just_run.splitlines() if line.strip()]
        if isinstance(just_run, str)
        else []
    )
    match just_lines:
        case [install_cmd, 'uv tool dir --bin >> "$GITHUB_PATH"'] if re.fullmatch(
            r"uv tool install rust-just==\d+\.\d+\.\d+",
            install_cmd,
        ):
            pass
        case _:
            errors.append(
                "setup action must install exact-pinned rust-just and update GITHUB_PATH",
            )
    return errors


def _validate_setup_prek_and_init(
    restore: dict[str, object],
    init_step: dict[str, object],
    verify_py: dict[str, object],
    state_step: dict[str, object],
    save: dict[str, object],
) -> list[str]:
    """Validate prek cache restore/save, `just initialize`, and Python version verification.

    Returns:
        Validation error messages for prek cache, initialize, or Python check regressions.
    """
    errors: list[str] = []
    restore_with = _as_dict(restore.get("with"))
    restore_uses = restore.get("uses")
    restore_key = restore_with.get("key") if restore_with is not None else None
    required_key_tokens = (
        "runner.os",
        "runner.arch",
        "inputs.python-version",
        ".pre-commit-*.yaml",
        "Justfile",
        "pyproject.toml",
        "uv.lock",
        "scripts/*.py",
        "scripts/*.sh",
    )
    restore_ok = all(
        (
            restore.get("id") == "prek-cache",
            isinstance(restore_uses, str) and restore_uses.startswith("actions/cache/restore@"),
            restore_with is not None and restore_with.get("path") == "~/.cache/prek",
            isinstance(restore_key, str)
            and all(token in restore_key for token in required_key_tokens),
        ),
    )
    if not restore_ok:
        errors.append("setup action must restore ~/.cache/prek keyed on runner, python, and pins")

    if init_step.get("run") != "just initialize":
        errors.append("setup action must run 'just initialize'")

    verify_env = _as_dict(verify_py.get("env"))
    verify_run = verify_py.get("run")
    verify_ok = all(
        (
            verify_env == {"REQUESTED_PYTHON": "${{ inputs.python-version }}"},
            isinstance(verify_run, str) and ".venv/bin/python" in verify_run,
            isinstance(verify_run, str) and "sys.version_info.major" in verify_run,
            isinstance(verify_run, str) and "sys.version_info.minor" in verify_run,
            isinstance(verify_run, str) and '"$REQUESTED_PYTHON"' in verify_run,
            isinstance(verify_run, str) and "exit 1" in verify_run,
        ),
    )
    if not verify_ok:
        errors.append(
            "setup action must assert initialized .venv/bin/python major.minor equals "
            "inputs.python-version",
        )

    state_run = state_step.get("run")
    if (
        state_step.get("id") != "prek-cache-state"
        or not isinstance(state_run, str)
        or 'if [ -d "$HOME/.cache/prek" ] && [ -n "$(ls -A "$HOME/.cache/prek")" ]; then'
        not in state_run
    ):
        errors.append("setup action must inspect $HOME/.cache/prek before saving cache")

    save_with = _as_dict(save.get("with"))
    save_uses = save.get("uses")
    save_ok = all(
        (
            isinstance(save_uses, str) and save_uses.startswith("actions/cache/save@"),
            save_with is not None and save_with.get("path") == "~/.cache/prek",
            save_with is not None
            and save_with.get("key") == "${{ steps.prek-cache.outputs.cache-primary-key }}",
        ),
    )
    if not save_ok:
        errors.append("setup action must save ~/.cache/prek under restore step's primary key")
    return errors


def _validate_setup_steps_structure(steps: list[dict[str, object]]) -> list[str]:
    """Validate exact setup step order, exact step conditions, and bash shell declarations.

    Returns:
        Validation error messages for missing, extra, reordered, or misconditioned setup steps.
    """
    errors: list[str] = []
    for idx, step in enumerate(steps, start=1):
        if "continue-on-error" in step:
            errors.append(f"setup action step {idx} must not declare 'continue-on-error'")
        if "run" in step and step.get("shell") != "bash":
            errors.append(f"setup action step {idx} must declare 'shell: bash'")
        if "env" in step and step.get("name") != "Verify Python version":
            errors.append(f"setup action step {idx} must not declare unexpected 'env:' overrides")

    actual_signature = tuple((step.get("name"), step.get("if")) for step in steps)
    if actual_signature != EXPECTED_SETUP_STEPS:
        errors.append(
            f"setup action steps/conditions must match {EXPECTED_SETUP_STEPS!r}, "
            f"got {actual_signature!r}",
        )
        return errors

    uv_step, prek_home, just_step, restore, init_step, verify_py, state_step, save = steps
    errors.extend(_validate_setup_uv_and_just(uv_step, prek_home, just_step))
    errors.extend(_validate_setup_prek_and_init(restore, init_step, verify_py, state_step, save))
    return errors


def _validate_setup_action_text(text: str) -> list[str]:
    """Parse and validate `.github/actions/setup/action.yml` against all ticket 09 invariants.

    Returns:
        List of all validation error messages (empty when valid).
    """
    try:
        parsed = _load_yaml(text)
    except YAMLError as exc:
        return [f"invalid YAML: {exc}"]

    doc = _as_dict(parsed)
    if doc is None:
        return ["setup action root must be a YAML mapping"]

    errors = [
        *_validate_external_action_pins(text, doc),
        *_validate_no_secrets_or_tokens(doc, "setup action"),
    ]

    inputs = _as_dict(doc.get("inputs"))
    for key in ("cache", "initialize"):
        inp = _as_dict(inputs.get(key)) if inputs is not None else None
        if inp is None or inp.get("default") != "true":
            errors.append(f"setup action input {key!r} must default to 'true'")

    runs = _as_dict(doc.get("runs"))
    if runs is None or runs.get("using") != "composite":
        errors.append("setup action must use 'runs: using: composite'")
        return errors

    steps = _as_step_list(runs.get("steps"))
    if steps is None:
        errors.append("setup action must define a steps sequence")
        return errors

    errors.extend(_validate_no_run_expressions(steps, "setup action"))
    errors.extend(_validate_setup_steps_structure(steps))
    return errors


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


def _ci_workflow_mutations(healthy: str) -> tuple[tuple[str, str], ...]:
    """Build negative-control mutations derived from a healthy CI workflow.

    Returns:
        Tuple of `(label, mutated_yaml)` pairs for deliberately broken workflows.
    """
    return (
        (
            "pr-types-filter",
            healthy.replace("  pull_request:\n", "  pull_request:\n    types: [opened]\n"),
        ),
        (
            "pr-paths-filter",
            healthy.replace("  pull_request:\n", "  pull_request:\n    paths: ['src/**']\n"),
        ),
        (
            "pr-branches-filter",
            healthy.replace("  pull_request:\n", "  pull_request:\n    branches: ['release']\n"),
        ),
        (
            "push-paths-filter",
            healthy.replace(
                "    branches: ['main']\n",
                "    branches: ['main']\n    paths: [Justfile]\n",
            ),
        ),
        (
            "push-paths-ignore-filter",
            healthy.replace(
                "    branches: ['main']\n",
                "    branches: ['main']\n    paths-ignore: ['docs/**']\n",
            ),
        ),
        (
            "push-extra-branch",
            healthy.replace("    branches: ['main']\n", "    branches: ['main', 'dev']\n"),
        ),
        ("write-permission", healthy.replace("contents: read", "contents: write")),
        (
            "persist-credentials",
            healthy.replace("persist-credentials: false", "persist-credentials: true", 1),
        ),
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
            "check-step-not-always",
            healthy.replace(
                "      - name: Fail unless every needed job succeeded\n        if: always()\n",
                "      - name: Fail unless every needed job succeeded\n        if: success()\n",
            ),
        ),
        ("check-missing-shell", healthy.replace("        shell: bash\n", "")),
        ("check-shell-sh", healthy.replace("        shell: bash\n", "        shell: sh\n")),
        (
            "check-custom-shell",
            healthy.replace("        shell: bash\n", "        shell: python {0}\n"),
        ),
        ("has-non-success-and", healthy.replace(" || ", " && ")),
        ("drop-cancelled-check", healthy.replace("'cancelled'", "'success'")),
        ("drop-skipped-check", healthy.replace("'skipped'", "'success'")),
        ("drop-failure-check", healthy.replace("'failure'", "'success'")),
        ("drop-arm64-from-needs", healthy.replace("      - linux-aarch64-py315\n", "")),
        (
            "rebind-arm64-runner-to-macos",
            healthy.replace("    runs-on: ubuntu-24.04-arm\n", "    runs-on: macos-latest\n"),
        ),
        (
            "rebind-py314-runner-to-macos",
            healthy.replace("    runs-on: ubuntu-latest\n", "    runs-on: macos-latest\n", 1),
        ),
        (
            "rebind-macos-runner-to-ubuntu",
            healthy.replace("    runs-on: macos-latest\n", "    runs-on: ubuntu-latest\n"),
        ),
        (
            "rebind-py314-to-py315",
            healthy.replace("python-version: '3.14'", "python-version: '3.15'"),
        ),
        (
            "unbound-matrix-runs-on",
            healthy.replace(
                "    runs-on: ubuntu-24.04-arm\n",
                "    runs-on: ${{ matrix.os }}\n",
            ),
        ),
        (
            "step-continue-on-error-true",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        continue-on-error: true\n"
                "        run: just check\n",
                1,
            ),
        ),
        (
            "step-continue-on-error-expr",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        continue-on-error: ${{ true }}\n"
                "        run: just check\n",
                1,
            ),
        ),
        (
            "step-continue-on-error-always-expr",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        continue-on-error: ${{ always() }}\n"
                "        run: just check\n",
                1,
            ),
        ),
        (
            "step-continue-on-error-false",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        continue-on-error: false\n"
                "        run: just check\n",
                1,
            ),
        ),
        (
            "job-continue-on-error-true",
            healthy.replace(
                "  linux-x86_64-py314:\n",
                "  linux-x86_64-py314:\n    continue-on-error: true\n",
            ),
        ),
        (
            "job-continue-on-error-expr",
            healthy.replace(
                "  linux-x86_64-py314:\n",
                "  linux-x86_64-py314:\n"
                "    continue-on-error: ${{ github.event_name == 'pull_request' }}\n",
            ),
        ),
        (
            "check-job-continue-on-error",
            healthy.replace("  check:\n", "  check:\n    continue-on-error: ${{ true }}\n"),
        ),
        (
            "check-step-continue-on-error",
            healthy.replace(
                "      - name: Fail unless every needed job succeeded\n",
                "      - name: Fail unless every needed job succeeded\n"
                "        continue-on-error: ${{ true }}\n",
            ),
        ),
        (
            "explicit-block-indent-second-command",
            healthy.replace(
                "        run: just check\n",
                "        run: |2\n            just check\n          echo injected\n",
                1,
            ),
        ),
        (
            "hex-escaped-continue-on-error-key",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                '      - name: Run full check\n        "continue\\x2don\\x2derror": true\n'
                "        run: just check\n",
                1,
            ),
        ),
        (
            "unicode-escaped-continue-on-error-key",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                '      - name: Run full check\n        "\\u0063ontinue-on-error": true\n'
                "        run: just check\n",
                1,
            ),
        ),
        (
            "hex-escaped-run-scalar",
            healthy.replace(
                "        run: just check\n",
                '        run: "just check\\x0aecho injected"\n',
                1,
            ),
        ),
        (
            "hex-escaped-uses-scalar",
            re.sub(
                r"(?m)^(\s*uses:\s*)actions/checkout@[0-9a-f]{40}\s+#\s*v\d+(?:\.\d+)*\n",
                r'\g<1>"actions/checkout\\x40v7" # v7.0.1\n',
                healthy,
                count=1,
            ),
        ),
        (
            "gate-job-conditional-if",
            healthy.replace(
                "  linux-x86_64-py314:\n",
                "  linux-x86_64-py314:\n    if: github.event_name != 'pull_request'\n",
            ),
        ),
        (
            "gate-step-conditional-if",
            healthy.replace(
                "      - name: Run full check\n",
                "      - name: Run full check\n        if: always()\n",
                1,
            ),
        ),
        ("direct-pytest", healthy.replace("run: just check", "run: uv run --frozen pytest", 1)),
        ("just-subrecipe", healthy.replace("run: just check", "run: just py-test", 1)),
        (
            "edit-python-version-file",
            healthy.replace(
                "run: just check",
                "run: echo 3.14 > .python-version && just check",
                1,
            ),
        ),
        (
            "run-expr-injection-inline",
            healthy.replace(
                "run: just check",
                "run: echo ${{ github.head_ref }} && just check",
                1,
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
                1,
            ),
        ),
        (
            "uses-secrets-dot",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets.NPM_TOKEN }}\n        run: just check",
                1,
            ),
        ),
        (
            "uses-secrets-index",
            healthy.replace(
                "run: just check",
                "env:\n          TOK: ${{ secrets['NPM_TOKEN'] }}\n        run: just check",
                1,
            ),
        ),
        (
            "uses-tojson-secrets",
            healthy.replace(
                "run: just check",
                "env:\n          DUMP: ${{ toJSON(secrets) }}\n        run: just check",
                1,
            ),
        ),
        (
            "uses-github-token",
            healthy.replace(
                "run: just check",
                "env:\n          GITHUB_TOKEN: ${{ github.token }}\n        run: just check",
                1,
            ),
        ),
        (
            "reintroduce-upload-artifact",
            healthy.replace(
                "      - name: Run full check\n        run: just check\n",
                "      - name: Run full check\n        run: just check\n"
                "      - name: Upload signal\n"
                "        uses: actions/upload-artifact@"
                "cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2\n",
                1,
            ),
        ),
        (
            "duplicate-yaml-key",
            healthy.replace(
                "    timeout-minutes: 30\n",
                "    timeout-minutes: 30\n    timeout-minutes: 10\n",
                1,
            ),
        ),
        ("unpin-checkout", _unpin_external_action(healthy, "actions/checkout")),
        ("drop-image-amd64-from-needs", healthy.replace("      - image-linux-amd64\n", "")),
        ("drop-image-arm64-from-needs", healthy.replace("      - image-linux-arm64\n", "")),
        (
            "rebind-image-arm64-runner-to-x86",
            healthy.replace(
                "  image-linux-arm64:\n    name: image (linux/arm64)\n"
                "    runs-on: ubuntu-24.04-arm",
                "  image-linux-arm64:\n    name: image (linux/arm64)\n    runs-on: ubuntu-latest",
            ),
        ),
        (
            "image-job-push-flag",
            healthy.replace(
                "just image --platform linux/amd64",
                "just image --platform linux/amd64 --push",
            ),
        ),
        (
            "image-job-conditional-if",
            healthy.replace(
                "  image-linux-amd64:\n",
                "  image-linux-amd64:\n    if: github.event_name != 'pull_request'\n",
            ),
        ),
        (
            "image-step-missing-shell",
            healthy.replace(
                "      - name: Build and smoke container image\n        shell: bash\n",
                "      - name: Build and smoke container image\n",
                1,
            ),
        ),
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
        ("drop-verify-python-step", _remove_yaml_step(healthy, "Verify Python version")),
        (
            "extra-uv-python-override-step",
            healthy.replace(
                "    - name: Initialize worktree\n",
                "    - name: Override Python\n"
                "      shell: bash\n"
                '      run: echo "UV_PYTHON=3.15" >> "$GITHUB_ENV"\n\n'
                "    - name: Initialize worktree\n",
            ),
        ),
        (
            "init-step-env-uv-python-override",
            healthy.replace(
                "    - name: Initialize worktree\n",
                "    - name: Initialize worktree\n      env:\n        UV_PYTHON: '3.15'\n",
            ),
        ),
        (
            "install-just-extra-uv-python-line",
            healthy.replace(
                '        uv tool dir --bin >> "$GITHUB_PATH"\n',
                '        uv tool dir --bin >> "$GITHUB_PATH"\n'
                '        echo "UV_PYTHON=3.15" >> "$GITHUB_ENV"\n',
            ),
        ),
        (
            "reordered-init-before-restore",
            healthy.replace(
                "    - name: Restore prek cache\n",
                "    - name: Initialize worktree\n",
            ).replace(
                "    - name: Initialize worktree\n      if: inputs.initialize == 'true'\n",
                "    - name: Restore prek cache\n      if: inputs.initialize == 'true'\n",
                1,
            ),
        ),
        (
            "wrong-verify-python-condition",
            healthy.replace(
                "    - name: Verify Python version\n      if: inputs.initialize == 'true'\n",
                "    - name: Verify Python version\n      if: inputs.cache == 'true'\n",
            ),
        ),
        (
            "unexpected-if-on-install-just",
            healthy.replace(
                "    - name: Install just\n",
                "    - name: Install just\n      if: inputs.initialize == 'true'\n",
            ),
        ),
        (
            "verify-python-shell-sh",
            healthy.replace(
                "    - name: Verify Python version\n"
                "      if: inputs.initialize == 'true'\n"
                "      shell: bash\n",
                "    - name: Verify Python version\n"
                "      if: inputs.initialize == 'true'\n"
                "      shell: sh\n",
            ),
        ),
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
            "step-continue-on-error-expr",
            healthy.replace(
                "    - name: Initialize worktree\n",
                "    - name: Initialize worktree\n      continue-on-error: ${{ true }}\n",
            ),
        ),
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
            re.sub(
                r"(?m)^(\s*)(uv tool install rust-just==\d+\.\d+\.\d+\n)",
                r"\g<1># ${{ inputs.python-version }}\n\g<1>\g<2>",
                healthy,
                count=1,
            ),
        ),
    )


def test_ci_workflow_meets_contract() -> None:
    """`.github/workflows/ci.yml` satisfies all ticket 09 security, runner, and check rules."""
    assert CI_WORKFLOW.is_file(), f"missing {CI_WORKFLOW}"
    errors = _validate_ci_workflow_text(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_ci_workflow_validator_catches_regressions() -> None:
    """Negative controls prove CI validation rejects triggers, shell, runner, and YAML tricks."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    for label, mutated in _ci_workflow_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter workflow"
        assert _validate_ci_workflow_text(mutated), f"mutation {label!r} escaped validation"


def test_yaml_loader_handles_block_indentation_escapes_and_duplicate_keys() -> None:
    """YAML 1.2 safe loader decodes explicit indentation/escapes and rejects duplicate keys."""
    indented = _as_dict(_load_yaml("run: |2\n    just check\n  echo injected\n"))
    assert indented == {"run": "  just check\necho injected\n"}

    escaped = _as_dict(
        _load_yaml('"continue\\x2don\\x2derror": true\nrun: "just check\\x0aecho injected"\n'),
    )
    assert escaped == {"continue-on-error": True, "run": "just check\necho injected"}

    with pytest.raises(YAMLError):
        _load_yaml('a: 1\n"\\x61": 2\n')


def test_ci_workflow_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate action SHA/tag bumps still pass while unpinned refs and mutations fail."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    bumped = _bump_external_action_pins(healthy)
    assert bumped != healthy
    assert _validate_ci_workflow_text(bumped) == []

    unpinned = _unpin_external_action(bumped, "actions/checkout")
    assert unpinned != bumped
    assert _validate_ci_workflow_text(unpinned)

    for label, mutated in _ci_workflow_mutations(bumped):
        assert mutated != bumped, f"mutation {label!r} did not alter bumped workflow"
        assert _validate_ci_workflow_text(mutated), (
            f"mutation {label!r} escaped validation after Renovate bump"
        )


def test_ci_workflow_allows_future_jobs_and_enforces_checkout_safety() -> None:
    """Adding a later ticket's job (e.g. ticket 13 image) passes; unsafe checkouts still fail."""
    healthy = CI_WORKFLOW.read_text(encoding="utf-8")
    extra_job = (
        "  image:\n"
        "    name: image\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n"
        "          persist-credentials: false\n"
        "      - name: Build and smoke image\n"
        "        run: just image-smoke\n\n"
    )
    block_needs = healthy.replace("  check:\n", f"{extra_job}  check:\n").replace(
        "      - image-linux-arm64\n",
        "      - image-linux-arm64\n      - image\n",
    )
    assert _validate_ci_workflow_text(block_needs) == []

    flow_needs = block_needs.replace(
        "    needs:\n"
        "      - linux-x86_64-py314\n"
        "      - linux-x86_64-py315\n"
        "      - linux-aarch64-py315\n"
        "      - macos-arm64-py315\n"
        "      - image-linux-amd64\n"
        "      - image-linux-arm64\n"
        "      - image\n",
        "    needs: [linux-x86_64-py314, linux-x86_64-py315, "
        "linux-aarch64-py315, macos-arm64-py315, image-linux-amd64, image-linux-arm64, image]\n",
    )
    assert _validate_ci_workflow_text(flow_needs) == []

    unsafe_checkout = block_needs.replace(
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n"
        "          persist-credentials: false\n",
        "      - name: Check out for container image coverage\n"
        "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n",
    )
    assert _validate_ci_workflow_text(unsafe_checkout)

    future_job_coe = block_needs.replace(
        "  image:\n",
        "  image:\n    continue-on-error: ${{ true }}\n",
    )
    assert _validate_ci_workflow_text(future_job_coe)

    future_step_coe = block_needs.replace(
        "      - name: Build and smoke image\n",
        "      - name: Build and smoke image\n        continue-on-error: ${{ true }}\n",
    )
    assert _validate_ci_workflow_text(future_step_coe)


def test_setup_action_meets_contract_and_matches_repo_pins() -> None:
    """`.github/actions/setup/action.yml` meets contract and matches repo uv/Python pins."""
    assert SETUP_ACTION.is_file(), f"missing {SETUP_ACTION}"
    text = SETUP_ACTION.read_text(encoding="utf-8")
    errors = _validate_setup_action_text(text)
    assert errors == [], "\n".join(errors)

    doc = _as_dict(_load_yaml(text))
    assert doc is not None
    runs = _as_dict(doc.get("runs"))
    assert runs is not None
    steps = _as_step_list(runs.get("steps"))
    assert steps is not None
    uv_step = next(step for step in steps if step.get("name") == "Set up uv")
    uv_with = _as_dict(uv_step.get("with"))
    assert uv_with is not None

    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    required_uv = pyproject["tool"]["uv"]["required-version"]
    assert isinstance(required_uv, str)
    assert required_uv.startswith("==")
    expected_uv = required_uv.removeprefix("==").strip()
    assert uv_with.get("version") == expected_uv

    inputs = _as_dict(doc.get("inputs"))
    assert inputs is not None
    py_input = _as_dict(inputs.get("python-version"))
    assert py_input is not None
    assert py_input.get("default") == PYTHON_VERSION_FILE.read_text(encoding="utf-8").strip()


def test_setup_action_validator_catches_regressions() -> None:
    """Negative controls prove setup validation catches extra steps, reorderings, and lost pins."""
    healthy = SETUP_ACTION.read_text(encoding="utf-8")
    for label, mutated in _setup_action_mutations(healthy):
        assert mutated != healthy, f"mutation {label!r} did not alter setup action"
        assert _validate_setup_action_text(mutated), f"mutation {label!r} escaped validation"


def test_setup_action_allows_simulated_renovate_pin_bump() -> None:
    """Valid Renovate pin bumps in setup/action.yml pass while unpinned refs and mutations fail."""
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

    for label, mutated in _setup_action_mutations(bumped):
        assert mutated != bumped, f"mutation {label!r} did not alter bumped setup action"
        assert _validate_setup_action_text(mutated), (
            f"mutation {label!r} escaped validation after Renovate bump"
        )


def test_justfile_preserves_ci_and_python_override_env_vars() -> None:
    """`Justfile` must preserve `GITHUB_ACTIONS`, `UV_PYTHON`, and `PREK_HOME` for CI."""
    justfile_text = JUSTFILE.read_text(encoding="utf-8")
    for var in ("GITHUB_ACTIONS", "UV_PYTHON", "PREK_HOME"):
        assert not re.search(rf"^\s*unexport\s+{var}\b", justfile_text, re.MULTILINE)
        assert f"-u {var}" not in justfile_text


async def _run_declared_shell_step(
    declared_shell: str,
    script_path: Path,
    script: str,
    *,
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, str, str]:
    """Execute a step script using GitHub Actions' exact invocation for `declared_shell`.

    Returns:
        Tuple of `(returncode, stdout, stderr)`.
    """
    assert declared_shell == "bash", f"unsupported declared shell: {declared_shell!r}"
    shell_bin = shutil.which(declared_shell)
    assert shell_bin is not None, f"{declared_shell} executable not found on PATH"
    await anyio.Path(script_path).write_text(script, encoding="utf-8")
    # Match GitHub Actions' `shell: bash` invocation: `bash --noprofile --norc -eo pipefail {0}`.
    proc = await anyio.run_process(
        [shell_bin, "--noprofile", "--norc", "-eo", "pipefail", str(script_path)],
        cwd=cwd,
        env=env,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


@pytest.mark.anyio
async def test_check_summary_verification_script_enforces_needs_results(tmp_path: Path) -> None:
    """The `check` declared-shell script passes only when every needed result is `success`."""
    doc = _as_dict(_load_yaml(CI_WORKFLOW.read_text(encoding="utf-8")))
    assert doc is not None
    jobs = _as_dict(doc.get("jobs"))
    assert jobs is not None
    check = _as_dict(jobs.get("check"))
    assert check is not None
    steps = _as_step_list(check.get("steps"))
    assert steps is not None
    declared_shell = steps[0].get("shell")
    script = steps[0].get("run")
    assert isinstance(declared_shell, str)
    assert isinstance(script, str)
    script_path = tmp_path / "check_summary.sh"

    ok_rc, _, ok_err = await _run_declared_shell_step(
        declared_shell,
        script_path,
        script,
        cwd=tmp_path,
        env=isolated_git_env(
            {
                "NEEDED_RESULTS": "success success success success success success",
                "HAS_NON_SUCCESS": "false",
            },
        ),
    )
    assert ok_rc == 0, ok_err

    for bad_status in ("failure", "cancelled", "skipped"):
        rc, _, err = await _run_declared_shell_step(
            declared_shell,
            script_path,
            script,
            cwd=tmp_path,
            env=isolated_git_env(
                {
                    "NEEDED_RESULTS": f"success {bad_status} success success success success",
                    "HAS_NON_SUCCESS": "true",
                },
            ),
        )
        assert rc != 0
        assert "required job did not succeed" in err

    empty_rc, _, _ = await _run_declared_shell_step(
        declared_shell,
        script_path,
        script,
        cwd=tmp_path,
        env=isolated_git_env({"NEEDED_RESULTS": "", "HAS_NON_SUCCESS": "false"}),
    )
    assert empty_rc != 0

    unexpected_rc, _, unexpected_err = await _run_declared_shell_step(
        declared_shell,
        script_path,
        script,
        cwd=tmp_path,
        env=isolated_git_env({"NEEDED_RESULTS": "success unknown", "HAS_NON_SUCCESS": "false"}),
    )
    assert unexpected_rc != 0
    assert "unexpected non-success result" in unexpected_err


def _load_setup_step_shell_and_run(step_name: str) -> tuple[str, str]:
    """Return `(shell, run)` for a named step in `.github/actions/setup/action.yml`.

    Returns:
        Tuple of `(declared_shell, run_script)`.
    """
    doc = _as_dict(_load_yaml(SETUP_ACTION.read_text(encoding="utf-8")))
    runs = _as_dict(doc.get("runs")) if doc is not None else None
    steps = _as_step_list(runs.get("steps")) if runs is not None else None
    assert steps is not None
    step = next(item for item in steps if item.get("name") == step_name)
    declared_shell, script = step.get("shell"), step.get("run")
    assert isinstance(declared_shell, str)
    assert isinstance(script, str)
    return declared_shell, script


@pytest.mark.anyio
async def test_setup_verify_python_version_script_enforces_requested_version(
    tmp_path: Path,
) -> None:
    """The setup action's `Verify Python version` step passes on match and fails on mismatch."""
    declared_shell, script = _load_setup_step_shell_and_run("Verify Python version")
    script_path = tmp_path / "verify_python.sh"

    worktree = tmp_path / "worktree"
    await anyio.Path(worktree / ".venv" / "bin").mkdir(parents=True)
    resolved_py = await anyio.Path(sys.executable).resolve()
    await anyio.Path(worktree / ".venv" / "bin" / "python").symlink_to(resolved_py)

    current_major_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    ok_rc, ok_out, ok_err = await _run_declared_shell_step(
        declared_shell,
        script_path,
        script,
        cwd=worktree,
        env=isolated_git_env({"REQUESTED_PYTHON": current_major_minor}),
    )
    assert ok_rc == 0, ok_err
    assert f"Selected Python: {current_major_minor}" in ok_out

    bad_rc, _, bad_err = await _run_declared_shell_step(
        declared_shell,
        script_path,
        script,
        cwd=worktree,
        env=isolated_git_env({"REQUESTED_PYTHON": "3.99"}),
    )
    assert bad_rc != 0
    assert "setup: expected Python 3.99" in bad_err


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
