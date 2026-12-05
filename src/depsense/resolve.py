"""Turn an :class:`Analysis` into concrete requirements: a Python range and
per-package version ranges, each with the evidence (file line + reason) behind it.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from packaging.version import Version

from .analyzer import Analysis, analyze_source
from .knowledge import IMPORT_TO_PACKAGE, NEW_STDLIB, PYTHON, PYTHON_CAPS, REMOVED_STDLIB, REMOVED_STDLIB_NOTES, RULES
from .pypi import PyPIClient, PyPIError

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
                    f"{label}: needs >={b.lower[0]} (line {b.lower[1].line}: {b.lower[1].reason}) "
                    f"but also <{b.upper[0]} (line {b.upper[1].line}: {b.upper[1].reason})"
                )
        return out


def _is_local(module: str, script_dir: Path | None) -> bool:
    if script_dir is None:
        return False
    return (script_dir / f"{module}.py").exists() or (script_dir / module).is_dir()


def _matches(path: str, rule_path: str) -> bool:
    return path == rule_path or path.startswith(rule_path + ".")


def resolve(
    analysis: Analysis,
    script_dir: Path | None = None,
    min_confidence: str = "medium",
    pypi: PyPIClient | None = None,
) -> Requirements:
    python = Bounds()
    packages: dict[str, Package] = {}
    local: list[str] = []

    for f in analysis.features:
        python.add(Evidence(f">={f.min_python}", f"uses {f.reason}", f.line, "high"))

    for mod, line in sorted(analysis.imports.items(), key=lambda kv: kv[1]):
        if mod in REMOVED_STDLIB:
            note = REMOVED_STDLIB_NOTES.get(mod)
            reason = f"imports `{mod}`, removed from the stdlib in Python {REMOVED_STDLIB[mod]}"
            python.add(Evidence(f"<{REMOVED_STDLIB[mod]}", reason + (f"; {note}" if note else ""), line, "high"))
            continue
        if mod in _STDLIB:
            continue
        if _is_local(mod, script_dir):
            local.append(mod)
            continue
        dist = IMPORT_TO_PACKAGE.get(mod, mod)
        key = normalize(dist)
        if key not in packages:
            packages[key] = Package(dist, mod, line, guessed=mod not in IMPORT_TO_PACKAGE)

    allowed = {"high"} if min_confidence == "high" else {"high", "medium"}
    seen: set[tuple[int, int]] = set()  # (rule index, line) dedupe

    def hit(i: int, rule, line: int) -> None:
        if rule.confidence not in allowed or (i, line) in seen:
            return
        seen.add((i, line))
        ev = Evidence(rule.spec, rule.reason, line, rule.confidence)
        if rule.target == PYTHON:
            python.add(ev)
            return
        pkg = packages.get(normalize(rule.target))
        if pkg is not None:
            pkg.bounds.add(ev)

    for i, rule in enumerate(RULES):
        if rule.kind == "path":
            for path, line in analysis.paths:
                if _matches(path, rule.match):
                    hit(i, rule, line)
        elif rule.kind == "keyword":
            for path, kws, line in analysis.calls:
                if path == rule.match and rule.keyword in kws:
                    hit(i, rule, line)
        else:
            if rule.gate and rule.gate not in analysis.imports:
                continue
            source = analysis.methods if rule.kind == "method" else analysis.attrs
            for name, line in source:
                if name == rule.match:
                    hit(i, rule, line)

    warnings: list[str] = []
    for pkg in packages.values():
        _python_caps(pkg, python, pypi, warnings)

    return Requirements(python, list(packages.values()), local, warnings)


def _python_caps(pkg: Package, python: Bounds, pypi: PyPIClient | None, warnings: list[str]) -> None:
    """A library version also limits Python: old releases have no wheels for new Pythons.

    Prefer live PyPI data; fall back to the curated table when offline or PyPI fails.
    """
    anchor = pkg.bounds.upper[1] if pkg.bounds.upper else None
    line = anchor.line if anchor else pkg.line
    conf = anchor.confidence if anchor else "high"
    if pypi is not None:
        try:
            support = pypi.python_support(pkg.name, pkg.bounds.specifier)
        except PyPIError as e:
            warnings.append(f"{e}; using built-in table")
        else:
            if support.upper:
                python.add(Evidence(f"<{support.upper}", support.upper_reason or "", line, conf))
            if support.lower:
                python.add(Evidence(f">={support.lower}", support.lower_reason or "", pkg.line, conf))
            return
    if pkg.bounds.upper is None:
        return
    for before, py_upper in {normalize(k): v for k, v in PYTHON_CAPS.items()}.get(normalize(pkg.name), []):
        if pkg.bounds.upper[0] <= Version(before):
            reason = f"{pkg.name}{pkg.bounds.specifier} has no wheels for Python {py_upper}+ (built-in table)"
            python.add(Evidence(f"<{py_upper}", reason, line, conf))
            return


def resolve_file(path: Path, min_confidence: str = "medium", pypi: PyPIClient | None = None) -> Requirements:
    source = path.read_text(encoding="utf-8")
    return resolve(analyze_source(source, str(path)), path.resolve().parent, min_confidence, pypi)
