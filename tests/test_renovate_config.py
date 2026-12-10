# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Contract and negative-control tests for `renovate.json` and update documentation."""

import copy
import json
import re
import tomllib
from pathlib import Path
from typing import cast

REPO_ROOT = Path(__file__).resolve().parent.parent
RENOVATE_CONFIG = REPO_ROOT / "renovate.json"
PYPROJECT = REPO_ROOT / "pyproject.toml"
UV_LOCK = REPO_ROOT / "uv.lock"
PYTHON_VERSION = REPO_ROOT / ".python-version"
SETUP_ACTION = REPO_ROOT / ".github" / "actions" / "setup" / "action.yml"
PRECOMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
PRECOMMIT_FIX = REPO_ROOT / ".pre-commit-fix.yaml"
INSTALL_HOOKS = REPO_ROOT / "scripts" / "install_hooks.py"
CONTRIBUTING = REPO_ROOT / "CONTRIBUTING.md"

EXPECTED_SCHEMA = "https://docs.renovatebot.com/renovate-schema.json"
EARLY_MONDAY_CRON = "* 0-3 * * 1"
MIN_SLASH_REGEX_LEN = 2
RE2_UNSUPPORTED_TOKENS = ("(?=", "(?!", "(?<=", "(?<!", "\\1", "\\2", "\\k<")
THIRD_PARTY_REPO_RE = re.compile(r"^\s*-\s*repo:\s*https://github\.com/([^\s/]+/[^\s/]+)\s*$")
REV_SHA_COMMENT_RE = re.compile(r"^\s*rev:\s*([0-9a-f]{40})\s+#\s*(v[0-9]+(?:\.[0-9]+)+)\s*$")
VALID_MATCH_FIELDS = frozenset(
    {
        "depName",
        "packageName",
        "currentValue",
        "currentDigest",
        "datasource",
        "versioning",
        "extractVersion",
        "registryUrl",
        "depType",
        "indentation",
    },
)
VALID_TEMPLATE_VARS = VALID_MATCH_FIELDS | frozenset(
    {"newValue", "newDigest", "newName", "newMajor", "newMinor"},
)
HANDLEBARS_VAR_RE = re.compile(r"\{\{\{?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}?\}\}")


def _as_dict(value: object) -> dict[str, object] | None:
    """Narrow a parsed JSON object to a string-keyed mapping when possible.

    Returns:
        String-keyed dictionary if `value` is a dict, otherwise `None`.
    """
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return {str(key): item for key, item in value.items()}


def _as_str_list(value: object) -> list[str]:
    """Return string items when `value` is a list of strings, otherwise an empty list.

    Returns:
        List of string items.
    """
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _re2_to_python_regex(pattern: str) -> str:
    """Convert RE2/ECMAScript `(?<name>...)` groups to Python `(?P<name>...)` syntax.

    Returns:
        Equivalent Python regex pattern string.
    """
    return re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", pattern)


def _matches_file_pattern(raw_pattern: str, rel_path: str) -> bool:
    """Evaluate one Renovate `managerFilePatterns` regex string against `rel_path`.

    Returns:
        `True` if `rel_path` matches the `/regex/` pattern.
    """
    if not (
        raw_pattern.startswith("/")
        and raw_pattern.endswith("/")
        and len(raw_pattern) > MIN_SLASH_REGEX_LEN
    ):
        return False
    regex = raw_pattern[1:-1]
    return re.search(_re2_to_python_regex(regex), rel_path) is not None


def _match_manager_against_file(
    manager: dict[str, object],
    rel_path: str,
    content: str,
) -> list[re.Match[str]]:
    """Apply a custom regex manager (`any` or `recursive`) against `content`.

    Returns:
        List of final regex match objects extracted from `content`.
    """
    file_patterns = _as_str_list(manager.get("managerFilePatterns"))
    match_strings = _as_str_list(manager.get("matchStrings"))
    if not file_patterns or not match_strings:
        return []
    if not any(_matches_file_pattern(pattern, rel_path) for pattern in file_patterns):
        return []

    strategy = manager.get("matchStringsStrategy", "any")
    compiled = [re.compile(_re2_to_python_regex(pat)) for pat in match_strings]
    if strategy == "recursive":
        slices = [content]
        final_matches: list[re.Match[str]] = []
        for idx, regex in enumerate(compiled):
            next_slices: list[str] = []
            for text_slice in slices:
                matches = list(regex.finditer(text_slice))
                if idx == len(compiled) - 1:
                    final_matches.extend(matches)
                else:
                    next_slices.extend(match.group(0) for match in matches)
            slices = next_slices
        return final_matches

    found: list[re.Match[str]] = []
    for regex in compiled:
        found.extend(regex.finditer(content))
    return found


def _has_early_monday_schedule(obj: dict[str, object]) -> bool:
    """Check whether `obj` configures Renovate's early-Monday schedule via preset or cron.

    Returns:
        `True` if `schedule:earlyMondays` is extended or `schedule` equals `["* 0-3 * * 1"]`.
    """
    extends = _as_str_list(obj.get("extends"))
    if "schedule:earlyMondays" in extends:
        return True
    schedule = _as_str_list(obj.get("schedule"))
    return schedule == [EARLY_MONDAY_CRON]


def _extract_prek_pins(config_path: Path) -> list[tuple[str, str, str]]:
    """Collect every third-party GitHub hook `(repo, sha, tag)` from a prek config.

    Returns:
        List of `(owner/repo, 40-char sha, vX.Y.Z)` tuples.
    """
    lines = config_path.read_text(encoding="utf-8").splitlines()
    pins: list[tuple[str, str, str]] = []
    for idx, line in enumerate(lines):
        repo_match = THIRD_PARTY_REPO_RE.match(line)
        if repo_match is None:
            continue
        assert idx + 1 < len(lines), f"missing rev line after {line!r} in {config_path.name}"
        rev_match = REV_SHA_COMMENT_RE.match(lines[idx + 1])
        assert rev_match is not None, (
            f"unexpected rev line in {config_path.name}: {lines[idx + 1]!r}"
        )
        pins.append((repo_match.group(1), rev_match.group(1), rev_match.group(2)))
    return pins


def _check_required_managers_enabled(data: dict[str, object]) -> list[str]:
    """Ensure required managers (`pep621`, `github-actions`, `dockerfile`, `custom.regex`) stay on.

    Returns:
        Validation error messages for disabled or omitted required managers.
    """
    required = ("pep621", "github-actions", "dockerfile", "custom.regex")
    errors: list[str] = []
    disabled = _as_str_list(data.get("disabledManagers"))
    errors.extend(
        f"required manager {mgr!r} must not be in disabledManagers"
        for mgr in (*required, "regex")
        if mgr in disabled
    )
    for mgr in (*required, "regex"):
        cfg = _as_dict(data.get(mgr))
        if cfg is not None and cfg.get("enabled") is False:
            errors.append(f"required manager {mgr!r} must stay enabled")

    raw_enabled = data.get("enabledManagers")
    if raw_enabled is not None:
        if not isinstance(raw_enabled, list) or not all(
            isinstance(item, str) for item in raw_enabled
        ):
            errors.append("enabledManagers must be a list of manager names")
        elif raw_enabled:
            enabled_set = set(raw_enabled)
            errors.extend(
                f"non-empty enabledManagers must include required manager {mgr!r}"
                for mgr in required
                if mgr not in enabled_set
            )
    return errors


def _check_subpolicy(
    data: dict[str, object],
    key: str,
    *,
    allow_disabled: bool = False,
) -> list[str]:
    """Validate `lockFileMaintenance` or `vulnerabilityAlerts` approval, schedule, and automerge.

    Returns:
        Validation error messages for missing or weakened sub-policy controls.
    """
    sub = _as_dict(data.get(key))
    if sub is None:
        return [f"{key} must be configured as an object"]
    if allow_disabled and sub.get("enabled") is False:
        return []
    checks = (
        (sub.get("enabled") is True, f"{key}.enabled must be true"),
        (
            sub.get("dependencyDashboardApproval") is True,
            f"{key}.dependencyDashboardApproval must be true",
        ),
        (sub.get("automerge") is False, f"{key}.automerge must be false"),
        (
            _has_early_monday_schedule(sub),
            f"{key} must use early-Monday schedule ({EARLY_MONDAY_CRON!r})",
        ),
    )
    return [msg for ok, msg in checks if not ok]


def _check_top_level_policy(data: dict[str, object]) -> list[str]:
    """Validate schema, presets, approval, schedule, automerge, and disabled built-in managers.

    Returns:
        Validation error messages for top-level Renovate policy regressions.
    """
    extends = _as_str_list(data.get("extends"))
    pyenv_cfg = _as_dict(data.get("pyenv"))
    pre_commit_cfg = _as_dict(data.get("pre-commit"))
    checks = (
        (data.get("$schema") == EXPECTED_SCHEMA, f"$schema must be {EXPECTED_SCHEMA!r}"),
        ("config:recommended" in extends, "extends must include 'config:recommended'"),
        ("docker:pinDigests" in extends, "extends must include 'docker:pinDigests'"),
        (
            "helpers:pinGitHubActionDigests" in extends,
            "extends must include 'helpers:pinGitHubActionDigests'",
        ),
        (
            data.get("dependencyDashboardApproval") is True,
            "dependencyDashboardApproval must be true",
        ),
        (data.get("automerge") is False, "automerge must be false"),
        (data.get("updateNotScheduled") is False, "updateNotScheduled must be false"),
        (_has_early_monday_schedule(data), "top-level config must specify early-Monday schedule"),
        (
            pyenv_cfg is not None and pyenv_cfg.get("enabled") is False,
            "pyenv manager must be explicitly disabled so .python-version is manual",
        ),
        (
            pre_commit_cfg is not None and pre_commit_cfg.get("enabled") is False,
            "pre-commit manager must be disabled so prek-hook customManager preserves # vX.Y.Z",
        ),
    )
    return [
        *(msg for ok, msg in checks if not ok),
        *_check_required_managers_enabled(data),
        *_check_subpolicy(data, "lockFileMaintenance"),
        *_check_subpolicy(data, "vulnerabilityAlerts", allow_disabled=True),
    ]


def _check_prek_versioning_rules(rules: list[dict[str, object]]) -> list[str]:
    """Verify `prek-hook` defaults to semver + strict `vX.Y.Z` tags, with scoped overrides.

    Returns:
        Validation error messages for missing or misordered `prek-hook` packageRules.
    """
    errors: list[str] = []
    default_idx: int | None = None
    shellcheck_idx: int | None = None
    lychee_idx: int | None = None

    for idx, rule in enumerate(rules):
        if _as_str_list(rule.get("matchManagers")) != ["custom.regex"] or _as_str_list(
            rule.get("matchDepTypes")
        ) != ["prek-hook"]:
            continue
        pkgs = _as_str_list(rule.get("matchPackageNames"))
        if (
            not pkgs
            and rule.get("versioning") == "semver"
            and isinstance(
                rule.get("extractVersion"),
                str,
            )
        ):
            default_idx = idx
            pat = re.compile(_re2_to_python_regex(str(rule["extractVersion"])))
            for accepted in ("v8.30.1", "v0.11.0.1"):
                matched = pat.search(accepted)
                if matched is None or matched.group("version") != accepted:
                    errors.append(f"prek-hook default extractVersion must accept {accepted!r}")
            errors.extend(
                f"prek-hook default extractVersion must reject {rejected!r}"
                for rejected in ("v1.8.0-rc.1", "v0.11.0.1-1", "1.54.0", "20260101")
                if pat.search(rejected) is not None
            )
        elif pkgs == ["shellcheck-py/shellcheck-py"] and rule.get("versioning") == "loose":
            shellcheck_idx = idx
        elif pkgs == ["lycheeverse/lychee"] and isinstance(rule.get("extractVersion"), str):
            lychee_idx = idx
            pat = re.compile(_re2_to_python_regex(str(rule["extractVersion"])))
            matched = pat.search("lychee-v0.24.2")
            if matched is None or matched.group("version") != "v0.24.2":
                errors.append("lychee extractVersion must map 'lychee-v0.24.2' to 'v0.24.2'")
            errors.extend(
                f"lychee extractVersion must ignore tag {rejected!r}"
                for rejected in ("lychee-lib-v0.24.2", "lychee-v0.25.0-rc.1", "nightly", "v0.15.1")
                if pat.search(rejected) is not None
            )

    order_checks = (
        (
            default_idx is not None,
            "packageRules must set default semver + strict extractVersion for prek-hook",
        ),
        (
            shellcheck_idx is not None,
            "packageRules must scope loose versioning to shellcheck-py/shellcheck-py",
        ),
        (
            lychee_idx is not None,
            "packageRules must strip 'lychee-' prefix on lycheeverse/lychee prek-hook tags",
        ),
        (
            default_idx is None or shellcheck_idx is None or default_idx < shellcheck_idx,
            "shellcheck-py loose override must appear after default prek-hook rule",
        ),
        (
            default_idx is None or lychee_idx is None or default_idx < lychee_idx,
            "lychee extractVersion override must appear after default prek-hook rule",
        ),
    )
    errors.extend(msg for ok, msg in order_checks if not ok)
    return errors


def _check_package_rules(data: dict[str, object]) -> list[str]:
    """Validate `packageRules` for manual pins, prek-hook tag rules, and grouping.

    Returns:
        Validation error messages for missing or unsafe `packageRules`.
    """
    raw_rules = data.get("packageRules")
    if not isinstance(raw_rules, list):
        return ["packageRules must be a list"]

    rules = [rule for item in raw_rules if (rule := _as_dict(item)) is not None]
    disabled_dep_types = {
        dep_type
        for rule in rules
        if rule.get("enabled") is False
        for dep_type in _as_str_list(rule.get("matchDepTypes"))
    }
    github_runner_disabled = any(
        rule.get("enabled") is False
        and _as_str_list(rule.get("matchManagers")) == ["github-actions"]
        and "github-runner" in _as_str_list(rule.get("matchDepTypes"))
        for rule in rules
    )

    dockerfile_pin_digests = any(
        rule.get("pinDigests") is True and "dockerfile" in _as_str_list(rule.get("matchManagers"))
        for rule in rules
    )

    checks = (
        (
            "requires-python" in disabled_dep_types,
            "packageRules must disable 'requires-python' so Python floor is manual",
        ),
        (
            github_runner_disabled,
            "packageRules must disable 'github-runner' so CI runner OS labels stay manual",
        ),
        (
            dockerfile_pin_digests,
            "packageRules must set pinDigests: true for dockerfile base image updates",
        ),
        (
            not any(rule.get("automerge") is True for rule in rules),
            "packageRules must never enable automerge",
        ),
        (
            not any(rule.get("dependencyDashboardApproval") is False for rule in rules),
            "packageRules must never bypass dependencyDashboardApproval",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]
    errors.extend(
        f"packageRules must not disable {kept_type!r}"
        for kept_type in ("project.dependencies", "dependency-groups", "build-system.requires")
        if kept_type in disabled_dep_types
    )
    required_groups = (
        ("astral-sh/uv", "uv"),
        ("ghcr.io/astral-sh/uv", "uv"),
        ("lycheeverse/lychee", "lychee"),
        ("DavidAnson/markdownlint-cli2", "markdownlint-cli2"),
    )
    errors.extend(
        f"packageRules must group {pkg_name!r} under groupName {group_name!r}"
        for pkg_name, group_name in required_groups
        if not any(
            pkg_name in _as_str_list(rule.get("matchPackageNames"))
            and rule.get("groupName") == group_name
            for rule in rules
        )
    )
    errors.extend(_check_prek_versioning_rules(rules))
    return errors


def _validate_custom_manager_shape(manager: dict[str, object]) -> list[str]:
    """Validate RE2 compatibility, root anchoring, capture fields, and template vars.

    Returns:
        Validation error messages for malformed or non-RE2 regex managers.
    """
    if manager.get("customType") != "regex":
        return [f"unsupported customType: {manager.get('customType')!r}"]

    file_patterns = _as_str_list(manager.get("managerFilePatterns"))
    match_strings = _as_str_list(manager.get("matchStrings"))
    strategy = manager.get("matchStringsStrategy", "any")
    checks = (
        (bool(file_patterns), "customManager must declare non-empty managerFilePatterns"),
        (
            all(pat.startswith("/^") and pat.endswith("$/") for pat in file_patterns),
            f"managerFilePatterns must anchor at repo root (/^...$/): {file_patterns!r}",
        ),
        (bool(match_strings), "customManager must declare non-empty matchStrings"),
        (
            strategy in {"any", "combination", "recursive"},
            f"unsupported matchStringsStrategy: {strategy!r}",
        ),
    )
    errors = [msg for ok, msg in checks if not ok]

    for raw_pat in match_strings:
        errors.extend(
            f"matchStrings uses non-RE2 construct {token!r}"
            for token in RE2_UNSUPPORTED_TOKENS
            if token in raw_pat
        )
        try:
            compiled = re.compile(_re2_to_python_regex(raw_pat))
        except re.error as exc:
            errors.append(f"invalid matchStrings regex {raw_pat!r}: {exc}")
            continue
        unknown_groups = sorted(set(compiled.groupindex) - VALID_MATCH_FIELDS)
        if unknown_groups:
            errors.append(
                f"matchStrings uses capture group(s) outside Renovate validMatchFields: "
                f"{unknown_groups!r}",
            )

    auto_replace = manager.get("autoReplaceStringTemplate")
    if isinstance(auto_replace, str):
        unknown_vars = sorted(
            {
                match.group(1)
                for match in HANDLEBARS_VAR_RE.finditer(auto_replace)
                if match.group(1) not in VALID_TEMPLATE_VARS
            },
        )
        if unknown_vars:
            errors.append(
                f"autoReplaceStringTemplate references unsupported variable(s): {unknown_vars!r}",
            )
    return errors


def _check_uv_required_version_manager(
    managers: list[dict[str, object]],
    repo_root: Path,
) -> list[str]:
    """Verify `[tool.uv] required-version` tracking in `pyproject.toml` ignores decoy lines.

    Returns:
        Validation error messages if `[tool.uv] required-version` is missed or scoped too broadly.
    """
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    uv_mgrs = [mgr for mgr in managers if mgr.get("depTypeTemplate") == "uv-required-version"]
    if len(uv_mgrs) != 1:
        return [f"expected exactly 1 uv-required-version customManager, found {len(uv_mgrs)}"]

    mgr = uv_mgrs[0]
    errors: list[str] = []
    if mgr.get("depNameTemplate") != "astral-sh/uv":
        errors.append("uv-required-version depNameTemplate must be 'astral-sh/uv'")
    if mgr.get("datasourceTemplate") != "github-releases":
        errors.append("uv-required-version datasourceTemplate must be 'github-releases'")

    matches = _match_manager_against_file(mgr, "pyproject.toml", pyproject_text)
    expected_uv = (
        tomllib.loads(pyproject_text)["tool"]["uv"]["required-version"].removeprefix("==").strip()
    )
    if len(matches) != 1 or matches[0].groupdict().get("currentValue") != expected_uv:
        errors.append(
            f"uv-required-version did not match exact pin {expected_uv!r} in pyproject.toml",
        )

    decoy = (
        '[tool.other]\nrequired-version = "==9.9.9"\n\n'
        "[tool.uv]\n"
        '# required-version = "==1.2.3"\n'
        'default-groups = ["dev"]\n'
        f'required-version = "=={expected_uv}"\n'
    )
    decoy_matches = _match_manager_against_file(mgr, "pyproject.toml", decoy)
    if len(decoy_matches) != 1 or decoy_matches[0].groupdict().get("currentValue") != expected_uv:
        errors.append("uv-required-version manager matched decoy table or commented line")
    return errors


def _check_prek_managers(managers: list[dict[str, object]], repo_root: Path) -> list[str]:
    """Verify `prek-hook` customManager covers every third-party hook in both prek configs.

    Returns:
        Validation error messages for missing hook coverage or broken templates.
    """
    prek_mgrs = [mgr for mgr in managers if mgr.get("depTypeTemplate") == "prek-hook"]
    if len(prek_mgrs) != 1:
        return [f"expected exactly 1 prek-hook customManager, found {len(prek_mgrs)}"]

    mgr = prek_mgrs[0]
    errors: list[str] = []
    if "versioningTemplate" in mgr or "extractVersionTemplate" in mgr:
        errors.append(
            "prek-hook customManager must leave versioning/extractVersion to packageRules "
            "so per-package overrides apply cleanly",
        )
    template = mgr.get("autoReplaceStringTemplate")
    if not isinstance(template, str) or "{{{newDigest}}} # {{{newValue}}}" not in template:
        errors.append(
            "prek-hook autoReplaceStringTemplate must write '{{{newDigest}}} # {{{newValue}}}'",
        )

    for rel in (".pre-commit-config.yaml", ".pre-commit-fix.yaml"):
        path = repo_root / rel
        expected = _extract_prek_pins(path)
        matches = _match_manager_against_file(mgr, rel, path.read_text(encoding="utf-8"))
        actual = [
            (
                match.groupdict().get("depName", ""),
                match.groupdict().get("currentDigest", ""),
                match.groupdict().get("currentValue", ""),
            )
            for match in matches
        ]
        if actual != expected:
            errors.append(f"prek-hook mismatch in {rel}: expected {expected!r}, got {actual!r}")

    commented = (
        "repos:\n"
        "  # - repo: https://github.com/example/commented\n"
        "  #   rev: 0000000000000000000000000000000000000000 # v1.0.0\n"
    )
    if _match_manager_against_file(mgr, ".pre-commit-config.yaml", commented):
        errors.append("prek-hook customManager must not match commented-out repos")
    return errors


def _check_lychee_version_manager(managers: list[dict[str, object]], repo_root: Path) -> list[str]:
    """Verify the `lychee-version` customManager extracts `LYCHEE_VERSION` cleanly.

    Returns:
        Validation error messages if `LYCHEE_VERSION` tracking is missing or misconfigured.
    """
    precommit_text = (repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    lychee_mgrs = [mgr for mgr in managers if mgr.get("depTypeTemplate") == "lychee-version"]
    if len(lychee_mgrs) != 1:
        return [f"expected exactly 1 lychee-version customManager, found {len(lychee_mgrs)}"]

    mgr = lychee_mgrs[0]
    errors: list[str] = []
    if mgr.get("depNameTemplate") != "lycheeverse/lychee":
        errors.append("lychee-version depNameTemplate must be 'lycheeverse/lychee'")
    if mgr.get("datasourceTemplate") != "github-tags":
        errors.append("lychee-version datasourceTemplate must match prek-hook ('github-tags')")

    extract_raw = mgr.get("extractVersionTemplate")
    if not isinstance(extract_raw, str):
        errors.append("lychee-version must set extractVersionTemplate")
    else:
        extract_pat = re.compile(_re2_to_python_regex(extract_raw))
        ok = extract_pat.search("lychee-v0.24.2")
        if ok is None or ok.group("version") != "0.24.2":
            errors.append(
                "lychee-version extractVersionTemplate must map 'lychee-v0.24.2' to '0.24.2'",
            )
        errors.extend(
            f"lychee-version extractVersionTemplate must ignore {rejected!r}"
            for rejected in ("lychee-lib-v0.24.2", "nightly", "v0.15.1")
            if extract_pat.search(rejected) is not None
        )

    matches = _match_manager_against_file(mgr, ".pre-commit-config.yaml", precommit_text)
    if len(matches) != 1:
        errors.append(f"expected 1 LYCHEE_VERSION match, found {len(matches)}")
    commented = "        # - LYCHEE_VERSION=9.9.9\n"
    if _match_manager_against_file(mgr, ".pre-commit-config.yaml", commented):
        errors.append("lychee-version customManager must not match commented lines")
    return errors


def _check_taplo_version_manager(managers: list[dict[str, object]], repo_root: Path) -> list[str]:
    """Verify `taplo-version` customManager tracks `TAPLO_VERSION` in `scripts/install_hooks.py`.

    Returns:
        Validation error messages if `TAPLO_VERSION` tracking is missing or misconfigured.
    """
    hooks_text = (repo_root / "scripts" / "install_hooks.py").read_text(encoding="utf-8")
    taplo_mgrs = [mgr for mgr in managers if mgr.get("depTypeTemplate") == "taplo-version"]
    if len(taplo_mgrs) != 1:
        return [f"expected exactly 1 taplo-version customManager, found {len(taplo_mgrs)}"]

    mgr = taplo_mgrs[0]
    errors: list[str] = []
    if mgr.get("depNameTemplate") != "tamasfe/taplo":
        errors.append("taplo-version depNameTemplate must be 'tamasfe/taplo'")
    if mgr.get("datasourceTemplate") != "github-releases":
        errors.append("taplo-version datasourceTemplate must be 'github-releases'")

    extract_raw = mgr.get("extractVersionTemplate")
    if not isinstance(extract_raw, str):
        errors.append("taplo-version must set extractVersionTemplate")
    else:
        extract_pat = re.compile(_re2_to_python_regex(extract_raw))
        ok = extract_pat.search("0.10.0")
        if ok is None or ok.group("version") != "0.10.0":
            errors.append("taplo-version extractVersionTemplate must map '0.10.0' to '0.10.0'")
        rejected_tags = (
            "release-vscode-0.9.4",
            "release-taplo__core-0.2.0",
            "release-taplo-cli-0.9.0",
        )
        errors.extend(
            f"taplo-version extractVersionTemplate must ignore {rejected!r}"
            for rejected in rejected_tags
            if extract_pat.search(rejected) is not None
        )

    matches = _match_manager_against_file(mgr, "scripts/install_hooks.py", hooks_text)
    if len(matches) != 1:
        errors.append(f"expected 1 TAPLO_VERSION match, found {len(matches)}")
    if _match_manager_against_file(mgr, "scripts/install_hooks.py", '# TAPLO_VERSION = "9.9.9"\n'):
        errors.append("taplo-version customManager must not match commented lines")
    return errors


def _check_rust_just_manager(managers: list[dict[str, object]], repo_root: Path) -> list[str]:
    """Verify the `rust-just` customManager tracks the pinned version in `setup/action.yml`.

    Returns:
        Validation error messages if `rust-just` tracking is missing or misconfigured.
    """
    setup_text = (repo_root / ".github" / "actions" / "setup" / "action.yml").read_text(
        encoding="utf-8",
    )
    just_mgrs = [mgr for mgr in managers if mgr.get("depNameTemplate") == "rust-just"]
    if len(just_mgrs) != 1:
        return [f"expected exactly 1 rust-just customManager, found {len(just_mgrs)}"]

    mgr = just_mgrs[0]
    errors: list[str] = []
    if mgr.get("datasourceTemplate") != "pypi":
        errors.append("rust-just datasourceTemplate must be 'pypi'")
    if mgr.get("versioningTemplate") != "pep440":
        errors.append("rust-just versioningTemplate must be 'pep440'")

    matches = _match_manager_against_file(mgr, ".github/actions/setup/action.yml", setup_text)
    if len(matches) != 1:
        errors.append(f"expected 1 rust-just match in action.yml, found {len(matches)}")
    if _match_manager_against_file(
        mgr,
        ".github/actions/setup/action.yml",
        "        # uv tool install rust-just==9.9.9\n",
    ):
        errors.append("rust-just customManager must not match commented lines")
    return errors


def _check_dockerfile_tag_comment_manager(
    managers: list[dict[str, object]],
    repo_root: Path,
) -> list[str]:
    """Verify `dockerfile-tag-comment` tracks `Dockerfile`'s `# ghcr.io/astral-sh/uv tag:` line.

    Returns:
        Validation error messages if `dockerfile-tag-comment` tracking is missing or misconfigured.
    """
    dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    expected_uv = (
        tomllib.loads(pyproject_text)["tool"]["uv"]["required-version"].removeprefix("==").strip()
    )
    tag_mgrs = [mgr for mgr in managers if mgr.get("depTypeTemplate") == "dockerfile-tag-comment"]
    if len(tag_mgrs) != 1:
        return [f"expected exactly 1 dockerfile-tag-comment customManager, found {len(tag_mgrs)}"]

    mgr = tag_mgrs[0]
    errors: list[str] = []
    if mgr.get("depNameTemplate") != "ghcr.io/astral-sh/uv":
        errors.append("dockerfile-tag-comment depNameTemplate must be 'ghcr.io/astral-sh/uv'")
    if mgr.get("datasourceTemplate") != "docker":
        errors.append("dockerfile-tag-comment datasourceTemplate must be 'docker'")
    if mgr.get("versioningTemplate") != "semver":
        errors.append("dockerfile-tag-comment versioningTemplate must be 'semver'")

    extract_raw = mgr.get("extractVersionTemplate")
    if not isinstance(extract_raw, str):
        errors.append("dockerfile-tag-comment must set extractVersionTemplate")
    else:
        extract_pat = re.compile(_re2_to_python_regex(extract_raw))
        ok = extract_pat.search(expected_uv)
        if ok is None or ok.group("version") != expected_uv:
            errors.append(
                f"dockerfile-tag-comment extractVersionTemplate must accept {expected_uv!r}",
            )
        errors.extend(
            f"dockerfile-tag-comment extractVersionTemplate must ignore {rejected!r}"
            for rejected in (f"{expected_uv}-alpine", f"{expected_uv}-debian-slim", "latest")
            if extract_pat.search(rejected) is not None
        )

    matches = _match_manager_against_file(mgr, "Dockerfile", dockerfile_text)
    if len(matches) != 1 or matches[0].groupdict().get("currentValue") != expected_uv:
        errors.append(
            f"dockerfile-tag-comment did not match exact uv tag {expected_uv!r} in Dockerfile",
        )
    decoy = "# cgr.dev/chainguard/wolfi-base tag: latest\n"
    if _match_manager_against_file(mgr, "Dockerfile", decoy):
        errors.append("dockerfile-tag-comment must not match non-uv tag comments")
    return errors


def _check_custom_managers(data: dict[str, object], repo_root: Path) -> list[str]:
    """Verify all custom regex managers for tool pins, prek hooks, and Dockerfile comments.

    Returns:
        Validation error messages across all custom regex managers.
    """
    raw_managers = data.get("customManagers")
    if not isinstance(raw_managers, list):
        return ["customManagers must be a list"]

    managers = [mgr for item in raw_managers if (mgr := _as_dict(item)) is not None]
    errors: list[str] = []
    for mgr in managers:
        errors.extend(_validate_custom_manager_shape(mgr))
    errors.extend(_check_uv_required_version_manager(managers, repo_root))
    errors.extend(_check_prek_managers(managers, repo_root))
    errors.extend(_check_lychee_version_manager(managers, repo_root))
    errors.extend(_check_taplo_version_manager(managers, repo_root))
    errors.extend(_check_rust_just_manager(managers, repo_root))
    errors.extend(_check_dockerfile_tag_comment_manager(managers, repo_root))
    return errors


def _validate_renovate_config_data(data: object, repo_root: Path = REPO_ROOT) -> list[str]:
    """Validate all ticket 11 invariants against parsed `renovate.json` data.

    Returns:
        List of validation error messages (empty when valid).
    """
    doc = _as_dict(data)
    if doc is None:
        return ["renovate.json root must be a JSON object"]
    return [
        *_check_top_level_policy(doc),
        *_check_package_rules(doc),
        *_check_custom_managers(doc, repo_root),
    ]


def _render_auto_replace(mgr: dict[str, object], match: re.Match[str]) -> str:
    """Render a customManager's `autoReplaceStringTemplate` with current match groups.

    Returns:
        Rendered replacement string for round-trip verification.
    """
    template = str(mgr["autoReplaceStringTemplate"])
    groups = match.groupdict()
    dep_name = groups.get("depName", str(mgr.get("depNameTemplate", "")))
    return (
        template.replace("{{{indentation}}}", groups.get("indentation", ""))
        .replace("{{{depName}}}", dep_name)
        .replace("{{{newDigest}}}", groups.get("currentDigest", ""))
        .replace("{{{newValue}}}", groups.get("currentValue", ""))
    )


def _policy_mutations(healthy: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    """Build top-level, sub-policy, and packageRule negative-control mutations.

    Returns:
        List of `(label, mutated_config)` pairs.
    """

    def with_top(key: str, *, value: object) -> dict[str, object]:
        cloned = copy.deepcopy(healthy)
        cloned[key] = value
        return cloned

    def without_top(key: str) -> dict[str, object]:
        cloned = copy.deepcopy(healthy)
        cloned.pop(key)
        return cloned

    def with_nested(section: str, key: str, *, value: object) -> dict[str, object]:
        cloned = copy.deepcopy(healthy)
        cast("dict[str, object]", cloned[section])[key] = value
        return cloned

    drop_req_py = copy.deepcopy(healthy)
    cast("list[object]", drop_req_py["packageRules"]).pop(0)

    drop_runner = copy.deepcopy(healthy)
    drop_runner["packageRules"] = [
        rule
        for rule in cast("list[dict[str, object]]", drop_runner["packageRules"])
        if "github-runner" not in _as_str_list(rule.get("matchDepTypes"))
    ]

    drop_lychee_deptype = copy.deepcopy(healthy)
    for rule in cast("list[dict[str, object]]", drop_lychee_deptype["packageRules"]):
        if "lycheeverse/lychee" in _as_str_list(rule.get("matchPackageNames")) and isinstance(
            rule.get("extractVersion"),
            str,
        ):
            rule.pop("matchDepTypes", None)

    rule_automerge = copy.deepcopy(healthy)
    cast("list[object]", rule_automerge["packageRules"]).append(
        {"matchPackageNames": ["ruff"], "automerge": True},
    )

    return [
        ("dashboard-approval-false", with_top("dependencyDashboardApproval", value=False)),
        ("automerge-true", with_top("automerge", value=True)),
        ("update-not-scheduled-true", with_top("updateNotScheduled", value=True)),
        ("update-not-scheduled-missing", without_top("updateNotScheduled")),
        ("vuln-alerts-missing", without_top("vulnerabilityAlerts")),
        (
            "vuln-approval-false",
            with_nested("vulnerabilityAlerts", "dependencyDashboardApproval", value=False),
        ),
        ("vuln-automerge-true", with_nested("vulnerabilityAlerts", "automerge", value=True)),
        (
            "vuln-schedule-anytime",
            with_nested("vulnerabilityAlerts", "schedule", value=["* * * * *"]),
        ),
        ("extends-missing-pin-and-schedule", with_top("extends", value=["config:recommended"])),
        ("pyenv-enabled", with_top("pyenv", value={"enabled": True})),
        ("pre-commit-enabled", with_top("pre-commit", value={"enabled": True})),
        (
            "lockfile-maintenance-disabled",
            with_nested("lockFileMaintenance", "enabled", value=False),
        ),
        (
            "lockfile-approval-false",
            with_nested("lockFileMaintenance", "dependencyDashboardApproval", value=False),
        ),
        ("lockfile-automerge-true", with_nested("lockFileMaintenance", "automerge", value=True)),
        (
            "lockfile-schedule-anytime",
            with_nested("lockFileMaintenance", "schedule", value=["* * * * *"]),
        ),
        ("disable-pep621", with_top("disabledManagers", value=["pep621"])),
        ("disable-github-actions", with_top("disabledManagers", value=["github-actions"])),
        ("disable-dockerfile", with_top("disabledManagers", value=["dockerfile"])),
        ("disable-custom-regex", with_top("disabledManagers", value=["custom.regex"])),
        ("enabled-managers-regex-only", with_top("enabledManagers", value=["custom.regex"])),
        (
            "enabled-managers-missing-dockerfile",
            with_top("enabledManagers", value=["pep621", "github-actions", "custom.regex"]),
        ),
        (
            "enabled-managers-missing-regex",
            with_top("enabledManagers", value=["pep621", "github-actions", "dockerfile"]),
        ),
        ("enabled-managers-non-list", with_top("enabledManagers", value="pep621")),
        ("drop-requires-python-disable", drop_req_py),
        ("drop-github-runner-disable", drop_runner),
        ("drop-lychee-match-deptypes", drop_lychee_deptype),
        ("rule-enables-automerge", rule_automerge),
    ]


def _custom_manager_mutations(healthy: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    """Build customManager negative-control mutations.

    Returns:
        List of `(label, mutated_config)` pairs.
    """
    mutations: list[tuple[str, dict[str, object]]] = []
    for drop_dep_type in (
        "uv-required-version",
        "prek-hook",
        "lychee-version",
        "taplo-version",
        "dockerfile-tag-comment",
    ):
        cloned = copy.deepcopy(healthy)
        cloned["customManagers"] = [
            mgr
            for mgr in cast("list[dict[str, object]]", cloned["customManagers"])
            if mgr.get("depTypeTemplate") != drop_dep_type
        ]
        mutations.append((f"drop-{drop_dep_type}", cloned))

    drop_just = copy.deepcopy(healthy)
    drop_just["customManagers"] = [
        mgr
        for mgr in cast("list[dict[str, object]]", drop_just["customManagers"])
        if mgr.get("depNameTemplate") != "rust-just"
    ]
    mutations.append(("drop-rust-just", drop_just))

    prek_loose = copy.deepcopy(healthy)
    for mgr in cast("list[dict[str, object]]", prek_loose["customManagers"]):
        if mgr.get("depTypeTemplate") == "prek-hook":
            mgr["versioningTemplate"] = "loose"
    mutations.append(("prek-manager-hardcoded-loose", prek_loose))

    unanchored = copy.deepcopy(healthy)
    cast("list[dict[str, object]]", unanchored["customManagers"])[0]["managerFilePatterns"] = [
        "/(^|/)pyproject\\.toml$/",
    ]
    mutations.append(("unanchored-file-pattern", unanchored))

    bad_template = copy.deepcopy(healthy)
    cast("list[dict[str, object]]", bad_template["customManagers"])[0][
        "autoReplaceStringTemplate"
    ] = "{{{unsupportedVar}}}{{{newValue}}}"
    mutations.append(("unsupported-template-var", bad_template))
    return mutations


def test_renovate_config_exists_is_strict_json_and_meets_invariants() -> None:
    """`renovate.json` is valid strict JSON and satisfies every ticket 11 requirement."""
    assert RENOVATE_CONFIG.is_file(), f"missing {RENOVATE_CONFIG}"
    raw = RENOVATE_CONFIG.read_text(encoding="utf-8")
    assert "\r" not in raw
    assert raw.endswith("\n")

    data: object = json.loads(raw)
    errors = _validate_renovate_config_data(data)
    assert errors == [], "\n".join(errors)

    assert UV_LOCK.is_file()
    assert PYTHON_VERSION.is_file()
    assert "astral-sh/setup-uv@" in SETUP_ACTION.read_text(encoding="utf-8")
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert pyproject["build-system"]["requires"]
    assert pyproject["dependency-groups"]["dev"]
    assert pyproject["project"]["requires-python"]
    assert pyproject["tool"]["uv"]["required-version"]


def test_custom_manager_auto_replace_templates_round_trip() -> None:
    """Every customManager `autoReplaceStringTemplate` round-trips matched text byte-for-byte."""
    data = cast("dict[str, object]", json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8")))
    managers = [
        mgr
        for item in cast("list[object]", data["customManagers"])
        if (mgr := _as_dict(item)) is not None
    ]

    targets: tuple[tuple[str, str, str], ...] = (
        ("depTypeTemplate", "uv-required-version", "pyproject.toml"),
        ("depTypeTemplate", "prek-hook", ".pre-commit-config.yaml"),
        ("depTypeTemplate", "prek-hook", ".pre-commit-fix.yaml"),
        ("depTypeTemplate", "lychee-version", ".pre-commit-config.yaml"),
        ("depTypeTemplate", "taplo-version", "scripts/install_hooks.py"),
        ("depNameTemplate", "rust-just", ".github/actions/setup/action.yml"),
        ("depTypeTemplate", "dockerfile-tag-comment", "Dockerfile"),
    )
    for key, selector, rel in targets:
        mgr = next(m for m in managers if m.get(key) == selector)
        matches = _match_manager_against_file(mgr, rel, (REPO_ROOT / rel).read_text("utf-8"))
        assert matches, f"no matches for {selector} in {rel}"
        for match in matches:
            rendered = _render_auto_replace(mgr, match)
            assert rendered == match.group(0)
            if selector == "prek-hook":
                assert REV_SHA_COMMENT_RE.match(rendered.splitlines()[1])


def test_renovate_config_validator_catches_regressions() -> None:
    """Negative controls prove Renovate contract checks catch policy or coverage regressions."""
    healthy = cast("dict[str, object]", json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8")))
    assert _validate_renovate_config_data(healthy) == []

    explicit_all = copy.deepcopy(healthy)
    explicit_all["enabledManagers"] = ["pep621", "github-actions", "dockerfile", "custom.regex"]
    assert _validate_renovate_config_data(explicit_all) == []

    empty_enabled = copy.deepcopy(healthy)
    empty_enabled["enabledManagers"] = []
    assert _validate_renovate_config_data(empty_enabled) == []

    mutations = [*_policy_mutations(healthy), *_custom_manager_mutations(healthy)]
    for label, mutated in mutations:
        assert mutated != healthy, f"mutation {label!r} did not alter config"
        assert _validate_renovate_config_data(mutated), f"mutation {label!r} escaped validation"


def test_contributing_documents_dependency_updates_and_audits() -> None:
    """`CONTRIBUTING.md` documents Renovate updates, manual Python pins, and `just audit`."""
    text = CONTRIBUTING.read_text(encoding="utf-8")
    assert "renovate.json" in text
    assert "Dependency Dashboard" in text
    assert "Monday" in text
    assert "requires-python" in text
    assert ".python-version" in text
    assert "just audit" in text
    assert "uv audit --locked" in text
    assert ".github/workflows/audit.yml" in text
