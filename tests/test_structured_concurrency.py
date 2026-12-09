# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Structured concurrency enforcement tests (AST anyio.run, backends, warnings)."""

import ast
import sys
from pathlib import Path

import anyio
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
PYTEST_INI = REPO_ROOT / "pytest.ini"
CLI_MODULE = (REPO_ROOT / "src" / "transect_firth" / "cli.py").resolve()


def _dotted_name(node: ast.expr) -> tuple[str, ...] | None:
    """Resolve a chain of Name/Attribute nodes into a tuple of identifiers.

    Returns:
        Tuple of dotted attribute segments, or `None` for non-attribute expressions.
    """
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    parts.reverse()
    return tuple(parts)


def _is_disallowed_anyio_module(module: str) -> bool:
    """Return whether importing `run` from `module` reaches `anyio.run`.

    `anyio.from_thread.run` runs a coroutine from a worker thread on an existing
    event loop and is explicitly permitted.

    Returns:
        `True` if `module` is `anyio` or a submodule other than `anyio.from_thread`.
    """
    if module == "anyio":
        return True
    if not module.startswith("anyio."):
        return False
    return module != "anyio.from_thread" and not module.startswith("anyio.from_thread.")


_PAIR_LEN = 2


class _AnyioBindings:
    """Tracked import and variable aliases for `anyio` and `anyio.run`."""

    def __init__(self) -> None:
        self.root_aliases: set[str] = set()
        self.loop_module_aliases: set[str] = set()
        self.run_aliases: set[str] = set()
        self.builtins_aliases: set[str] = set()
        self.star_import_lines: list[int] = []


def _record_import(node: ast.Import, bindings: _AnyioBindings) -> None:
    for alias in node.names:
        if alias.name == "anyio":
            bindings.root_aliases.add(alias.asname or "anyio")
        elif alias.name.startswith("anyio."):
            if alias.asname is None:
                bindings.root_aliases.add("anyio")
            elif _is_disallowed_anyio_module(alias.name):
                bindings.loop_module_aliases.add(alias.asname)
        elif alias.name == "builtins":
            bindings.builtins_aliases.add(alias.asname or "builtins")


def _record_import_from(node: ast.ImportFrom, bindings: _AnyioBindings) -> None:
    if node.module is None or not _is_disallowed_anyio_module(node.module):
        return
    for alias in node.names:
        if alias.name == "*":
            bindings.star_import_lines.append(node.lineno)
        elif alias.name == "run":
            bindings.run_aliases.add(alias.asname or "run")
        elif node.module == "anyio" and alias.name == "_core":
            bindings.loop_module_aliases.add(alias.asname or "_core")
        elif node.module == "anyio._core" and alias.name == "_eventloop":
            bindings.loop_module_aliases.add(alias.asname or "_eventloop")


def _collect_anyio_bindings(tree: ast.AST) -> _AnyioBindings:
    """Collect aliases referencing `anyio`, `anyio.*` loop modules, `anyio.run`, and star imports.

    Returns:
        Populated `_AnyioBindings` for `tree`.
    """
    bindings = _AnyioBindings()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            _record_import(node, bindings)
        elif isinstance(node, ast.ImportFrom):
            _record_import_from(node, bindings)
    return bindings


def _is_anyio_run_target(
    target_dotted: tuple[str, ...],
    bindings: _AnyioBindings,
) -> bool:
    head, *rest = target_dotted
    if head in bindings.root_aliases:
        return not rest or rest[0] != "from_thread"
    return head in bindings.loop_module_aliases


def _is_anyio_run_expr(expr: ast.expr, bindings: _AnyioBindings) -> bool:
    """Return whether `expr` evaluates to `anyio.run`.

    Returns:
        `True` if `expr` references `anyio.run` directly, via submodule, or via `getattr`.
    """
    if isinstance(expr, ast.Name) and expr.id in bindings.run_aliases:
        return True

    dotted = _dotted_name(expr)
    if dotted is not None and len(dotted) >= _PAIR_LEN and dotted[-1] == "run":
        head, *middle, _tail = dotted
        if head in bindings.root_aliases and (not middle or middle[0] != "from_thread"):
            return True
        if head in bindings.loop_module_aliases:
            return True

    if isinstance(expr, ast.Call):
        func_dotted = _dotted_name(expr.func)
        is_getattr = func_dotted == ("getattr",) or (
            func_dotted is not None
            and len(func_dotted) == _PAIR_LEN
            and func_dotted[0] in bindings.builtins_aliases
            and func_dotted[1] == "getattr"
        )
        if is_getattr and len(expr.args) >= _PAIR_LEN:
            target_dotted = _dotted_name(expr.args[0])
            attr_arg = expr.args[1]
            if (
                isinstance(attr_arg, ast.Constant)
                and attr_arg.value == "run"
                and target_dotted is not None
                and _is_anyio_run_target(target_dotted, bindings)
            ):
                return True

    return False


def _assignment_pairs(tree: ast.AST) -> list[tuple[ast.Name, ast.expr]]:
    pairs: list[tuple[ast.Name, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            pairs.extend(
                (target, node.value) for target in node.targets if isinstance(target, ast.Name)
            )
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
        ):
            pairs.append((node.target, node.value))
    return pairs


def _propagate_run_aliases(tree: ast.AST, bindings: _AnyioBindings) -> None:
    """Track simple local variable rebindings of `anyio.run` to a fixed point."""
    pairs = _assignment_pairs(tree)
    changed = True
    while changed:
        changed = False
        for target, value in pairs:
            if target.id not in bindings.run_aliases and _is_anyio_run_expr(value, bindings):
                bindings.run_aliases.add(target.id)
                changed = True


def _scan_file_for_anyio_run(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bindings = _collect_anyio_bindings(tree)
    _propagate_run_aliases(tree, bindings)

    violations = [
        f"{path}:{lineno}: disallowed wildcard import from anyio"
        for lineno in bindings.star_import_lines
    ]
    violations.extend(
        f"{path}:{node.lineno}: disallowed anyio.run call"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_anyio_run_expr(node.func, bindings)
    )
    return violations


def find_disallowed_anyio_run_calls(
    paths: list[Path],
    *,
    allowed_paths: frozenset[Path] = frozenset({CLI_MODULE}),
) -> list[str]:
    """Scan Python ASTs for `anyio.run` calls outside `allowed_paths`.

    Returns:
        List of violation messages; empty when all scanned files comply.
    """
    violations: list[str] = []
    for path in sorted(paths):
        if path.resolve() not in allowed_paths:
            violations.extend(_scan_file_for_anyio_run(path))
    return violations


def _repo_python_files(repo_root: Path = REPO_ROOT) -> list[Path]:
    """Return every Python file in src, tests, and scripts (excluding lint-control fixtures).

    Returns:
        Sorted list of `.py` files across `src/`, `tests/`, and `scripts/`.
    """
    roots = (repo_root / "src", repo_root / "tests", repo_root / "scripts")
    lint_fixtures_root = (repo_root / "tests" / "fixtures" / "py-lint-violation").resolve()
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        files.extend(
            path
            for path in sorted(root.rglob("*.py"))
            if lint_fixtures_root not in path.resolve().parents
        )
    return files


def _write_proxy_conftest(directory: Path) -> None:
    """Create a conftest.py delegating to the repository's real `tests/conftest.py`."""
    tests_dir = repr(str(TESTS_DIR))
    conftest_path = repr(str(TESTS_DIR / "conftest.py"))
    (directory / "conftest.py").write_text(
        "import importlib.util\n"
        "import sys\n"
        f"sys.path.insert(0, {tests_dir})\n"
        f"spec = importlib.util.spec_from_file_location('repo_conftest', {conftest_path})\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "anyio_backend = mod.anyio_backend\n"
        "pytest_collection_finish = mod.pytest_collection_finish\n"
        "pytest_deselected = mod.pytest_deselected\n"
        "pytest_fixture_setup = mod.pytest_fixture_setup\n"
        "pytest_pyfunc_call = mod.pytest_pyfunc_call\n"
        "pytest_runtest_makereport = mod.pytest_runtest_makereport\n"
        "pytest_sessionfinish = mod.pytest_sessionfinish\n",
        encoding="utf-8",
    )


async def _run_pytest_on(target: Path, *extra_args: str) -> tuple[int, str, str]:
    """Run pytest in an isolated process through anyio using the repo's `pytest.ini`.

    Returns:
        Tuple of `(returncode, stdout, stderr)`.
    """
    proc = await anyio.run_process(
        [sys.executable, "-m", "pytest", "-c", str(PYTEST_INI), *extra_args, str(target)],
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


# --------------------------------------------------------------- anyio.run ---


def test_no_anyio_run_outside_cli_module() -> None:
    """AST scan ensures `anyio.run` is never called outside `src/transect_firth/cli.py`."""
    violations = find_disallowed_anyio_run_calls(_repo_python_files())
    assert violations == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import anyio\nanyio.run(main)\n",
        "import anyio as aio\naio.run(main)\n",
        "import anyio.lowlevel\nanyio.run(main)\n",
        "import anyio.from_thread\nanyio.run(main)\n",
        "import anyio.abc\nanyio.run(main)\n",
        "from anyio import run\nrun(main)\n",
        "from anyio import run as run_loop\nrun_loop(main)\n",
        "from anyio._core._eventloop import run\nrun(main)\n",
        "import anyio._core._eventloop as ev\nev.run(main)\n",
        "from anyio._core import _eventloop\n_eventloop.run(main)\n",
        "import anyio._core._eventloop\nanyio._core._eventloop.run(main)\n",
        "import anyio\nrunner = anyio.run\nrunner(main)\n",
        'import anyio\ngetattr(anyio, "run")(main)\n',
        "from anyio import *\n",
    ],
)
def test_anyio_run_ast_scan_catches_direct_and_aliased_calls(
    tmp_path: Path,
    snippet: str,
) -> None:
    """Positive control: AST scan catches direct, dotted, aliased, and getattr `anyio.run`."""
    offending = tmp_path / "test_bad.py"
    offending.write_text(snippet, encoding="utf-8")
    violations = find_disallowed_anyio_run_calls([offending], allowed_paths=frozenset())
    assert len(violations) == 1
    assert "disallowed" in violations[0]


def test_anyio_run_ast_scan_allows_cli_and_from_thread_and_submodules(tmp_path: Path) -> None:
    """Entry module `cli.py`, `anyio.from_thread.run`, and other anyio helpers are allowed."""
    cli = tmp_path / "cli.py"
    cli.write_text("import anyio\nanyio.run(main)\n", encoding="utf-8")
    assert find_disallowed_anyio_run_calls([cli], allowed_paths=frozenset({cli.resolve()})) == []

    allowed_helper = tmp_path / "helper.py"
    allowed_helper.write_text(
        "import anyio\n"
        "import anyio.from_thread\n"
        "import anyio.lowlevel as al\n"
        "from anyio.from_thread import run\n"
        "al.checkpoint()\n"
        "anyio.from_thread.run(coro)\n"
        "run(coro)\n"
        "anyio.run_process(['echo'])\n",
        encoding="utf-8",
    )
    assert find_disallowed_anyio_run_calls([allowed_helper], allowed_paths=frozenset()) == []


def test_ast_scan_covers_non_lint_fixtures_while_skipping_lint_controls(tmp_path: Path) -> None:
    """Only `tests/fixtures/py-lint-violation` is skipped; other fixture dirs are scanned."""
    lint_dir = tmp_path / "tests" / "fixtures" / "py-lint-violation"
    other_dir = tmp_path / "tests" / "fixtures" / "other"
    lint_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    (lint_dir / "ruff.py").write_text("import anyio\nanyio.run(main)\n", encoding="utf-8")
    other_fixture = other_dir / "bad_fixture.py"
    other_fixture.write_text("import anyio.lowlevel\nanyio.run(main)\n", encoding="utf-8")

    files = _repo_python_files(tmp_path)
    assert other_fixture in files
    assert (lint_dir / "ruff.py") not in files

    violations = find_disallowed_anyio_run_calls(files, allowed_paths=frozenset())
    assert len(violations) == 1
    assert "bad_fixture.py" in violations[0]


# ------------------------------------------------------- suite backend gate ---


@pytest.mark.anyio
async def test_suite_enforces_both_anyio_backends_pass_when_both_run(tmp_path: Path) -> None:
    """Suite enforcement passes when async, method, and parametrized tests run on both backends."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_good.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.anyio\n"
        "async def test_ok(anyio_backend_name: str) -> None:\n"
        "    assert anyio_backend_name in {'asyncio', 'trio'}\n\n"
        "@pytest.mark.anyio\n"
        "@pytest.mark.parametrize('item', ['alpha', 'beta'])\n"
        "async def test_param(item: str, anyio_backend_name: str) -> None:\n"
        "    assert item in {'alpha', 'beta'}\n"
        "    assert anyio_backend_name in {'asyncio', 'trio'}\n\n"
        "class TestGroup:\n"
        "    @pytest.mark.anyio\n"
        "    async def test_method(self, anyio_backend_name: str) -> None:\n"
        "        assert anyio_backend_name in {'asyncio', 'trio'}\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc == 0, f"{stdout}\n{stderr}"


@pytest.mark.anyio
async def test_suite_fails_when_only_one_backend_selected(tmp_path: Path) -> None:
    """Filtering out one anyio backend (for example `-k asyncio`) fails the session."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_filtered.py").write_text(
        "import pytest\n\n@pytest.mark.anyio\nasync def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path, "-k", "asyncio")
    assert rc != 0
    assert "trio" in stdout + stderr


@pytest.mark.anyio
async def test_suite_fails_when_one_backend_is_skipped(tmp_path: Path) -> None:
    """Skipping an async test on one backend fails the session."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_skip.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.anyio\n"
        "async def test_skip_trio(anyio_backend_name: str) -> None:\n"
        "    if anyio_backend_name == 'trio':\n"
        "        pytest.skip('skipping trio')\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "trio" in stdout + stderr


@pytest.mark.anyio
async def test_suite_fails_when_async_test_misses_anyio_mark(tmp_path: Path) -> None:
    """An async test without `@pytest.mark.anyio` fails because it binds neither backend."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_unmarked.py").write_text(
        "async def test_forgot_mark() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "anyio_backend" in stdout + stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    "backends",
    [
        "['asyncio']",
        "['asyncio', 'trio']",
    ],
)
async def test_suite_fails_on_local_anyio_backend_parametrize(
    tmp_path: Path,
    backends: str,
) -> None:
    """Locally parametrizing `anyio_backend` fails even if both backends are listed."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_param.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.anyio\n"
        f"@pytest.mark.parametrize('anyio_backend', {backends})\n"
        "async def test_local() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "anyio_backend" in stdout + stderr


@pytest.mark.anyio
async def test_suite_fails_on_pytest_generate_tests_anyio_backend(tmp_path: Path) -> None:
    """Parametrizing `anyio_backend` via `pytest_generate_tests` fails the session."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_gen.py").write_text(
        "import pytest\n\n"
        "def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:\n"
        "    metafunc.parametrize('anyio_backend', ['asyncio', 'trio'], scope='module')\n\n"
        "@pytest.mark.anyio\n"
        "async def test_generated() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "anyio_backend" in stdout + stderr


@pytest.mark.anyio
async def test_suite_fails_when_test_module_overrides_anyio_backend(tmp_path: Path) -> None:
    """A test file defining its own `anyio_backend` fixture fails the session."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_override.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def anyio_backend() -> str:\n"
        "    return 'asyncio'\n\n"
        "@pytest.mark.anyio\n"
        "async def test_uses_override() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "anyio_backend" in stdout + stderr


@pytest.mark.anyio
async def test_suite_fails_when_sub_conftest_overrides_anyio_backend(tmp_path: Path) -> None:
    """A nested conftest overriding `anyio_backend` fails even on sync-only runs."""
    _write_proxy_conftest(tmp_path)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef anyio_backend() -> str:\n    return 'asyncio'\n",
        encoding="utf-8",
    )
    (sub / "test_sync.py").write_text(
        "def test_sync() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    assert "anyio_backend" in stdout + stderr


@pytest.mark.anyio
async def test_collect_only_succeeds_without_running_backends(tmp_path: Path) -> None:
    """`pytest --collect-only` passes when async tests are collected cleanly without execution."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_good.py").write_text(
        "import pytest\n\n@pytest.mark.anyio\nasync def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path, "--collect-only")
    assert rc == 0, f"{stdout}\n{stderr}"


# --------------------------------------------------- un-awaited coroutines ---


@pytest.mark.anyio
async def test_unawaited_coroutine_fails_pytest_suite(tmp_path: Path) -> None:
    """`filterwarnings = error` turns an un-awaited coroutine into a test failure."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_unawaited.py").write_text(
        "import pytest\n\n"
        "async def _coro() -> int:\n"
        "    return 1\n\n"
        "def test_sync_drops_coro() -> None:\n"
        "    _coro()\n\n"
        "@pytest.mark.anyio\n"
        "async def test_async_drops_coro() -> None:\n"
        "    _coro()\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    output = stdout + stderr
    assert "was never awaited" in output
    assert "3 failed" in output


@pytest.mark.anyio
async def test_module_retained_unawaited_coroutine_fails_suite(tmp_path: Path) -> None:
    """An un-awaited coroutine retained in module state still fails the pytest session."""
    _write_proxy_conftest(tmp_path)
    (tmp_path / "test_leaked_coro.py").write_text(
        "LEAKED: list[object] = []\n\n"
        "async def _retained_coro() -> int:\n"
        "    return 1\n\n"
        "def test_retains_coroutine() -> None:\n"
        "    LEAKED.append(_retained_coro())\n",
        encoding="utf-8",
    )
    rc, stdout, stderr = await _run_pytest_on(tmp_path)
    assert rc != 0
    output = stdout + stderr
    assert "_retained_coro" in output
    assert "un-awaited coroutine" in output
