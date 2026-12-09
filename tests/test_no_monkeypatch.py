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
_TRIPLE_LEN = 3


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


def _unpack_pairs(target: ast.expr, value: ast.expr) -> list[tuple[ast.expr, ast.expr]]:
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
    ):
        pairs: list[tuple[ast.expr, ast.expr]] = []
        for sub_target, sub_value in zip(target.elts, value.elts, strict=True):
            pairs.extend(_unpack_pairs(sub_target, sub_value))
        return pairs
    return [(target, value)]


class _MonkeypatchScanner(ast.NodeVisitor):
    """AST visitor detecting unmarked monkeypatching, MonkeyPatch, setattr, and delattr."""

    def __init__(self, path: Path, marked_lines: set[int]) -> None:
        self.path = path
        self.marked_lines = marked_lines
        self.violations: list[str] = []

        self._pytest_aliases: set[str] = set()
        self._internal_pytest_aliases: set[str] = set()
        self._mp_mod_aliases: set[str] = set()
        self._mp_class_aliases: set[str] = set()
        self._mp_type_aliases: set[str] = {"MonkeyPatch"}
        self._builtins_aliases: set[str] = {"__builtins__"}
        self._getattr_aliases: set[str] = {"getattr"}

        self._mp_instance_scopes: list[set[str]] = [{"monkeypatch"}]
        self._mp_self_attr_scopes: list[set[str]] = [set()]
        self._mp_method_scopes: list[set[str]] = [set()]
        self._attr_builtin_scopes: list[set[str]] = [set(_ATTR_BUILTINS)]

    @property
    def _mp_instances(self) -> set[str]:
        return self._mp_instance_scopes[-1]

    @property
    def _mp_self_attrs(self) -> set[str]:
        return self._mp_self_attr_scopes[-1]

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

    def _is_getattr_call(self, expr: ast.expr) -> tuple[ast.expr, str] | None:
        if not isinstance(expr, ast.Call) or len(expr.args) < _PAIR_LEN:
            return None
        attr_arg = expr.args[1]
        if not isinstance(attr_arg, ast.Constant) or not isinstance(attr_arg.value, str):
            return None
        func = expr.func
        if isinstance(func, ast.Name) and func.id in self._getattr_aliases:
            return (expr.args[0], attr_arg.value)
        dotted = _dotted_name(func)
        if (
            dotted is not None
            and len(dotted) == _PAIR_LEN
            and dotted[0] in self._builtins_aliases
            and dotted[1] == "getattr"
        ):
            return (expr.args[0], attr_arg.value)
        return None

    def _is_pytest_or_mp_module_expr(self, expr: ast.expr) -> bool:
        dotted = _dotted_name(expr)
        if dotted is None:
            return False
        if len(dotted) == 1:
            return dotted[0] in self._pytest_aliases or dotted[0] in self._mp_mod_aliases
        return (
            len(dotted) == _PAIR_LEN
            and (dotted[0] == "_pytest" or dotted[0] in self._internal_pytest_aliases)
            and dotted[1] == "monkeypatch"
        )

    def _is_monkeypatch_class_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return self._is_monkeypatch_class_expr(expr.value)
        if isinstance(expr, ast.Name) and expr.id in self._mp_class_aliases:
            return True
        ga = self._is_getattr_call(expr)
        if ga is not None and ga[1] == "MonkeyPatch" and self._is_pytest_or_mp_module_expr(ga[0]):
            return True
        dotted = _dotted_name(expr)
        if dotted is None or len(dotted) < _PAIR_LEN or dotted[-1] != "MonkeyPatch":
            return False
        head = dotted[0]
        if (head in self._pytest_aliases or head in self._mp_mod_aliases) and (
            len(dotted) == _PAIR_LEN
        ):
            return True
        return (
            len(dotted) == _TRIPLE_LEN
            and (head == "_pytest" or head in self._internal_pytest_aliases)
            and dotted[1] == "monkeypatch"
        )

    def _is_monkeypatch_instance_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return self._is_monkeypatch_instance_expr(expr.value)
        if isinstance(expr, ast.Name) and expr.id in self._mp_instances:
            return True
        dotted = _dotted_name(expr)
        return (
            dotted is not None
            and len(dotted) == _PAIR_LEN
            and dotted[0] == "self"
            and dotted[1] in self._mp_self_attrs
        )

    @staticmethod
    def _is_getfixturevalue_monkeypatch(expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if not (isinstance(expr.func, ast.Attribute) and expr.func.attr == "getfixturevalue"):
            return False
        if expr.args and isinstance(expr.args[0], ast.Constant):
            return expr.args[0].value == "monkeypatch"
        return any(
            kw.arg == "argname"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value == "monkeypatch"
            for kw in expr.keywords
        )

    def _is_monkeypatch_context_or_ctor_call(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return self._is_monkeypatch_context_or_ctor_call(expr.value)
        if self._is_getfixturevalue_monkeypatch(expr):
            return True
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        if self._is_monkeypatch_class_expr(func):
            return True
        if isinstance(func, ast.Attribute) and func.attr == "context":
            return (
                self._is_monkeypatch_class_expr(func.value)
                or self._is_monkeypatch_instance_expr(func.value)
                or self._is_monkeypatch_context_or_ctor_call(func.value)
            )
        return False

    def _is_monkeypatch_method_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return self._is_monkeypatch_method_expr(expr.value)
        if isinstance(expr, ast.Name) and expr.id in self._mp_methods:
            return True
        if isinstance(expr, ast.Attribute) and self._is_monkeypatch_instance_expr(expr.value):
            return True
        ga = self._is_getattr_call(expr)
        return ga is not None and self._is_monkeypatch_instance_expr(ga[0])

    def _is_attr_builtin_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.NamedExpr):
            return self._is_attr_builtin_expr(expr.value)
        if isinstance(expr, ast.Name) and expr.id in self._attr_builtins:
            return True
        dotted = _dotted_name(expr)
        if (
            dotted is not None
            and len(dotted) == _PAIR_LEN
            and dotted[0] in self._builtins_aliases
            and dotted[1] in _ATTR_BUILTINS
        ):
            return True
        if (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Name)
            and expr.value.id in self._builtins_aliases
            and isinstance(expr.slice, ast.Constant)
            and expr.slice.value in _ATTR_BUILTINS
        ):
            return True
        ga = self._is_getattr_call(expr)
        return (
            ga is not None
            and ga[1] in _ATTR_BUILTINS
            and isinstance(ga[0], ast.Name)
            and ga[0].id in self._builtins_aliases
        )

    def _annotation_names_monkeypatch(self, annotation: ast.expr | None) -> bool:
        if annotation is None:
            return False
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            text = annotation.value.strip()
            return text in self._mp_type_aliases or any(
                text.endswith(f".{name}") for name in self._mp_type_aliases
            )
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.Name) and sub.id in self._mp_type_aliases:
                return True
            if isinstance(sub, ast.Attribute) and sub.attr in self._mp_type_aliases:
                return True
        return False

    def _collect_type_checking_aliases(self, stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            for node in ast.walk(stmt):
                if isinstance(node, ast.ImportFrom) and node.module in {
                    "pytest",
                    "_pytest.monkeypatch",
                }:
                    for alias in node.names:
                        if alias.name == "MonkeyPatch":
                            self._mp_type_aliases.add(alias.asname or "MonkeyPatch")

    def visit_Import(self, node: ast.Import) -> None:
        """Track pytest, `_pytest`, `_pytest.monkeypatch`, and builtins import aliases."""
        for alias in node.names:
            if alias.name == "pytest":
                self._pytest_aliases.add(alias.asname or "pytest")
            elif alias.name == "_pytest":
                self._internal_pytest_aliases.add(alias.asname or "_pytest")
            elif alias.name == "_pytest.monkeypatch":
                if alias.asname is not None:
                    self._mp_mod_aliases.add(alias.asname)
                else:
                    self._internal_pytest_aliases.add("_pytest")
            elif alias.name == "builtins":
                self._builtins_aliases.add(alias.asname or "builtins")

    def _record_builtin_from_import(self, names: list[ast.alias]) -> None:
        for alias in names:
            if alias.name in _ATTR_BUILTINS:
                self._attr_builtins.add(alias.asname or alias.name)
            elif alias.name == "getattr":
                self._getattr_aliases.add(alias.asname or "getattr")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Track `MonkeyPatch`, `getattr`, and `setattr`/`delattr` from-imports."""
        module = node.module
        if module in {"pytest", "_pytest.monkeypatch"}:
            for alias in node.names:
                if alias.name == "MonkeyPatch":
                    bound = alias.asname or "MonkeyPatch"
                    self._mp_class_aliases.add(bound)
                    self._mp_type_aliases.add(bound)
        elif module == "_pytest":
            self._mp_mod_aliases.update(
                alias.asname or "monkeypatch"
                for alias in node.names
                if alias.name == "monkeypatch"
            )
        elif module == "builtins":
            self._record_builtin_from_import(node.names)

    def visit_If(self, node: ast.If) -> None:
        """Record type-only `MonkeyPatch` aliases inside `if TYPE_CHECKING:` and scan `else:`."""
        if _is_type_checking_guard(node.test):
            self._collect_type_checking_aliases(node.body)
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
        new_self_attrs = set(self._mp_self_attrs)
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
        self._mp_self_attr_scopes.append(new_self_attrs)
        self._mp_method_scopes.append(new_methods)
        self._attr_builtin_scopes.append(new_attr_builtins)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._mp_instance_scopes.pop()
            self._mp_self_attr_scopes.pop()
            self._mp_method_scopes.pop()
            self._attr_builtin_scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Visit a function body without flagging parameter/return type annotations."""
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Visit an async function body without flagging parameter/return type annotations."""
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Share `self.<attr>` monkeypatch bindings across methods within a test class."""
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self._mp_self_attr_scopes.append(set(self._mp_self_attrs))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._mp_self_attr_scopes.pop()

    def _bind_alias(self, target: ast.expr, value: ast.expr) -> None:
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and (
                self._is_monkeypatch_instance_expr(value)
                or self._is_monkeypatch_context_or_ctor_call(value)
            )
        ):
            self._mp_self_attrs.add(target.attr)
            return

        if not isinstance(target, ast.Name):
            return
        if self._is_monkeypatch_instance_expr(value) or self._is_monkeypatch_context_or_ctor_call(
            value
        ):
            self._mp_instances.add(target.id)
        elif self._is_monkeypatch_class_expr(value):
            self._mp_class_aliases.add(target.id)
        elif self._is_monkeypatch_method_expr(value):
            self._mp_methods.add(target.id)
        elif self._is_attr_builtin_expr(value):
            self._attr_builtins.add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        """Track local aliases (including unpacking) of monkeypatch and setattr/delattr."""
        for target in node.targets:
            for sub_target, sub_value in _unpack_pairs(target, node.value):
                self._bind_alias(sub_target, sub_value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Visit annotated assignments while ignoring type annotations."""
        if isinstance(node.target, ast.Name) and self._annotation_names_monkeypatch(
            node.annotation
        ):
            self._mp_instances.add(node.target.id)
        if node.value is not None:
            for sub_target, sub_value in _unpack_pairs(node.target, node.value):
                self._bind_alias(sub_target, sub_value)
            self.visit(node.value)
        self.visit(node.target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        """Track walrus-expression aliases of monkeypatch, MonkeyPatch, and setattr/delattr."""
        self._bind_alias(node.target, node.value)
        self.generic_visit(node)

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

    def _classify_getattr_call(self, node: ast.Call) -> str | None:
        ga = self._is_getattr_call(node)
        if ga is None:
            return None
        target_expr, attr_name = ga
        if self._is_monkeypatch_instance_expr(target_expr):
            return f"dynamic lookup `getattr(monkeypatch, {attr_name!r})`"
        if attr_name == "MonkeyPatch" and self._is_pytest_or_mp_module_expr(target_expr):
            return "dynamic lookup of pytest.MonkeyPatch"
        if (
            attr_name in _ATTR_BUILTINS
            and isinstance(target_expr, ast.Name)
            and target_expr.id in self._builtins_aliases
        ):
            return f"dynamic lookup of builtin `{attr_name}`"
        return None

    def _classify_call(self, node: ast.Call) -> str | None:
        func = node.func
        if self._is_getfixturevalue_monkeypatch(node):
            return 'dynamic `getfixturevalue("monkeypatch")` lookup'
        if self._is_monkeypatch_class_expr(func):
            return "use of pytest.MonkeyPatch"
        if isinstance(func, ast.Attribute) and (
            self._is_monkeypatch_class_expr(func.value)
            or (
                func.attr == "context"
                and isinstance(func.value, ast.Call)
                and self._is_monkeypatch_class_expr(func.value.func)
            )
        ):
            return f"use of pytest.MonkeyPatch.{func.attr}"
        if self._is_monkeypatch_method_expr(func):
            return "monkeypatch fixture call"
        if self._is_attr_builtin_expr(func):
            dotted = _dotted_name(func)
            label = ".".join(dotted) if dotted is not None else "setattr/delattr"
            return f"builtin `{label}` call"
        return self._classify_getattr_call(node)

    def _check_escaping_mp_instances(self, expr: ast.expr | None, kind: str) -> None:
        if expr is None:
            return
        if self._is_monkeypatch_instance_expr(expr):
            self._record(expr, kind)
        elif isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            for elt in expr.elts:
                self._check_escaping_mp_instances(elt, kind)
        elif isinstance(expr, ast.Dict):
            for key in expr.keys:
                self._check_escaping_mp_instances(key, kind)
            for value in expr.values:
                self._check_escaping_mp_instances(value, kind)

    def visit_Return(self, node: ast.Return) -> None:
        """Catch fixtures/helpers returning a monkeypatch instance without a marker."""
        self._check_escaping_mp_instances(node.value, "returning monkeypatch instance")
        self.generic_visit(node)

    def visit_Yield(self, node: ast.Yield) -> None:
        """Catch generator fixtures yielding a monkeypatch instance without a marker."""
        self._check_escaping_mp_instances(node.value, "yielding monkeypatch instance")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Check calls on `monkeypatch`, `MonkeyPatch`, and `setattr`/`delattr`."""
        kind = self._classify_call(node)
        if kind is not None:
            self._record(node, kind)
        else:
            self.visit(node.func)
            for arg in node.args:
                self._check_escaping_mp_instances(arg, "passing monkeypatch instance to call")
            for kw in node.keywords:
                self._check_escaping_mp_instances(kw.value, "passing monkeypatch instance to call")
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            self.visit(kw.value)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Catch non-call references to `MonkeyPatch`, `monkeypatch.<attr>`, or attr builtins."""
        if self._is_monkeypatch_class_expr(node):
            self._record(node, "use of pytest.MonkeyPatch")
            return
        if self._is_monkeypatch_instance_expr(node.value):
            self._record(node, f"reference to monkeypatch.{node.attr}")
            return
        if self._is_attr_builtin_expr(node):
            self._record(node, f"reference to builtin `{node.attr}`")
            return
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        """Catch non-call lookups such as `__builtins__['setattr']`."""
        if self._is_attr_builtin_expr(node):
            self._record(node, "reference to builtin `setattr/delattr`")
            return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        """Catch non-call runtime references to `MonkeyPatch`, monkeypatch methods, or builtins."""
        if not isinstance(node.ctx, ast.Load):
            return
        if node.id in self._mp_class_aliases:
            self._record(node, f"use of `{node.id}` (pytest.MonkeyPatch)")
        elif node.id in self._mp_methods:
            self._record(node, f"reference to monkeypatch method `{node.id}`")
        elif node.id in self._attr_builtins:
            self._record(node, f"reference to builtin `{node.id}`")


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
        "def test_a(monkeypatch) -> None:\n    (mp,) = (monkeypatch,)\n    mp.setenv('K', 'V')\n",
        "def test_a(monkeypatch) -> None:\n    (mp := monkeypatch).setenv('K', 'V')\n",
        (
            "def test_a(monkeypatch) -> None:\n"
            "    f1 = monkeypatch.setattr\n"
            "    f2 = f1\n"
            "    f2(obj, 'x', 1)\n"
        ),
        ("def test_a(monkeypatch) -> None:\n    getattr(monkeypatch, 'setenv')('K', 'V')\n"),
        (
            "def test_a(request) -> None:\n"
            "    mp = request.getfixturevalue('monkeypatch')\n"
            "    mp.setenv('K', 'V')\n"
        ),
        (
            "class TestA:\n"
            "    def test_a(self, monkeypatch) -> None:\n"
            "        self.mp = monkeypatch\n"
            "        self.mp.setenv('K', 'V')\n"
        ),
        (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from pytest import MonkeyPatch as MP\n"
            "def helper(patcher: 'MP') -> None:\n"
            "    patcher.setenv('K', 'V')\n"
        ),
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
            "import pytest\n"
            "def test_a() -> None:\n"
            "    with pytest.MonkeyPatch().context() as mp:  # monkeypatch: scoped\n"
            "        mp.setenv('K', 'V')\n"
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
        ("import pytest\ndef test_a() -> None:\n    getattr(pytest, 'MonkeyPatch')()\n"),
        ("import _pytest as p\ndef test_a() -> None:\n    p.monkeypatch.MonkeyPatch()\n"),
        (
            "from _pytest.monkeypatch import MonkeyPatch\n"
            "def test_a() -> None:\n"
            "    mp = MonkeyPatch()\n"
        ),
        "def test_a() -> None:\n    setattr(obj, 'x', 1)\n",
        "def test_a() -> None:\n    delattr(obj, 'x')\n",
        "import builtins\ndef test_a() -> None:\n    builtins.setattr(obj, 'x', 1)\n",
        "import builtins\ndef test_a() -> None:\n    getattr(builtins, 'setattr')(obj, 'x', 1)\n",
        "def test_a() -> None:\n    __builtins__.setattr(obj, 'x', 1)\n",
        "def test_a() -> None:\n    __builtins__['delattr'](obj, 'x')\n",
        "import builtins as b\ndef test_a() -> None:\n    b.delattr(obj, 'x')\n",
        "from builtins import setattr as sa\ndef test_a() -> None:\n    sa(obj, 'x', 1)\n",
        "def test_a() -> None:\n    fn = setattr\n    fn(obj, 'x', 1)\n",
        (
            "from collections.abc import Callable\n"
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def set_env(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:\n"
            "    return monkeypatch.setenv\n"
        ),
        (
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def patcher(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:\n"
            "    return monkeypatch\n"
        ),
        (
            "from collections.abc import Iterator\n"
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def patcher(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:\n"
            "    yield monkeypatch\n"
        ),
        (
            "from functools import partial\n"
            "import pytest\n\n"
            "def test_a(monkeypatch: pytest.MonkeyPatch) -> None:\n"
            "    f = partial(monkeypatch.setenv, 'K')\n"
            "    f('V')\n"
        ),
        (
            "import pytest\n\n"
            "def test_a(monkeypatch: pytest.MonkeyPatch) -> None:\n"
            "    helper(monkeypatch)\n"
        ),
        (
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def set_env(monkeypatch: pytest.MonkeyPatch) -> object:\n"
            "    return getattr(monkeypatch, 'setenv')\n"
        ),
        (
            "from functools import partial\n\n"
            "def test_a() -> None:\n"
            "    mutate = partial(setattr, obj)\n"
            "    mutate('x', 1)\n"
        ),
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
        "from collections.abc import Callable\n"
        "from typing import TYPE_CHECKING\n"
        "import pytest\n\n"
        "if TYPE_CHECKING:\n"
        "    from pytest import MonkeyPatch\n\n"
        "@pytest.fixture\n"
        "def marked_set_env(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:\n"
        "    return monkeypatch.setenv  # monkeypatch: explicit fixture env setter\n\n"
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
