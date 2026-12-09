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
from yaml_parser import YamlParseError, YamlValue, parse_yaml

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


def _as_dict(value: YamlValue) -> dict[str, YamlValue] | None:
    """Narrow a YAML value to a mapping when possible.

    Returns:
        The dict if `value` is a dict, otherwise `None`.
    """
    return value if isinstance(value, dict) else None


def _as_step_list(value: YamlValue) -> list[dict[str, YamlValue]] | None:
    """Narrow a YAML `steps` value to a list of step mappings.

    Returns:
        List of step dicts if valid, otherwise `None`.
    """
    if not isinstance(value, list):
        return None
    steps: list[dict[str, YamlValue]] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        steps.append(item)
    return steps


def _walk_yaml_strings(value: YamlValue) -> list[str]:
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
            found.append(key)
            found.extend(_walk_yaml_strings(item))
    return found


def _validate_external_action_pins(text: str, parsed: dict[str, YamlValue]) -> list[str]:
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


def _collect_parsed_uses(value: YamlValue) -> list[str]:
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


def _validate_no_secrets_or_tokens(parsed: dict[str, YamlValue], label: str) -> list[str]:
    """Ensure no parsed YAML string references repository secrets or explicit GitHub tokens.

    Returns:
        Validation error messages for any forbidden secret or token reference.
    """
    strings = _walk_yaml_strings(parsed)
    errors: list[str] = []
    for text in strings:
        errors.extend(
            f"{label} must not reference secrets or tokens ({pattern.pattern})"
            for pattern in FORBIDDEN_SECRET_PATTERNS
            if pattern.search(text)
        )
    return errors


def _validate_no_run_expressions(steps: list[dict[str, YamlValue]], owner: str) -> list[str]:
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


def _validate_ci_triggers(doc: dict[str, YamlValue]) -> list[str]:
    """Verify workflow triggers (`pull_request`, `push` to `main`, no `workflow_call`).

    Returns:
        Validation error messages for invalid trigger configuration.
    """
    triggers = _as_dict(doc.get("on"))
    if triggers is None:
        return ["workflow must define an 'on' trigger mapping"]
    errors: list[str] = []
    if "pull_request" not in triggers:
        errors.append("workflow must trigger on pull_request")
    push = _as_dict(triggers.get("push"))
    branches = push.get("branches") if push is not None else None
    if not isinstance(branches, list) or "main" not in branches:
        errors.append("workflow must trigger on push to branches: ['main']")
    if "workflow_call" in triggers:
        errors.append("workflow must not expose unused workflow_call trigger")
    return errors


def _validate_ci_security_and_concurrency(
    doc: dict[str, YamlValue],
    jobs: dict[str, YamlValue],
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


def _validate_job_checkouts_and_artifacts(
    job_id: str,
    steps: list[dict[str, YamlValue]],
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


def _validate_gate_run_command(job_id: str, run_cmd: YamlValue) -> list[str]:
    """Verify a gate job's `run` step executes only `just check` without direct tools.

    Returns:
        Validation error messages for disallowed commands.
    """
    if not isinstance(run_cmd, str) or run_cmd.strip() != "just check":
        return [f"job {job_id!r} check step must run 'just check', got {run_cmd!r}"]
    return []


def _validate_gate_all_runs(job_id: str, steps: list[dict[str, YamlValue]]) -> list[str]:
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
    steps: list[dict[str, YamlValue]],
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
    errors.extend(_validate_gate_run_command(job_id, check_step.get("run")))
    return errors


def _validate_required_gate_job(
    job_id: str,
    raw_job: YamlValue,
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


def _normalize_needs(raw_needs: YamlValue) -> list[str]:
    """Normalize a job's `needs` value (string or list of strings) to a list of job IDs.

    Returns:
        List of needed job names, or empty list if invalid/absent.
    """
    if isinstance(raw_needs, str):
        return [raw_needs]
    if isinstance(raw_needs, list) and all(isinstance(item, str) for item in raw_needs):
        return [str(item) for item in raw_needs]
    return []


def _validate_check_step(step: dict[str, YamlValue]) -> list[str]:
    """Validate the single verification step inside the `check` summary job.

    Returns:
        Validation error messages for any violated `check` step invariant.
    """
    env = _as_dict(step.get("env"))
    run_cmd = step.get("run")
    checks = (
        ("continue-on-error" not in step, "check step must not declare 'continue-on-error'"),
        (step.get("if") == "always()", "check verification step must set 'if: always()'"),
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


def _validate_ci_check_job(raw_check: YamlValue) -> list[str]:
    """Validate the single required `check` summary job derives its verdict from `needs.*.result`.

    Returns:
        Validation error messages for any violated `check` job invariant.
    """
    check = _as_dict(raw_check)
    if check is None:
        return ["workflow must define summary job 'check'"]

    needs = _normalize_needs(check.get("needs"))
    missing_needs = sorted(set(REQUIRED_GATE_JOBS) - set(needs))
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
    """Parse and validate a CI workflow YAML document against all ticket 09 invariants.

    Returns:
        List of all validation error messages (empty when valid).
    """
    try:
        parsed = parse_yaml(text)
    except YamlParseError as exc:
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


def _validate_setup_uv_and_just(steps_by_name: dict[str, dict[str, YamlValue]]) -> list[str]:
    """Validate `Set up uv`, `Set PREK_HOME`, and `Install just` steps in the setup action.

    Returns:
        Validation error messages for uv, PREK_HOME, or rust-just step regressions.
    """
    errors: list[str] = []
    uv_step = steps_by_name.get("Set up uv")
    uv_with = _as_dict(uv_step.get("with")) if uv_step is not None else None
    uv_uses = uv_step.get("uses") if uv_step is not None else None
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

    prek_home = steps_by_name.get("Set PREK_HOME")
    if (
        prek_home is None
        or prek_home.get("if") != "inputs.initialize == 'true'"
        or prek_home.get("run") != 'echo "PREK_HOME=$HOME/.cache/prek" >> "$GITHUB_ENV"'
    ):
        errors.append("setup action must export PREK_HOME=$HOME/.cache/prek outside worktree")

    just_step = steps_by_name.get("Install just")
    just_run = just_step.get("run") if just_step is not None else None
    if (
        not isinstance(just_run, str)
        or not re.search(r"\buv tool install rust-just==\d+\.\d+\.\d+\b", just_run)
        or 'uv tool dir --bin >> "$GITHUB_PATH"' not in just_run
    ):
        errors.append("setup action must install exact-pinned rust-just and update GITHUB_PATH")
    return errors


def _validate_setup_prek_and_init(steps_by_name: dict[str, dict[str, YamlValue]]) -> list[str]:
    """Validate `Restore prek cache`, `Initialize worktree`, and `Save prek cache` steps.

    Returns:
        Validation error messages for prek cache or `just initialize` regressions.
    """
    errors: list[str] = []
    restore = steps_by_name.get("Restore prek cache")
    restore_with = _as_dict(restore.get("with")) if restore is not None else None
    restore_uses = restore.get("uses") if restore is not None else None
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
            restore is not None,
            restore is not None and restore.get("id") == "prek-cache",
            restore is not None
            and restore.get("if") == "inputs.cache == 'true' && inputs.initialize == 'true'",
            isinstance(restore_uses, str) and restore_uses.startswith("actions/cache/restore@"),
            restore_with is not None and restore_with.get("path") == "~/.cache/prek",
            isinstance(restore_key, str)
            and all(token in restore_key for token in required_key_tokens),
        ),
    )
    if not restore_ok:
        errors.append("setup action must restore ~/.cache/prek keyed on runner, python, and pins")

    init_step = steps_by_name.get("Initialize worktree")
    if (
        init_step is None
        or init_step.get("if") != "inputs.initialize == 'true'"
        or init_step.get("run") != "just initialize"
    ):
        errors.append("setup action must run 'just initialize'")

    state_step = steps_by_name.get("Check whether prek cache was populated")
    state_run = state_step.get("run") if state_step is not None else None
    if (
        state_step is None
        or state_step.get("id") != "prek-cache-state"
        or state_step.get("if") != "inputs.cache == 'true' && inputs.initialize == 'true'"
        or not isinstance(state_run, str)
        or 'if [ -d "$HOME/.cache/prek" ] && [ -n "$(ls -A "$HOME/.cache/prek")" ]; then'
        not in state_run
    ):
        errors.append("setup action must inspect $HOME/.cache/prek before saving cache")

    save = steps_by_name.get("Save prek cache")
    save_with = _as_dict(save.get("with")) if save is not None else None
    save_uses = save.get("uses") if save is not None else None
    expected_save_if = (
        "inputs.cache == 'true' && inputs.initialize == 'true' "
        "&& steps.prek-cache.outputs.cache-hit != 'true' "
        "&& steps.prek-cache-state.outputs.populated == 'true'"
    )
    save_ok = all(
        (
            save is not None and save.get("if") == expected_save_if,
            isinstance(save_uses, str) and save_uses.startswith("actions/cache/save@"),
            save_with is not None and save_with.get("path") == "~/.cache/prek",
            save_with is not None
            and save_with.get("key") == "${{ steps.prek-cache.outputs.cache-primary-key }}",
        ),
    )
    if not save_ok:
        errors.append("setup action must save ~/.cache/prek under restore step's primary key")
    return errors


def _validate_setup_action_text(text: str) -> list[str]:
    """Parse and validate `.github/actions/setup/action.yml` against all ticket 09 invariants.

    Returns:
        List of all validation error messages (empty when valid).
    """
    try:
        parsed = parse_yaml(text)
    except YamlParseError as exc:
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
    for idx, step in enumerate(steps, start=1):
        if "continue-on-error" in step:
            errors.append(f"setup action step {idx} must not declare 'continue-on-error'")

    steps_by_name = {
        str(step["name"]): step for step in steps if isinstance(step.get("name"), str)
    }
    errors.extend(_validate_setup_uv_and_just(steps_by_name))
    errors.extend(_validate_setup_prek_and_init(steps_by_name))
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
            healthy.replace(
                "        uv tool install rust-just==1.59.0\n",
                "        # ${{ inputs.python-version }}\n"
                "        uv tool install rust-just==1.59.0\n",
            ),
        ),
    )


def test_ci_workflow_meets_contract() -> None:
    """`.github/workflows/ci.yml` satisfies all ticket 09 security, runner, and check rules."""
    assert CI_WORKFLOW.is_file(), f"missing {CI_WORKFLOW}"
    errors = _validate_ci_workflow_text(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert errors == [], "\n".join(errors)


def test_ci_workflow_validator_catches_regressions() -> None:
    """Negative controls prove CI validation rejects runner drift, continue-on-error, and leaks."""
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

    unpinned = _unpin_external_action(bumped, "actions/checkout")
    assert unpinned != bumped
    assert _validate_ci_workflow_text(unpinned)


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
        "      - macos-arm64-py315\n",
        "      - macos-arm64-py315\n      - image\n",
    )
    assert _validate_ci_workflow_text(block_needs) == []

    flow_needs = block_needs.replace(
        "    needs:\n"
        "      - linux-x86_64-py314\n"
        "      - linux-x86_64-py315\n"
        "      - linux-aarch64-py315\n"
        "      - macos-arm64-py315\n"
        "      - image\n",
        "    needs: [linux-x86_64-py314, linux-x86_64-py315, "
        "linux-aarch64-py315, macos-arm64-py315, image]\n",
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

    doc = _as_dict(parse_yaml(text))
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
async def test_check_summary_verification_script_enforces_needs_results() -> None:
    """The `check` job's bash script passes only when every needed job result is `success`."""
    doc = _as_dict(parse_yaml(CI_WORKFLOW.read_text(encoding="utf-8")))
    assert doc is not None
    jobs = _as_dict(doc.get("jobs"))
    assert jobs is not None
    check = _as_dict(jobs.get("check"))
    assert check is not None
    steps = _as_step_list(check.get("steps"))
    assert steps is not None
    script = steps[0].get("run")
    assert isinstance(script, str)

    ok_rc, ok_err = await _run_verify_script(
        script,
        isolated_git_env(
            {"NEEDED_RESULTS": "success success success success", "HAS_NON_SUCCESS": "false"},
        ),
    )
    assert ok_rc == 0, ok_err

    for bad_status in ("failure", "cancelled", "skipped"):
        rc, err = await _run_verify_script(
            script,
            isolated_git_env(
                {
                    "NEEDED_RESULTS": f"success {bad_status} success success",
                    "HAS_NON_SUCCESS": "true",
                },
            ),
        )
        assert rc != 0
        assert "required job did not succeed" in err

    empty_rc, _ = await _run_verify_script(
        script,
        isolated_git_env({"NEEDED_RESULTS": "", "HAS_NON_SUCCESS": "false"}),
    )
    assert empty_rc != 0

    unexpected_rc, unexpected_err = await _run_verify_script(
        script,
        isolated_git_env({"NEEDED_RESULTS": "success unknown", "HAS_NON_SUCCESS": "false"}),
    )
    assert unexpected_rc != 0
    assert "unexpected non-success result" in unexpected_err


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
