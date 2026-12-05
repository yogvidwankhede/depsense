"""Measure how often depsense picks an environment where a script's library APIs exist.

    uv run python tools/evaluate.py CORPUS_DIR [--baseline-python 3.12] [--out report.md]

CORPUS_DIR holds one folder per source, e.g. ``sklearn-0.22.2/`` with example
scripts written against that release. For every script we compare:

* depsense: the Python + versions ``depsense scan`` picks
* baseline: latest versions on --baseline-python (what plain ``pip install`` does)

A script "passes" in an environment if the environment builds and every
third-party API path the script references (``sklearn.datasets.load_boston``)
exists there. Scripts are never executed: tools/check_paths.py only imports
modules and looks up attributes.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from packaging.specifiers import SpecifierSet  # noqa: E402

from depsense.analyzer import analyze_source  # noqa: E402
from depsense.pypi import PyPIClient  # noqa: E402
from depsense.resolve import resolve_file  # noqa: E402

CHECKER = ROOT / "tools" / "check_paths.py"
PYTHONS = ["3.15", "3.14", "3.13", "3.12", "3.11", "3.10", "3.9", "3.8"]


def env_check(python: str, requirements: list[str], todo: dict[str, list[str]]) -> dict[str, list[str]] | str:
    cmd = ["uv", "run", "--no-project", "--isolated", "--managed-python", "--quiet", "--python", python]
    for r in requirements:
        cmd += ["--with", r]
    cmd += ["python", str(CHECKER)]
    try:
        p = subprocess.run(cmd, input=json.dumps(todo), capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return "timeout"
    if p.returncode != 0:
        tail = (p.stderr.strip().splitlines() or ["?"])[-1]
        return f"env failed: {tail[:200]}"
    return json.loads(p.stdout.strip().splitlines()[-1])


def pick_python(spec: str) -> str | None:
    s = SpecifierSet(spec)
    for v in PYTHONS:
        if f"{v}.0" in s or f"{v}.99" in s:
            return v
    return None


def third_party_paths(code: str, packages: set[str]) -> list[str]:
    a = analyze_source(code)
    return sorted({p for p, _ in a.paths if p.split(".")[0] in packages})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus", type=Path)
    ap.add_argument("--baseline-python", default="3.12")
    ap.add_argument("--out", type=Path)
    ns = ap.parse_args()
    client = PyPIClient()

    scripts: list[dict] = []
    for f in sorted(ns.corpus.rglob("*.py")):
        source = f.relative_to(ns.corpus).parts[0]
        try:
            code = f.read_text(encoding="utf-8")
            reqs = resolve_file(f, pypi=client)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue
        imports = {p.import_name for p in reqs.packages}
        paths = third_party_paths(code, imports)
        if not paths or reqs.local_modules:
            continue  # nothing to check, or depends on sibling helper files
        scripts.append(
            {
                "id": f.relative_to(ns.corpus).as_posix(),
                "source": source,
                "paths": paths,
                "python": reqs.python.specifier,
                "reqs": sorted(p.requirement for p in reqs.packages),
                "names": sorted(p.name for p in reqs.packages),
                "conflict": bool(reqs.conflicts),
                "pinned": any(p.bounds.specifier for p in reqs.packages) or bool(reqs.python.specifier),
            }
        )
    print(f"{len(scripts)} scripts with third-party API references", file=sys.stderr)

    results: dict[str, dict[str, object]] = defaultdict(dict)

    def run_groups(mode: str) -> None:
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for s in scripts:
            if mode == "depsense":
                if s["conflict"]:
                    results[s["id"]][mode] = "conflict"
                    continue
                py = pick_python(s["python"])
                if py is None:
                    results[s["id"]][mode] = "no python"
                    continue
                groups[(py, tuple(s["reqs"]))].append(s)
            else:
                groups[(ns.baseline_python, tuple(s["names"]))].append(s)
        for i, ((py, reqs), members) in enumerate(groups.items(), 1):
            print(f"  [{mode} {i}/{len(groups)}] py{py} {' '.join(reqs)} ({len(members)} scripts)", file=sys.stderr)
            out = env_check(py, list(reqs), {m["id"]: m["paths"] for m in members})
            for m in members:
                results[m["id"]][mode] = out if isinstance(out, str) else out[m["id"]]

    run_groups("depsense")
    run_groups("baseline")

    by_source: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    lines = []
    for s in scripts:
        r = results[s["id"]]
        row = by_source[s["source"]]
        row["scripts"] += 1
        row["pinned"] += s["pinned"]
        for mode in ("depsense", "baseline"):
            v = r.get(mode)
            if isinstance(v, list) and not v:
                row[f"{mode}_pass"] += 1
            elif isinstance(v, str) and v.startswith("env failed"):
                row[f"{mode}_envfail"] += 1
        if r.get("baseline") != r.get("depsense"):
            lines.append(f"| `{s['id']}` | {_fmt(r.get('baseline'))} | {_fmt(r.get('depsense'))} |")

    report = ["# depsense accuracy on versioned example code", ""]
    report.append(
        f"Baseline = latest versions on Python {ns.baseline_python}. "
        "Pass = the environment builds and every referenced library API exists."
    )
    report += [
        "",
        "| source | scripts | depsense pinned something | baseline pass | depsense pass |",
        "|---|---|---|---|---|",
    ]
    tot = defaultdict(int)
    for src, row in sorted(by_source.items()):
        for k, v in row.items():
            tot[k] += v
        report.append(_row(src, row))
    report.append(_row("**total**", tot))
    report += ["", "## Scripts where the two differ", "", "| script | baseline | depsense |", "|---|---|---|", *lines]
    text = "\n".join(report) + "\n"
    if ns.out:
        ns.out.write_text(text)
    print(text)


def _pct(a: int, b: int) -> str:
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "-"


def _row(src: str, r: dict[str, int]) -> str:
    n = r["scripts"]
    return f"| {src} | {n} | {_pct(r['pinned'], n)} | {_pct(r['baseline_pass'], n)} | {_pct(r['depsense_pass'], n)} |"


def _fmt(v: object) -> str:
    if v is None:
        return "-"
    if isinstance(v, list):
        return "pass" if not v else "missing " + ", ".join(f"`{p}`" for p in v[:3]) + (" ..." if len(v) > 3 else "")
    return str(v)


if __name__ == "__main__":
    main()
