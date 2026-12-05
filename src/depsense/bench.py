"""Time a script across Python versions and library versions, and pick the fastest.

Each combination runs in its own uv environment. A small timer script runs the
target with ``runpy`` several times in one process: the first run is "cold"
(imports, caches), the rest are "warm" and give the median we rank by.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from .pypi import PyPIClient, PyPIError
from .resolve import Requirements, normalize

MARKER = "DEPSENSE_RESULT "
NOISE = 0.05  # differences under 5% are reported as noise

# Runs inside the target environment, so it must work on old Pythons too (no new syntax).
TIMER_SOURCE = r"""
import contextlib, hashlib, io, json, os, runpy, sys, time
target, repeat, pkgs = sys.argv[1], int(sys.argv[2]), [p for p in sys.argv[3].split(",") if p]
sys.argv = [target] + sys.argv[4:]
sys.path.insert(0, os.path.dirname(os.path.abspath(target)))
times = []
first = io.StringIO()
with open(os.devnull, "w") as sink:
    for i in range(repeat + 1):
        start = time.perf_counter()
        try:
            with contextlib.redirect_stdout(first if i == 0 else sink):
                runpy.run_path(target, run_name="__main__")
        except SystemExit as e:
            if e.code not in (None, 0):
                raise
        times.append(time.perf_counter() - start)
output_hash = hashlib.sha256(first.getvalue().encode()).hexdigest()[:16]
versions = {}
try:
    from importlib.metadata import version
    for p in pkgs:
        try:
            versions[p] = version(p)
        except Exception:
            versions[p] = "?"
except ImportError:
    pass
print("DEPSENSE_RESULT " + json.dumps({"python": sys.version.split()[0], "times": times, "versions": versions,
                                       "output": output_hash}))
"""


@dataclass
class Combo:
    python: str  # "3.12"
    requirements: list[str]
    label: str  # short description of what's varied
    script: Path | None = None  # run this file instead of the default script (rewritten variants)


@dataclass
class Result:
    combo: Combo
    ok: bool
    python_full: str = ""
    cold: float = 0.0
    warm: float = 0.0
    versions: dict[str, str] = field(default_factory=dict)
    error: str = ""
    output_hash: str = ""  # hash of the first run's stdout, to check a swap didn't change behavior


def installed_pythons() -> list[str]:
    """CPython minor versions uv can use without downloading, e.g. ["3.11", "3.12"]."""
    out = subprocess.run(
        ["uv", "python", "list", "--only-installed", "--output-format", "json"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    minors = {
        f"{p['version_parts']['major']}.{p['version_parts']['minor']}"
        for p in json.loads(out)
        if p.get("implementation") == "cpython" and p.get("variant", "default") == "default"
    }
    return sorted(minors, key=Version)


def candidate_pythons(reqs: Requirements, available: list[str]) -> list[str]:
    spec = SpecifierSet(reqs.python.specifier)
    # "3.12" satisfies "<3.13" and ">=3.12"; check the .0 and a high patch to be fair to both ends.
    return [v for v in available if f"{v}.0" in spec or f"{v}.99" in spec]


def build_matrix(reqs: Requirements, pythons: list[str], tries: list[str]) -> list[Combo]:
    base = [p.requirement for p in reqs.packages]
    variants: list[tuple[str, list[str]]] = [("detected", base)]
    for t in tries:
        name = normalize(Requirement(t).name)
        swapped = [r for r in base if normalize(Requirement(r).name) != name] + [t]
        variants.append((t, swapped))
    return [Combo(py, req, label) for py in pythons for label, req in variants]


def split_installable(combos: list[Combo], client: PyPIClient | None) -> tuple[list[Combo], list[Result]]:
    """Skip combinations PyPI says can't install from wheels (they'd fail slowly in a source build)."""
    if client is None:
        return combos, []
    ok, skipped = [], []
    for c in combos:
        reason = ""
        for r in c.requirements:
            req = Requirement(r)
            try:
                sup = client.python_support(req.name, str(req.specifier))
            except PyPIError:
                continue
            py = Version(c.python)
            if sup.upper and py >= Version(sup.upper):
                reason = f"skipped: {req.name}{req.specifier} has no wheels for Python {c.python}"
            elif sup.lower and py < Version(sup.lower):
                reason = f"skipped: {req.name}{req.specifier} needs Python >={sup.lower}"
            if reason:
                break
        if reason:
            skipped.append(Result(c, False, error=reason))
        else:
            ok.append(c)
    return ok, skipped


def uv_bench_command(combo: Combo, timer: Path, script: Path, repeat: int, args: list[str]) -> list[str]:
    cmd = ["uv", "run", "--no-project", "--quiet", "--python", combo.python]
    for r in combo.requirements:
        cmd += ["--with", r]
    names = ",".join(Requirement(r).name for r in combo.requirements)
    return [*cmd, "python", str(timer), str(script), str(repeat), names, *args]


def parse_output(combo: Combo, returncode: int, stdout: str, stderr: str) -> Result:
    for line in reversed(stdout.splitlines()):
        if line.startswith(MARKER):
            data = json.loads(line[len(MARKER) :])
            times = data["times"]
            warm = statistics.median(times[1:]) if len(times) > 1 else times[0]
            return Result(
                combo,
                True,
                data["python"],
                times[0],
                warm,
                data.get("versions", {}),
                output_hash=data.get("output", ""),
            )
    tail = (stderr.strip().splitlines() or ["(no output)"])[-3:]
    return Result(combo, False, error=f"exit {returncode}: " + " | ".join(tail))


Runner = Callable[[list[str], float], tuple[int, str, str]]


def _subprocess_runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:.0f}s"


def run_bench(
    script: Path,
    combos: list[Combo],
    repeat: int = 5,
    args: list[str] | None = None,
    timeout: float = 600,
    runner: Runner = _subprocess_runner,
    progress: Callable[[Combo], None] | None = None,
) -> list[Result]:
    results = []
    with tempfile.TemporaryDirectory(prefix="depsense-") as tmp:
        timer = Path(tmp) / "depsense_timer.py"
        timer.write_text(TIMER_SOURCE)
        for combo in combos:
            if progress:
                progress(combo)
            target = (combo.script or script).resolve()
            cmd = uv_bench_command(combo, timer, target, repeat, args or [])
            results.append(parse_output(combo, *runner(cmd, timeout)))
    return results


def ranked(results: list[Result]) -> list[Result]:
    return sorted([r for r in results if r.ok], key=lambda r: r.warm)


def format_results(results: list[Result]) -> str:
    good = ranked(results)
    out = []
    if good:
        fastest = good[0].warm
        out.append(
            f"{'#':>2}  {'python':<9} {'variant':<22} {'warm (median)':>14} {'cold':>9} {'vs best':>8}  packages"
        )
        for i, r in enumerate(good, 1):
            pk = ", ".join(f"{k}=={v}" for k, v in r.versions.items()) or "-"
            out.append(
                f"{i:>2}  {r.python_full:<9} {r.combo.label[:22]:<22} {_fmt(r.warm):>14} {_fmt(r.cold):>9} "
                f"{'x' + format(r.warm / fastest, '.2f'):>8}  {pk}"
            )
    for r in results:
        if not r.ok:
            status = "SKIPPED" if r.error.startswith("skipped") else "FAILED "
            out.append(f" -  python {r.combo.python:<6} {r.combo.label[:22]:<22} {status} {r.error}")
    if len(good) >= 2:
        best, second = good[0], good[1]
        gap = second.warm / best.warm - 1
        out.append("")
        if gap < NOISE:
            out.append(f"Top results are within {gap:.0%} of each other: that's noise, pick whichever you like.")
        else:
            slowest = good[-1]
            out.append(
                f"Fastest: Python {best.python_full} ({best.combo.label}), "
                f"{slowest.warm / best.warm:.2f}x faster than the slowest combination."
            )
    elif not good:
        out.append("No combination ran successfully.")
    return "\n".join(out)


def winner_block(best: Result) -> str:
    """PEP 723 block pinning the winning combination exactly."""
    lines = ["# /// script", f'# requires-python = "=={best.combo.python}.*"']
    if best.versions:
        lines.append("# dependencies = [")
        lines += [f'#     "{k}=={v}",' for k, v in best.versions.items()]
        lines.append("# ]")
    else:
        lines.append("# dependencies = []")
    lines.append("# ///")
    return "\n".join(lines) + "\n"


def _fmt(seconds: float) -> str:
    if seconds < 1e-3:
        return f"{seconds * 1e6:.0f} us"
    if seconds < 1:
        return f"{seconds * 1e3:.1f} ms"
    return f"{seconds:.2f} s"
