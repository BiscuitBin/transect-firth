# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Shared pytest configuration and suite-level structured-concurrency enforcement."""

import functools
import gc
import inspect
import sys
import warnings
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import anyio.lowlevel
import pytest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence

EXPECTED_BACKENDS: frozenset[str] = frozenset({"asyncio", "trio"})
PROTECTED_FIXTURE_NAMES: frozenset[str] = frozenset(
    {"anyio_backend", "anyio_backend_name", "anyio_backend_options"}
)
ANYIO_PLUGIN_MODULE = "anyio.pytest_plugin"
_BACKEND_CLASS_NAMES: dict[str, str] = {
    "AsyncIOBackend": "asyncio",
    "TrioBackend": "trio",
}

LogicalTestKey = tuple[str, str, str, tuple[tuple[str, str, str, int], ...]]
_FORBIDDEN_FILTERWARNING_CATEGORIES: frozenset[str] = frozenset({"", "runtimewarning", "warning"})


def _shared_anyio_backend(request: pytest.FixtureRequest) -> str:
    """Parametrise async tests across both the asyncio and trio backends.

    Returns:
        Active anyio backend name (`"asyncio"` or `"trio"`).
    """
    return str(request.param)


anyio_backend = pytest.fixture(
    scope="module",
    params=("asyncio", "trio"),
    name="anyio_backend",
)(_shared_anyio_backend)


@dataclass
class _BackendAuditState:
    """Per-session record of expected async tests, ran backends, and policy violations."""

    expected: dict[LogicalTestKey, str] = field(default_factory=dict)
    executed: dict[LogicalTestKey, set[str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


_AUDIT_KEY: pytest.StashKey[_BackendAuditState] = pytest.StashKey()
_ACTUAL_BACKEND_KEY: pytest.StashKey[str] = pytest.StashKey()


def _state(session: pytest.Session) -> _BackendAuditState:
    if _AUDIT_KEY not in session.config.stash:
        session.config.stash[_AUDIT_KEY] = _BackendAuditState()
    return session.config.stash[_AUDIT_KEY]


def _running_anyio_backend() -> str:
    backend_cls = anyio.lowlevel.current_token().backend_class
    return _BACKEND_CLASS_NAMES.get(backend_cls.__name__, backend_cls.__name__)


def _parse_argnames(raw_argnames: object) -> list[str]:
    if isinstance(raw_argnames, str):
        return [part.strip() for part in raw_argnames.split(",") if part.strip()]
    if isinstance(raw_argnames, Iterable):
        return [str(part).strip() for part in raw_argnames]
    return []


def _is_async_test_item(item: pytest.Item) -> bool:
    if not isinstance(item, pytest.Function):
        return False
    target = inspect.unwrap(item.obj)
    return inspect.iscoroutinefunction(target)


def _strip_backend_from_callspec_id(callspec_id: str, backend: object) -> str:
    if not isinstance(backend, str) or not backend:
        return callspec_id
    if callspec_id == backend:
        return ""
    prefix = f"{backend}-"
    if callspec_id.startswith(prefix):
        return callspec_id.removeprefix(prefix)
    suffix = f"-{backend}"
    if callspec_id.endswith(suffix):
        return callspec_id.removesuffix(suffix)
    return callspec_id


def _logical_key(item: pytest.Function) -> LogicalTestKey | None:
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return None
    backend = callspec.params.get("anyio_backend")
    stripped_id = _strip_backend_from_callspec_id(str(callspec.id), backend)
    non_backend_params = tuple(
        sorted(
            (name, type(val).__qualname__, repr(val), id(val))
            for name, val in callspec.params.items()
            if name not in PROTECTED_FIXTURE_NAMES
        )
    )
    parent_id = item.parent.nodeid if item.parent is not None else ""
    return (parent_id, item.originalname, stripped_id, non_backend_params)


def _check_namespace_for_overrides(obj: object, label: str, errors: list[str]) -> None:
    module_name = getattr(obj, "__name__", None)
    if isinstance(module_name, str) and (
        module_name in {ANYIO_PLUGIN_MODULE, "pytest", "pluggy"}
        or module_name.startswith(("_pytest.", "pytest.", "pluggy."))
    ):
        return
    try:
        namespace = vars(obj)
    except TypeError:
        return
    for attr_name, attr_val in namespace.items():
        if attr_val is anyio_backend:
            continue
        if attr_name in PROTECTED_FIXTURE_NAMES:
            errors.append(f"anyio_backend override detected on {label}: {attr_name}")
            continue
        if type(attr_val).__name__ == "FixtureFunctionDefinition":
            fixture_name = getattr(attr_val, "name", None)
            if isinstance(fixture_name, str) and fixture_name in PROTECTED_FIXTURE_NAMES:
                errors.append(
                    f"anyio_backend override detected on {label}: "
                    f"fixture {attr_name} registered as {fixture_name}"
                )


def _silences_unawaited_coroutine_warning(spec: str) -> bool:
    parts = [part.strip() for part in spec.split(":")]
    action = parts[0].lower() if parts else ""
    if action not in {"ignore", "default", "once", "module", "always"}:
        return False
    category = parts[2].lower() if len(parts) > 2 else ""  # ruff: ignore[magic-value-comparison]  warnings filter field index 2 is category
    category_short = category.rsplit(".", 1)[-1]
    return category_short in _FORBIDDEN_FILTERWARNING_CATEGORIES


def _inspect_item(
    item: pytest.Item,
    state: _BackendAuditState,
    *,
    record_expected: bool,
) -> None:
    for marker in item.iter_markers(name="parametrize"):
        raw = marker.args[0] if marker.args else marker.kwargs.get("argnames")
        bad = [name for name in _parse_argnames(raw) if name in PROTECTED_FIXTURE_NAMES]
        if bad:
            state.errors.append(
                f"{item.nodeid}: local parametrize of {', '.join(bad)} is forbidden"
            )

    for marker in item.iter_markers(name="filterwarnings"):
        for raw_spec in marker.args:
            if isinstance(raw_spec, str) and _silences_unawaited_coroutine_warning(raw_spec):
                state.errors.append(
                    f"{item.nodeid}: filterwarnings({raw_spec!r}) may hide un-awaited coroutines"
                )

    if not record_expected or not _is_async_test_item(item):
        return

    assert isinstance(item, pytest.Function)
    key = _logical_key(item)
    callspec = getattr(item, "callspec", None)
    backend = callspec.params.get("anyio_backend") if callspec is not None else None
    if key is None or not isinstance(backend, str) or backend not in EXPECTED_BACKENDS:
        state.errors.append(
            f"{item.nodeid}: async test did not bind shared anyio_backend ({backend!r})"
        )
        return
    label = f"{key[0]}::{key[1]}[{key[2]}]" if key[2] else f"{key[0]}::{key[1]}"
    state.expected.setdefault(key, label)


def _collect_leaked_coroutines(errors: list[str]) -> None:
    """Detect un-awaited coroutines still alive or finalized at session end."""
    for obj in gc.get_objects():
        if inspect.iscoroutine(obj) and inspect.getcoroutinestate(obj) == inspect.CORO_CREATED:
            qualname = getattr(obj, "__qualname__", repr(obj))
            code = obj.cr_code
            errors.append(
                f"un-awaited coroutine {qualname!r} retained until session finish "
                f"({code.co_filename}:{code.co_firstlineno})"
            )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        gc.collect()
    for warning in caught:
        text = str(warning.message)
        if "was never awaited" in text:
            errors.append(f"un-awaited coroutine finalized at session finish: {text}")


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Check collected items and loaded plugins for backend overrides or local parametrization."""
    state = _state(session)
    seen_ids: set[int] = set()
    for plugin in session.config.pluginmanager.get_plugins():
        if id(plugin) not in seen_ids:
            seen_ids.add(id(plugin))
            _check_namespace_for_overrides(plugin, f"plugin {plugin!r}", state.errors)

    for item in session.items:
        for attr in ("module", "cls"):
            owner = getattr(item, attr, None)
            if owner is not None and id(owner) not in seen_ids:
                seen_ids.add(id(owner))
                _check_namespace_for_overrides(owner, str(owner), state.errors)
        _inspect_item(item, state, record_expected=True)


def pytest_deselected(items: Sequence[pytest.Item]) -> None:
    """Inspect deselected items for forbidden backend overrides or local parametrization."""
    if not items:
        return
    state = _state(items[0].session)
    seen_ids: set[int] = set()
    for item in items:
        for attr in ("module", "cls"):
            owner = getattr(item, attr, None)
            if owner is not None and id(owner) not in seen_ids:
                seen_ids.add(id(owner))
                _check_namespace_for_overrides(owner, str(owner), state.errors)
        _inspect_item(item, state, record_expected=False)


def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object],
    request: pytest.FixtureRequest,
) -> None:
    """Ensure `anyio_backend` comes from root `tests/conftest.py` and companions from anyio."""
    if fixturedef.argname not in PROTECTED_FIXTURE_NAMES:
        return
    if fixturedef.argname == "anyio_backend":
        if fixturedef.func is not _shared_anyio_backend:
            state = _state(request.session)
            state.errors.append(
                f"{request.node.nodeid}: fixture anyio_backend was overridden or locally "
                f"parametrized ({fixturedef.func.__module__}.{fixturedef.func.__qualname__})"
            )
        return
    if fixturedef.func.__module__ != ANYIO_PLUGIN_MODULE:
        state = _state(request.session)
        state.errors.append(
            f"{request.node.nodeid}: fixture {fixturedef.argname} was overridden by "
            f"{fixturedef.func.__module__}"
        )


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    """Record the actual anyio backend inside the running coroutine before delegating.

    Returns:
        Result yielded by pytest's downstream `pytest_pyfunc_call` hooks.
    """
    if not _is_async_test_item(pyfuncitem):
        return (yield)

    orig_obj = cast("Callable[..., Awaitable[object]]", pyfuncitem.obj)

    @functools.wraps(orig_obj)
    async def _audited_coro(*args: object, **kwargs: object) -> object:
        actual_backend = _running_anyio_backend()
        pyfuncitem.stash[_ACTUAL_BACKEND_KEY] = actual_backend
        callspec = getattr(pyfuncitem, "callspec", None)
        expected_label = callspec.params.get("anyio_backend") if callspec is not None else None
        if isinstance(expected_label, str) and actual_backend != expected_label:
            _state(pyfuncitem.session).errors.append(
                f"{pyfuncitem.nodeid}: pytest labelled backend {expected_label!r} "
                f"but coroutine ran on {actual_backend!r}"
            )
        return await orig_obj(*args, **kwargs)

    pyfuncitem.obj = _audited_coro
    try:
        return (yield)
    finally:
        pyfuncitem.obj = orig_obj


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
    call: pytest.CallInfo[None],
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Record the executed backend for every executed (non-skipped or xfailed) async test call.

    Returns:
        The `pytest.TestReport` produced for the test phase.
    """
    report = yield
    executed_call = not report.skipped or hasattr(report, "wasxfail")
    if call.when == "call" and _is_async_test_item(item) and executed_call:
        assert isinstance(item, pytest.Function)
        key = _logical_key(item)
        actual_backend = item.stash.get(_ACTUAL_BACKEND_KEY, None)
        if key is not None and actual_backend is not None:
            _state(item.session).executed.setdefault(key, set()).add(actual_backend)
    return report


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the session on overrides, missed backends, or retained un-awaited coroutines."""
    del exitstatus
    state = _state(session)
    errors = list(dict.fromkeys(state.errors))

    if not session.shouldstop and not session.config.option.collectonly:
        for key, label in state.expected.items():
            ran = state.executed.get(key, set())
            missing = sorted(EXPECTED_BACKENDS - ran)
            if missing:
                errors.append(
                    f"async test {label} did not execute on all backends "
                    f"(ran={sorted(ran)}, missing={missing})"
                )
        _collect_leaked_coroutines(errors)

    if errors:
        sys.stderr.write("\nStructured concurrency check failed:\n")
        for line in dict.fromkeys(errors):
            sys.stderr.write(f"  - {line}\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
