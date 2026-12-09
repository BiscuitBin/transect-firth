# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""AST enforcement and positive controls for the no-monkeypatch gate over `tests/`."""

import ast
import re
import tokenize
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
LINT_FIXTURES_DIR = (TESTS_DIR / "fixtures" / "py-lint-violation").resolve()

_MONKEYPATCH_MARKER_RE = re.compile(r"#\s*monkeypatch:(?P<reason>[^#]*)")
_REASON_CONTENT_RE = re.compile(r"[A-Za-z0-9]")
_ATTR_BUILTINS: frozenset[str] = frozenset({"setattr", "delattr"})
_PAIR_LEN = 2


def _marked_lines(path: Path) -> set[int]:
    """Return 1-based line numbers carrying a non-empty `# monkeypatch: <reason>` comment.

    Returns:
        Set of line numbers having a valid `# monkeypatch: <reason>` marker.
    """
    valid: set[int] = set()
    with tokenize.open(path) as handle:
        for token in tokenize.generate_tokens(handle.readline):
            if token.type != tokenize.COMMENT:
                continue
            for match in _MONKEYPATCH_MARKER_RE.finditer(token.string):
                if _REASON_CONTENT_RE.search(match.group("reason")):
                    valid.add(token.start[0])
                    break
    return valid


def _dotted_name(node: ast.expr) -> tuple[str, ...] | None:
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


def _is_type_checking_guard(test: ast.expr) -> bool:
    dotted = _dotted_name(test)
    return dotted in {("TYPE_CHECKING",), ("typing", "TYPE_CHECKING")}


class _MonkeypatchScanner(ast.NodeVisitor):
    """AST visitor detecting unmarked monkeypatching, MonkeyPatch, setattr, and delattr."""

    def __init__(self, path: Path, marked_lines: set[int]) -> None:
        self.path = path
        self.marked_lines = marked_lines
        self.violations: list[str] = []

        self._pytest_aliases: set[str] = set()
        self._mp_mod_aliases: set[str] = set()
        self._mp_class_aliases: set[str] = set()
        self._builtins_aliases: set[str] = set()

        self._mp_instance_scopes: list[set[str]] = [{"monkeypatch"}]
        self._mp_method_scopes: list[set[str]] = [set()]
        self._attr_builtin_scopes: list[set[str]] = [set(_ATTR_BUILTINS)]

    @property
    def _mp_instances(self) -> set[str]:
        return self._mp_instance_scopes[-1]

    @property
    def _mp_methods(self) -> set[str]:
        return self._mp_method_scopes[-1]

    @property
    def _attr_builtins(self) -> set[str]:
        return self._attr_builtin_scopes[-1]

    def _has_marker(self, node: ast.AST) -> bool:
        lineno = getattr(node, "lineno", None)
        end_lineno = getattr(node, "end_lineno", None)
        return (lineno in self.marked_lines) or (
            end_lineno is not None and end_lineno in self.marked_lines
        )

    def _record(self, node: ast.AST, kind: str) -> None:
        if not self._has_marker(node):
            lineno = getattr(node, "lineno", 0)
            self.violations.append(
                f"{self.path}:{lineno}: {kind} requires `# monkeypatch: <reason>`"
            )

    def _is_monkeypatch_class_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in self._mp_class_aliases:
            return True
        dotted = _dotted_name(expr)
        if dotted is None or len(dotted) < _PAIR_LEN or dotted[-1] != "MonkeyPatch":
            return False
        head = dotted[0]
        if head in self._pytest_aliases and len(dotted) == _PAIR_LEN:
            return True
        if head in self._mp_mod_aliases and len(dotted) == _PAIR_LEN:
            return True
        return dotted == ("_pytest", "monkeypatch", "MonkeyPatch")

    def _is_monkeypatch_context_or_ctor_call(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        if self._is_monkeypatch_class_expr(func):
            return True
        if isinstance(func, ast.Attribute) and func.attr == "context":
            if self._is_monkeypatch_class_expr(func.value):
                return True
            if isinstance(func.value, ast.Name) and func.value.id in self._mp_instances:
                return True
        return False

    def _is_monkeypatch_attr_ref(self, expr: ast.expr) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and isinstance(expr.value, ast.Name)
            and expr.value.id in self._mp_instances
        )

    def _is_attr_builtin_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in self._attr_builtins:
            return True
        dotted = _dotted_name(expr)
        return (
            dotted is not None
            and len(dotted) == _PAIR_LEN
            and dotted[0] in self._builtins_aliases
            and dotted[1] in _ATTR_BUILTINS
        )

    @staticmethod
    def _annotation_names_monkeypatch(annotation: ast.expr | None) -> bool:
        if annotation is None:
            return False
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            text = annotation.value.strip()
            return text == "MonkeyPatch" or text.endswith(".MonkeyPatch")
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.Name) and sub.id == "MonkeyPatch":
                return True
            if isinstance(sub, ast.Attribute) and sub.attr == "MonkeyPatch":
                return True
        return False

    def visit_Import(self, node: ast.Import) -> None:
        """Track pytest, `_pytest.monkeypatch`, and builtins import aliases."""
        for alias in node.names:
            if alias.name == "pytest":
                self._pytest_aliases.add(alias.asname or "pytest")
            elif alias.name == "_pytest.monkeypatch":
                if alias.asname is not None:
                    self._mp_mod_aliases.add(alias.asname)
            elif alias.name == "builtins":
                self._builtins_aliases.add(alias.asname or "builtins")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Track `MonkeyPatch` and `setattr`/`delattr` from-imports."""
        module = node.module
        if module in {"pytest", "_pytest.monkeypatch"}:
            for alias in node.names:
                if alias.name == "MonkeyPatch":
                    self._mp_class_aliases.add(alias.asname or "MonkeyPatch")
        elif module == "_pytest":
            for alias in node.names:
                if alias.name == "monkeypatch":
                    self._mp_mod_aliases.add(alias.asname or "monkeypatch")
        elif module == "builtins":
            for alias in node.names:
                if alias.name in _ATTR_BUILTINS:
                    self._attr_builtins.add(alias.asname or alias.name)

    def visit_If(self, node: ast.If) -> None:
        """Skip `if TYPE_CHECKING:` blocks while scanning `else:` branches."""
        if _is_type_checking_guard(node.test):
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)

        new_instances = set(self._mp_instances)
        new_methods = set(self._mp_methods)
        new_attr_builtins = set(self._attr_builtins)

        all_args = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            *(a for a in (node.args.vararg, node.args.kwarg) if a is not None),
        ]
        for arg in all_args:
            if self._annotation_names_monkeypatch(arg.annotation):
                new_instances.add(arg.arg)

        self._mp_instance_scopes.append(new_instances)
        self._mp_method_scopes.append(new_methods)
        self._attr_builtin_scopes.append(new_attr_builtins)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._mp_instance_scopes.pop()
            self._mp_method_scopes.pop()
            self._attr_builtin_scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Visit a function body without flagging parameter/return type annotations."""
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Visit an async function body without flagging parameter/return type annotations."""
        self._visit_function(node)

    def _bind_alias(self, target: ast.expr, value: ast.expr) -> None:
        if not isinstance(target, ast.Name):
            return
        if (
            isinstance(value, ast.Name) and value.id in self._mp_instances
        ) or self._is_monkeypatch_context_or_ctor_call(value):
            self._mp_instances.add(target.id)
        elif self._is_monkeypatch_attr_ref(value):
            self._mp_methods.add(target.id)
        elif self._is_attr_builtin_expr(value):
            self._attr_builtins.add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        """Track local aliases of `monkeypatch`, `MonkeyPatch()`, and `setattr`/`delattr`."""
        for target in node.targets:
            self._bind_alias(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Visit annotated assignments while ignoring type annotations."""
        if node.value is not None:
            self._bind_alias(node.target, node.value)
            self.visit(node.value)
        self.visit(node.target)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            if (
                item.optional_vars is not None
                and isinstance(item.optional_vars, ast.Name)
                and self._is_monkeypatch_context_or_ctor_call(item.context_expr)
            ):
                self._mp_instances.add(item.optional_vars.id)
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        """Track context-managed `MonkeyPatch.context()` bindings."""
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        """Track async-with `MonkeyPatch.context()` bindings."""
        self._visit_with(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Check calls on `monkeypatch`, `MonkeyPatch`, and `setattr`/`delattr`."""
        func = node.func
        skip_func_visit = False

        if self._is_monkeypatch_class_expr(func):
            self._record(node, "use of pytest.MonkeyPatch")
            skip_func_visit = True
        elif isinstance(func, ast.Attribute) and self._is_monkeypatch_class_expr(func.value):
            self._record(node, f"use of pytest.MonkeyPatch.{func.attr}")
            skip_func_visit = True
        elif isinstance(func, ast.Attribute) and (
            isinstance(func.value, ast.Name) and func.value.id in self._mp_instances
        ):
            self._record(node, f"monkeypatch.{func.attr} call")
            skip_func_visit = True
        elif isinstance(func, ast.Name) and func.id in self._mp_methods:
            self._record(node, f"aliased monkeypatch call `{func.id}`")
            skip_func_visit = True
        elif self._is_attr_builtin_expr(func):
            dotted = _dotted_name(func)
            label = ".".join(dotted) if dotted is not None else "setattr/delattr"
            self._record(node, f"builtin `{label}` call")
            skip_func_visit = True

        if not skip_func_visit:
            self.visit(func)
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            self.visit(kw.value)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Catch non-call runtime references to `pytest.MonkeyPatch`."""
        if self._is_monkeypatch_class_expr(node):
            self._record(node, "use of pytest.MonkeyPatch")
            return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        """Catch non-call runtime references to imported `MonkeyPatch`."""
        if node.id in self._mp_class_aliases:
            self._record(node, f"use of `{node.id}` (pytest.MonkeyPatch)")


def scan_file_for_monkeypatches(path: Path) -> list[str]:
    """Return violations for unmarked monkeypatch, `MonkeyPatch`, `setattr`, or `delattr` uses.

    Returns:
        List of violation messages for `path`; empty when clean.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    scanner = _MonkeypatchScanner(path, _marked_lines(path))
    scanner.visit(tree)
    return scanner.violations


def _test_python_files(tests_root: Path = TESTS_DIR) -> list[Path]:
    """Return every `.py` file under `tests/` (conftest included) except lint fixtures.

    Returns:
        Sorted list of `.py` file paths under `tests_root`.
    """
    excluded = (tests_root / "fixtures" / "py-lint-violation").resolve()
    return [
        path for path in sorted(tests_root.rglob("*.py")) if excluded not in path.resolve().parents
    ]


def find_unmarked_monkeypatches(tests_root: Path = TESTS_DIR) -> list[str]:
    """Scan every test and conftest file under `tests_root` for unmarked monkeypatches.

    Returns:
        List of violation messages across all scanned files.
    """
    violations: list[str] = []
    for path in _test_python_files(tests_root):
        violations.extend(scan_file_for_monkeypatches(path))
    return violations


# ------------------------------------------------------------------- gates ---


def test_tests_contain_no_unmarked_monkeypatches() -> None:
    """Every monkeypatch, MonkeyPatch, setattr, or delattr in `tests/` carries a marker."""
    assert (TESTS_DIR / "conftest.py") in _test_python_files()
    assert find_unmarked_monkeypatches() == []


def test_src_directory_is_not_scanned_by_monkeypatch_gate() -> None:
    """Only `tests/` is scanned; `src/` modules are outside the no-monkeypatch gate."""
    scanned = {path.resolve() for path in _test_python_files()}
    src_root = (REPO_ROOT / "src").resolve()
    assert all(src_root not in path.parents for path in scanned)


@pytest.mark.parametrize(
    "snippet",
    [
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setattr(obj, 'x', 1)\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.delattr(obj, 'x')\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setitem(d, 'k', 1)\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.delitem(d, 'k')\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setenv('K', 'V')\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.delenv('K', raising=False)\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.chdir('/tmp')\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.syspath_prepend('/tmp')\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.undo()\n",
        "def test_a(monkeypatch) -> None:\n    mp = monkeypatch\n    mp.setenv('K', 'V')\n",
        "def test_a(monkeypatch) -> None:\n    fn = monkeypatch.setattr\n    fn(obj, 'x', 1)\n",
        (
            "import pytest\n"
            "def helper(patcher: pytest.MonkeyPatch) -> None:\n"
            "    patcher.setenv('K', 'V')\n"
        ),
        "import pytest\ndef test_a() -> None:\n    mp = pytest.MonkeyPatch()\n",
        (
            "import pytest\n"
            "def test_a() -> None:\n"
            "    with pytest.MonkeyPatch.context() as mp:\n"
            "        pass\n"
        ),
        (
            "from pytest import MonkeyPatch\n"
            "def test_a() -> None:\n"
            "    with MonkeyPatch.context() as mp:\n"
            "        pass\n"
        ),
        (
            "import pytest as pt\n"
            "def test_a() -> None:\n"
            "    cls = pt.MonkeyPatch\n"
            "    assert cls is not None\n"
        ),
        (
            "from _pytest.monkeypatch import MonkeyPatch\n"
            "def test_a() -> None:\n"
            "    mp = MonkeyPatch()\n"
        ),
        "def test_a() -> None:\n    setattr(obj, 'x', 1)\n",
        "def test_a() -> None:\n    delattr(obj, 'x')\n",
        "import builtins\ndef test_a() -> None:\n    builtins.setattr(obj, 'x', 1)\n",
        "import builtins as b\ndef test_a() -> None:\n    b.delattr(obj, 'x')\n",
        "from builtins import setattr as sa\ndef test_a() -> None:\n    sa(obj, 'x', 1)\n",
        "def test_a() -> None:\n    fn = setattr\n    fn(obj, 'x', 1)\n",
    ],
)
def test_monkeypatch_gate_catches_unmarked_uses(tmp_path: Path, snippet: str) -> None:
    """Positive control: every monkeypatch, MonkeyPatch, setattr, and delattr form fails."""
    target = tmp_path / "test_bad.py"
    target.write_text(snippet, encoding="utf-8")
    violations = scan_file_for_monkeypatches(target)
    assert violations, f"expected violation for:\n{snippet}"


@pytest.mark.parametrize(
    "snippet",
    [
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setenv('K', 'V')  # monkeypatch:\n",
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setenv('K', 'V')  # monkeypatch:   \n",
        (
            "def test_a(monkeypatch) -> None:\n"
            "    monkeypatch.setenv('K', 'V')  # monkeypatch:   # trailing\n"
        ),
        "def test_a(monkeypatch) -> None:\n    monkeypatch.setenv('K', 'V')  # monkeypatch: ---\n",
        "def test_a() -> None:\n    setattr(obj, 'x', 1)  # monkeypatch:\n",
        "def test_a() -> None:\n    delattr(obj, 'x')  # monkeypatch:   \n",
        "import pytest\ndef test_a() -> None:\n    pytest.MonkeyPatch()  # monkeypatch:\n",
        'def test_a() -> None:\n    setattr(obj, "x", "# monkeypatch: inside string")\n',
        (
            "def test_a() -> None:\n"
            "    # monkeypatch: on previous line does not cover next line\n"
            "    setattr(obj, 'x', 1)\n"
        ),
    ],
)
def test_monkeypatch_gate_rejects_empty_or_invalid_markers(tmp_path: Path, snippet: str) -> None:
    """Positive control: empty reasons, punctuation-only reasons, and string markers fail."""
    target = tmp_path / "test_empty_marker.py"
    target.write_text(snippet, encoding="utf-8")
    violations = scan_file_for_monkeypatches(target)
    assert violations, f"expected violation for:\n{snippet}"


def test_monkeypatch_gate_scans_conftest_files(tmp_path: Path) -> None:
    """Unmarked monkeypatch or setattr calls inside `conftest.py` files are caught."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def bad_fixture(monkeypatch: pytest.MonkeyPatch) -> None:\n"
        "    monkeypatch.setenv('BAD', '1')\n",
        encoding="utf-8",
    )
    violations = find_unmarked_monkeypatches(tmp_path)
    assert len(violations) == 1
    assert "conftest.py" in violations[0]


def test_monkeypatch_gate_allows_marked_uses_and_type_annotations(tmp_path: Path) -> None:
    """Marked uses with non-empty reasons and `MonkeyPatch` type annotations pass."""
    target = tmp_path / "test_good.py"
    target.write_text(
        "from typing import TYPE_CHECKING\n"
        "import pytest\n\n"
        "if TYPE_CHECKING:\n"
        "    from pytest import MonkeyPatch\n\n"
        "def test_marked(monkeypatch: pytest.MonkeyPatch) -> None:\n"
        "    monkeypatch.setenv('X', '1')  # monkeypatch: test env override path\n"
        "    monkeypatch.setattr(  # monkeypatch: multiline reason on open line\n"
        "        object,\n"
        "        'attr',\n"
        "        1,\n"
        "    )\n"
        "    setattr(object, 'x', 1)  # monkeypatch: synthetic attribute setup\n"
        "    delattr(object, 'x')  # monkeypatch: clean up synthetic attribute\n"
        "    with pytest.MonkeyPatch.context() as mp:  # monkeypatch: scoped patch\n"
        "        mp.chdir('/tmp')  # monkeypatch: verify relative path handling\n",
        encoding="utf-8",
    )
    assert scan_file_for_monkeypatches(target) == []
