"""Turn an :class:`Analysis` into concrete requirements: a Python range and
per-package version ranges, each with the evidence (file line + reason) behind it.
"""

from __future__ import annotations

import fnmatch
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from packaging.version import Version

from .analyzer import Analysis, analyze_source
from .generated import all_rules
from .knowledge import (
    IMPORT_TO_PACKAGE,
    NEW_STDLIB,
    NUMPY2_READY,
    PYTHON,
    PYTHON_CAPS,
    REMOVED_STDLIB,
    REMOVED_STDLIB_NOTES,
    Rule,
)
from .pypi import PyPIClient, PyPIError
from .sources import Source, iter_project_files, load_file, local_module_names

_STDLIB = set(sys.stdlib_module_names) | NEW_STDLIB | {"__future__"}


def normalize(name: str) -> str:
    """PEP 503 name normalization (``scikit_learn`` == ``Scikit-Learn``)."""
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass
class Evidence:
    spec: str
    reason: str
    line: int
    confidence: str  # "high" | "medium"
    where: str = ""  # human location; set for notebooks and project files

    @property
    def loc(self) -> str:
        return self.where or f"line {self.line}"


@dataclass
class Bounds:
    lower: tuple[Version, Evidence] | None = None
    upper: tuple[Version, Evidence] | None = None
    evidence: list[Evidence] = field(default_factory=list)

    def add(self, ev: Evidence) -> None:
        self.evidence.append(ev)
        v = Version(ev.spec.lstrip(">=<"))
        if ev.spec.startswith(">="):
            if self.lower is None or v > self.lower[0]:
                self.lower = (v, ev)
        elif self.upper is None or v < self.upper[0]:
            self.upper = (v, ev)

    @property
    def conflict(self) -> bool:
        return bool(self.lower and self.upper and self.lower[0] >= self.upper[0])

    @property
    def specifier(self) -> str:
        parts = []
        if self.lower:
            parts.append(f">={self.lower[0]}")
        if self.upper:
            parts.append(f"<{self.upper[0]}")
        return ",".join(parts)


@dataclass
class Package:
    name: str  # PyPI name
    import_name: str
    line: int
    guessed: bool  # True when we assumed PyPI name == import name
    bounds: Bounds = field(default_factory=Bounds)
    where: str = ""
    via: str = ""  # set when the code doesn't import it but another requirement needs it

    @property
    def loc(self) -> str:
        return self.where or f"line {self.line}"

    @property
    def requirement(self) -> str:
        return f"{self.name}{self.bounds.specifier}"


@dataclass
class Requirements:
    python: Bounds
    packages: list[Package]
    local_modules: list[str]
    warnings: list[str] = field(default_factory=list)

    @property
    def conflicts(self) -> list[str]:
        out = []
        for label, b in [("python", self.python), *[(p.name, p.bounds) for p in self.packages]]:
            if b.conflict:
                assert b.lower and b.upper
                out.append(
                    f"{label}: needs >={b.lower[0]} ({b.lower[1].loc}: {b.lower[1].reason}) "
                    f"but also <{b.upper[0]} ({b.upper[1].loc}: {b.upper[1].reason})"
                )
        return out


def _is_local(module: str, script_dir: Path | None, local_names: set[str]) -> bool:
    if module in local_names:
        return True
    if script_dir is None:
        return False
    return (script_dir / f"{module}.py").exists() or (script_dir / module).is_dir()


@dataclass
class _Index:
    paths: dict[str, list[tuple[int, Rule]]] = field(default_factory=dict)
    keywords: dict[tuple[str, str], list[tuple[int, Rule]]] = field(default_factory=dict)
    methods: dict[str, list[tuple[int, Rule]]] = field(default_factory=dict)
    attrs: dict[str, list[tuple[int, Rule]]] = field(default_factory=dict)


@cache
def _rule_index() -> _Index:
    """Rules keyed for O(1) lookup: there are thousands once generated rules are loaded."""
    idx = _Index()
    for i, r in enumerate(all_rules()):
        if r.kind == "path":
            idx.paths.setdefault(r.match, []).append((i, r))
        elif r.kind == "keyword":
            idx.keywords.setdefault((r.match, r.keyword or ""), []).append((i, r))
        elif r.kind == "method":
            idx.methods.setdefault(r.match, []).append((i, r))
        else:
            idx.attrs.setdefault(r.match, []).append((i, r))
    return idx


def resolve(
    analysis: Analysis,
    script_dir: Path | None = None,
    min_confidence: str = "medium",
    pypi: PyPIClient | None = None,
) -> Requirements:
    return finish(collect(analysis, script_dir, min_confidence), pypi)


def collect(
    analysis: Analysis,
    script_dir: Path | None = None,
    min_confidence: str = "medium",
    locate: Callable[[int], str] | None = None,
    local_names: set[str] | None = None,
) -> Requirements:
    """Everything the code itself tells us. PyPI-derived Python caps come later in :func:`finish`."""
    local_names = local_names or set()
    loc = locate or (lambda _line: "")
    python = Bounds()
    packages: dict[str, Package] = {}
    local: list[str] = []

    for f in analysis.features:
        python.add(Evidence(f">={f.min_python}", f"uses {f.reason}", f.line, "high", loc(f.line)))

    for mod, line in sorted(analysis.imports.items(), key=lambda kv: kv[1]):
        if mod in REMOVED_STDLIB:
            note = REMOVED_STDLIB_NOTES.get(mod)
            reason = f"imports `{mod}`, removed from the stdlib in Python {REMOVED_STDLIB[mod]}"
            reason += f"; {note}" if note else ""
            python.add(Evidence(f"<{REMOVED_STDLIB[mod]}", reason, line, "high", loc(line)))
            continue
        if mod in _STDLIB:
            continue
        if _is_local(mod, script_dir, local_names):
            local.append(mod)
            continue
        dist = IMPORT_TO_PACKAGE.get(mod, mod)
        key = normalize(dist)
        if key not in packages:
            packages[key] = Package(dist, mod, line, guessed=mod not in IMPORT_TO_PACKAGE, where=loc(line))

    allowed = {"high"} if min_confidence == "high" else {"high", "medium"}
    seen: set[tuple[int, int]] = set()  # (rule index, line) dedupe

    def hit(i: int, rule: Rule, line: int) -> None:
        if rule.confidence not in allowed or (i, line) in seen:
            return
        seen.add((i, line))
        ev = Evidence(rule.spec, rule.reason, line, rule.confidence, loc(line))
        if rule.target == PYTHON:
            python.add(ev)
            return
        pkg = packages.get(normalize(rule.target))
        if pkg is not None:
            pkg.bounds.add(ev)

    idx = _rule_index()
    for path, line in analysis.paths:
        parts = path.split(".")
        for n in range(1, len(parts) + 1):  # a rule on `numpy.compat` matches `numpy.compat.py3k`
            for i, rule in idx.paths.get(".".join(parts[:n]), ()):
                hit(i, rule, line)
    for path, kws, line in analysis.calls:
        for kw in kws:
            for i, rule in idx.keywords.get((path, kw), ()):
                hit(i, rule, line)
    for kind, source in (("method", analysis.methods), ("attr", analysis.attrs)):
        table = idx.methods if kind == "method" else idx.attrs
        for name, line in source:
            for i, rule in table.get(name, ()):
                if not rule.gate or rule.gate in analysis.imports:
                    hit(i, rule, line)

    return Requirements(python, list(packages.values()), local)


def finish(reqs: Requirements, pypi: PyPIClient | None = None) -> Requirements:
    """Apply cross-package limits: old compiled libraries need NumPy 1.x, and every library
    version limits Python (from PyPI wheel tags, or the built-in table)."""
    _numpy_abi(reqs)
    for pkg in reqs.packages:
        _python_caps(pkg, reqs.python, pypi, reqs.warnings)
    return reqs


def _numpy_abi(reqs: Requirements) -> None:
    """Old scikit-learn/scipy/pandas/... crash on import under NumPy 2: pin numpy<2 for them."""
    ready = {normalize(k): Version(v) for k, v in NUMPY2_READY.items()}
    for pkg in list(reqs.packages):
        first_ok = ready.get(normalize(pkg.name))
        if first_ok is None or pkg.bounds.upper is None or pkg.bounds.upper[0] > first_ok:
            continue
        anchor = pkg.bounds.upper[1]
        numpy = next((p for p in reqs.packages if normalize(p.name) == "numpy"), None)
        if numpy is None:
            numpy = Package("numpy", "numpy", anchor.line, False, where=anchor.where, via=pkg.requirement)
            reqs.packages.append(numpy)
        why = f"{pkg.requirement} was built against NumPy 1.x and fails to import under NumPy 2"
        numpy.bounds.add(Evidence("<2.0", why, anchor.line, anchor.confidence, anchor.where))


def merge(parts: list[Requirements]) -> Requirements:
    """Combine requirements from several files into one set."""
    python = Bounds()
    packages: dict[str, Package] = {}
    local: list[str] = []
    warnings: list[str] = []
    for r in parts:
        for ev in r.python.evidence:
            python.add(ev)
        for p in r.packages:
            key = normalize(p.name)
            if key not in packages:
                packages[key] = Package(p.name, p.import_name, p.line, p.guessed, where=p.where, via=p.via)
            for ev in p.bounds.evidence:
                packages[key].bounds.add(ev)
        local += [m for m in r.local_modules if m not in local]
        warnings += r.warnings
    return Requirements(python, list(packages.values()), local, warnings)


def _python_caps(pkg: Package, python: Bounds, pypi: PyPIClient | None, warnings: list[str]) -> None:
    """A library version also limits Python: old releases have no wheels for new Pythons.

    Prefer live PyPI data; fall back to the curated table when offline or PyPI fails.
    """
    anchor = pkg.bounds.upper[1] if pkg.bounds.upper else None
    line = anchor.line if anchor else pkg.line
    where = anchor.where if anchor else pkg.where
    conf = anchor.confidence if anchor else "high"
    if pypi is not None:
        try:
            support = pypi.python_support(pkg.name, pkg.bounds.specifier)
        except PyPIError as e:
            warnings.append(f"{e}; using built-in table")
        else:
            if support.upper:
                python.add(Evidence(f"<{support.upper}", support.upper_reason or "", line, conf, where))
            if support.lower:
                python.add(Evidence(f">={support.lower}", support.lower_reason or "", pkg.line, conf, pkg.where))
            return
    if pkg.bounds.upper is None:
        return
    for before, py_upper in {normalize(k): v for k, v in PYTHON_CAPS.items()}.get(normalize(pkg.name), []):
        if pkg.bounds.upper[0] <= Version(before):
            reason = f"{pkg.name}{pkg.bounds.specifier} has no wheels for Python {py_upper}+ (built-in table)"
            python.add(Evidence(f"<{py_upper}", reason, line, conf, where))
            return


def resolve_file(
    path: Path, min_confidence: str = "medium", pypi: PyPIClient | None = None, exclude: list[str] | None = None
) -> Requirements:
    """A script, a notebook, or a whole project folder."""
    if path.is_dir():
        return resolve_project(path, min_confidence, pypi, exclude)
    src = load_file(path)
    a = analyze_source(src.code, str(path))
    locate = src.locate if path.suffix == ".ipynb" else None
    return finish(collect(a, path.resolve().parent, min_confidence, locate), pypi)


def _excluded(rel: str, patterns: list[str]) -> bool:
    """Match a relative path against globs; a bare folder name excludes everything under it."""
    parts = rel.split("/")
    for pat in patterns:
        pat = pat.strip("/")
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, f"{pat}/*") or pat in parts[:-1]:
            return True
    return False


def resolve_project(
    root: Path, min_confidence: str = "medium", pypi: PyPIClient | None = None, exclude: list[str] | None = None
) -> Requirements:
    root = root.resolve()
    names = local_module_names(root)
    parts: list[Requirements] = []
    skipped: list[str] = []
    for f in iter_project_files(root):
        rel = f.relative_to(root).as_posix()
        if _excluded(rel, exclude or []):
            continue
        try:
            src: Source = load_file(f, rel)
            a = analyze_source(src.code, rel)
        except (SyntaxError, UnicodeDecodeError, ValueError) as e:
            skipped.append(f"{rel}: {getattr(e, 'msg', None) or e}")
            continue
        parts.append(collect(a, f.parent, min_confidence, src.locate, names))
    reqs = merge(parts)
    reqs.warnings += [f"skipped {s}" for s in skipped]
    return finish(reqs, pypi)
