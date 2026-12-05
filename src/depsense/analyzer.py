"""Walk a script's AST and record everything version-relevant:

* top-level imports (absolute only)
* fully resolved API paths, e.g. ``np.float`` -> ``numpy.float`` via import aliases
* calls with their keyword names, e.g. ``pandas.read_csv(error_bad_lines=...)``
* unresolved method calls / attribute names (``df.iteritems()``), used for medium-confidence rules
* syntax features that need a minimum Python version (walrus, match, ``type`` aliases, ...)
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

_BUILTIN_GENERICS = {"list", "dict", "tuple", "set", "frozenset", "type"}


@dataclass
class SyntaxFeature:
    min_python: str
    reason: str
    line: int


@dataclass
class Analysis:
    imports: dict[str, int] = field(default_factory=dict)  # top-level module -> first line
    # Imports guarded by `try: ... except ImportError:` (either branch): alternatives, not requirements.
    optional_imports: dict[str, int] = field(default_factory=dict)
    paths: list[tuple[str, int]] = field(default_factory=list)
    calls: list[tuple[str, frozenset[str], int]] = field(default_factory=list)
    methods: list[tuple[str, int]] = field(default_factory=list)
    attrs: list[tuple[str, int]] = field(default_factory=list)
    features: list[SyntaxFeature] = field(default_factory=list)
    future_annotations: bool = False
    aliases: dict[str, str] = field(default_factory=dict)  # local name -> full dotted path
    # Calls made inside a for/while loop: (resolved path, or ".method" if unresolved, line)
    loop_calls: list[tuple[str, int]] = field(default_factory=list)
    loop_pop0: list[int] = field(default_factory=list)  # lines with `x.pop(0)` inside a loop
    loop_str_concat: list[int] = field(default_factory=list)  # lines with `s += "..."` inside a loop


class _Visitor(ast.NodeVisitor):
    def __init__(self, result: Analysis, builtins: frozenset[str] = frozenset()) -> None:
        self.r = result
        self.builtins = builtins  # builtin names the script doesn't redefine
        self.aliases: dict[str, str] = result.aliases
        self.loop = 0
        self.guarded = 0  # inside a try body or handler that catches ImportError
        self.ambiguous: set[str] = set()  # names bound by guarded imports: which branch ran is unknown

    # ---------- helpers ----------
    def _dotted(self, node: ast.AST) -> str | None:
        """Resolve ``a.b.c`` to a full dotted path if its root is an imported name."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            if node.id in self.ambiguous:
                return None
            if node.id in self.aliases:
                return ".".join([self.aliases[node.id], *reversed(parts)])
            if node.id in self.builtins:
                return ".".join(["builtins", node.id, *reversed(parts)])
        return None

    def _feature(self, version: str, reason: str, node: ast.AST) -> None:
        self.r.features.append(SyntaxFeature(version, reason, getattr(node, "lineno", 0)))

    def _check_annotation(self, ann: ast.AST | None) -> None:
        if ann is None or self.r.future_annotations:
            return
        for sub in ast.walk(ann):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                self._feature("3.10", "`X | Y` union in an annotation is evaluated at runtime", sub)
                return

    def _check_type_params(self, node: ast.AST) -> None:
        params = getattr(node, "type_params", None) or []
        if params:
            self._feature("3.12", "generic `[T]` type-parameter syntax", node)
        if any(getattr(p, "default_value", None) is not None for p in params):
            self._feature("3.13", "type-parameter defaults `[T = int]`", node)

    # ---------- imports ----------
    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            top = a.name.split(".")[0]
            if self.guarded:
                self.r.optional_imports.setdefault(top, node.lineno)
                self._bind_ambiguous(a.asname or top)
                continue
            self.r.imports.setdefault(top, node.lineno)
            if a.asname:
                self.aliases[a.asname] = a.name
            else:
                self.aliases[top] = top
            self.r.paths.append((a.name, node.lineno))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module:
            return  # relative import: local code
        if node.module == "__future__":
            return
        if self.guarded:
            self.r.optional_imports.setdefault(node.module.split(".")[0], node.lineno)
            for a in node.names:
                self._bind_ambiguous(a.asname or a.name)
            return
        self.r.imports.setdefault(node.module.split(".")[0], node.lineno)
        self.r.paths.append((node.module, node.lineno))
        for a in node.names:
            if a.name == "*":
                continue
            full = f"{node.module}.{a.name}"
            self.aliases[a.asname or a.name] = full
            self.r.paths.append((full, node.lineno))

    def _bind_ambiguous(self, name: str) -> None:
        self.ambiguous.add(name)
        self.aliases.pop(name, None)

    def visit_Try(self, node: ast.Try) -> None:
        """`try: import x / except ImportError: import y` means either works: don't pin on it."""
        # Only when a handler offers a fallback (another import, or `x = None`). A handler that
        # just exits with "please install numpy" means numpy is required after all.
        if not any(_catches_import_error(h) and _has_fallback(h) for h in node.handlers):
            self.generic_visit(node)
            return
        self.guarded += 1
        for stmt in node.body:
            self.visit(stmt)
        for h in node.handlers:
            for stmt in h.body:
                self.visit(stmt)
        self.guarded -= 1
        for stmt in node.orelse + node.finalbody:
            self.visit(stmt)

    # ---------- usage ----------
    def visit_Attribute(self, node: ast.Attribute) -> None:
        path = self._dotted(node)
        if path:
            self.r.paths.append((path, node.lineno))
            return  # the rest of the chain is plain names
        self.r.attrs.append((node.attr, node.lineno))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return
        if node.id in self.ambiguous:
            return
        if node.id in self.aliases:
            self.r.paths.append((self.aliases[node.id], node.lineno))
        elif node.id in self.builtins:
            self.r.paths.append((f"builtins.{node.id}", node.lineno))

    def visit_Call(self, node: ast.Call) -> None:
        path = self._dotted(node.func) if isinstance(node.func, (ast.Attribute, ast.Name)) else None
        kws = frozenset(k.arg for k in node.keywords if k.arg)
        if path:
            self.r.calls.append((path, kws, node.lineno))
        elif isinstance(node.func, ast.Attribute):
            self.r.methods.append((node.func.attr, node.lineno))
        if self.loop:
            name = path or (f".{node.func.attr}" if isinstance(node.func, ast.Attribute) else "")
            if name:
                self.r.loop_calls.append((name, node.lineno))
            if (
                name == ".pop"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 0
            ):
                self.r.loop_pop0.append(node.lineno)
        self.generic_visit(node)

    # ---------- loops ----------
    def _in_loop(self, node: ast.AST) -> None:
        self.loop += 1
        self.generic_visit(node)
        self.loop -= 1

    visit_For = visit_AsyncFor = visit_While = _in_loop  # type: ignore[assignment]

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if (
            self.loop
            and isinstance(node.op, ast.Add)
            and isinstance(node.target, ast.Name)
            and (
                (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str))
                or isinstance(node.value, ast.JoinedStr)
                or (
                    isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "str"
                )
            )
        ):
            self.r.loop_str_concat.append(node.lineno)
        self.generic_visit(node)

    # ---------- syntax features ----------
    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._feature("3.8", "walrus operator `:=`", node)
        self.generic_visit(node)

    def visit_arguments(self, node: ast.arguments) -> None:
        if node.posonlyargs:
            self._feature("3.8", "positional-only parameters `/`", node.posonlyargs[0])
        for a in [*node.posonlyargs, *node.args, *node.kwonlyargs, node.vararg, node.kwarg]:
            if a is not None:
                self._check_annotation(a.annotation)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_type_params(node)
        self._check_annotation(node.returns)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._check_type_params(node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._check_annotation(node.annotation)
        self.generic_visit(node)

    def visit_Match(self, node: ast.AST) -> None:
        self._feature("3.10", "`match` statement", node)
        self.generic_visit(node)

    def visit_TryStar(self, node: ast.AST) -> None:
        self._feature("3.11", "`except*` exception groups", node)
        self.generic_visit(node)

    def visit_TypeAlias(self, node: ast.AST) -> None:
        self._feature("3.12", "`type X = ...` alias statement", node)
        self._check_type_params(node)
        self.generic_visit(node)

    def visit_TemplateStr(self, node: ast.AST) -> None:
        self._feature("3.14", 't-string template literal `t"..."`', node)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if (
            not self.r.future_annotations
            and isinstance(node.value, ast.Name)
            and node.value.id in _BUILTIN_GENERICS
            and node.value.id not in self.aliases
        ):
            self._feature("3.9", f"builtin generic `{node.value.id}[...]`", node)
        self.generic_visit(node)


def analyze_source(source: str, filename: str = "<script>") -> Analysis:
    """Parse ``source`` with the running interpreter's grammar and analyze it.

    Raises ``SyntaxError`` if the code can't be parsed (e.g. Python 2 code, or syntax
    newer than the interpreter depsense runs on).
    """
    tree = ast.parse(source, filename=filename)
    result = Analysis()
    result.future_annotations = any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
        for n in tree.body
    )
    from .generated import builtin_names

    _Visitor(result, builtin_names() - _defined_names(tree)).visit(tree)
    return result


def _catches_import_error(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True  # bare `except:`
    types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    names = {t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else "" for t in types}
    return bool(names & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"})


def _has_fallback(h: ast.ExceptHandler) -> bool:
    return any(isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign)) for stmt in h.body for n in ast.walk(stmt))


def _defined_names(tree: ast.AST) -> set[str]:
    """Names the script binds itself (assignments, defs, params, imports): these shadow builtins."""
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            out.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, ast.alias):
            out.add((n.asname or n.name).split(".")[0])
    return out
