"""depsense command line.

depsense scan script.py         # explain what Python + library versions it needs
depsense pin  script.py         # write a PEP 723 block into the script
depsense run  script.py [args]  # run it with uv in an environment that fits
depsense bench script.py        # time it across Python/library versions, pick the fastest
depsense suggest script.py      # faster libraries/patterns; --verify measures them on your script
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from packaging.version import Version

from . import __version__, bench, suggest
from .analyzer import analyze_source
from .pep723 import has_block, render, write_block
from .pypi import PyPIClient
from .resolve import Bounds, Requirements, resolve_file
from .sources import load_file


def _evidence_lines(b: Bounds, indent: str) -> list[str]:
    grouped: dict[tuple[str, str, str], list[tuple[int, str]]] = defaultdict(list)
    for ev in b.evidence:
        grouped[(ev.spec, ev.reason, ev.confidence)].append((ev.line, ev.where))
    out = []

    def order(item):
        (spec, _, _), locs = item
        return (Version(spec.lstrip(">=<")), min(locs))

    for (spec, reason, conf), locs in sorted(grouped.items(), key=order):
        uniq = sorted(set(locs))
        shown = ", ".join(w or str(n) for n, w in uniq[:5]) + (" ..." if len(uniq) > 5 else "")
        prefix = "" if uniq[0][1] else "line "
        tag = "" if conf == "high" else "  [medium confidence]"
        out.append(f"{indent}{spec:<8} {prefix}{shown}: {reason}{tag}")
    return out


def format_report(path: Path, reqs: Requirements) -> str:
    out = [f"depsense report for {path}", ""]
    out.append(f"Python: {reqs.python.specifier or 'any (no version-specific syntax or stdlib found)'}")
    out += _evidence_lines(reqs.python, "    ")
    out.append("")
    if reqs.packages:
        out.append("Packages:")
        for p in reqs.packages:
            origin = f"needed by {p.via}" if p.via else f"import {p.import_name}, {p.loc}"
            out.append(f"  {p.requirement:<28} ({origin})")
            out += _evidence_lines(p.bounds, "      ")
    else:
        out.append("Packages: none (stdlib only)")
    if reqs.local_modules:
        out += ["", f"Local modules (not installed): {', '.join(reqs.local_modules)}"]
    if reqs.warnings:
        out += ["", "Warnings:"] + [f"  - {w}" for w in reqs.warnings]
    if reqs.conflicts:
        out += ["", "CONFLICTS (no single version satisfies the code):"]
        out += [f"  ! {c}" for c in reqs.conflicts]
    return "\n".join(out)


def to_json(reqs: Requirements) -> dict:
    def ev(b: Bounds):
        return [e.__dict__ for e in b.evidence]

    return {
        "requires_python": reqs.python.specifier or None,
        "python_evidence": ev(reqs.python),
        "packages": [
            {
                "name": p.name,
                "import": p.import_name,
                "requirement": p.requirement,
                "guessed_name": p.guessed,
                "needed_by": p.via or None,
                "evidence": ev(p.bounds),
            }
            for p in reqs.packages
        ],
        "local_modules": reqs.local_modules,
        "conflicts": reqs.conflicts,
        "warnings": reqs.warnings,
    }


def uv_command(script: Path, reqs: Requirements | None, args: list[str]) -> list[str]:
    cmd = ["uv", "run", "--no-project"]
    if reqs is not None:
        if reqs.python.specifier:
            cmd += ["--python", reqs.python.specifier]
        for p in reqs.packages:
            cmd += ["--with", p.requirement]
    return [*cmd, str(script), *args]


def _load(path: Path, min_conf: str, offline: bool = False, exclude: list[str] | None = None) -> Requirements:
    try:
        return resolve_file(path, min_conf, PyPIClient(offline=offline), exclude)
    except SyntaxError as e:
        sys.exit(
            f"depsense: could not parse {path}: {e.msg} (line {e.lineno}).\n"
            f"It may be Python 2 code, or use syntax newer than the Python running depsense "
            f"({sys.version.split()[0]})."
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="depsense", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--version", action="version", version=f"depsense {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("script", type=Path)
        p.add_argument("--high-only", action="store_true", help="ignore medium-confidence (method-name) rules")
        p.add_argument("--offline", action="store_true", help="don't query PyPI; use cached data or the built-in table")
        p.add_argument(
            "--exclude", action="append", default=[], metavar="GLOB", help="folders: skip matching paths (repeatable)"
        )

    s = sub.add_parser("scan", help="report the Python and library versions a script needs")
    common(s)
    s.add_argument("--json", action="store_true")
    p = sub.add_parser("pin", help="write a PEP 723 metadata block into the script")
    common(p)
    p.add_argument("--force", action="store_true", help="overwrite an existing # /// script block")
    p.add_argument("--stdout", action="store_true", help="print the block instead of editing the file")
    r = sub.add_parser("run", help="run the script with uv in a matching environment")
    common(r)
    r.add_argument("--dry-run", action="store_true", help="print the uv command instead of running it")
    r.add_argument("args", nargs="*", help="arguments for the script (put them after --)")
    b = sub.add_parser("bench", help="time the script across Python and library versions")
    common(b)
    b.add_argument(
        "--python", metavar="X.Y,X.Y", help="comma-separated Python versions (default: installed ones that fit)"
    )
    b.add_argument(
        "--try",
        dest="tries",
        action="append",
        default=[],
        metavar="REQ",
        help='extra library variant to try, e.g. --try "numpy==1.26.4" (repeatable)',
    )
    b.add_argument("--repeat", type=int, default=5, help="warm runs per combination (default 5)")
    b.add_argument("--timeout", type=float, default=600, help="seconds per combination (default 600)")
    b.add_argument("--pin", action="store_true", help="write the fastest combination into the script as PEP 723")
    b.add_argument("args", nargs="*", help="arguments for the script (put them after --)")
    g = sub.add_parser("suggest", help="suggest faster libraries and patterns")
    common(g)
    g.add_argument("--verify", action="store_true", help="benchmark each drop-in swap against the original")
    g.add_argument("--python", metavar="X.Y", help="Python to verify on (default: newest installed that fits)")
    g.add_argument("--repeat", type=int, default=5, help="warm runs per variant (default 5)")
    g.add_argument("--timeout", type=float, default=600, help="seconds per variant (default 600)")
    g.add_argument("args", nargs="*", help="arguments for the script (put them after --)")

    ns = ap.parse_args(argv)
    path: Path = ns.script
    if not path.exists():
        ap.error(f"no such file or folder: {path}")
    is_script = path.is_file() and path.suffix != ".ipynb"
    if ns.cmd in ("bench",) and not is_script:
        ap.error("bench works on a single .py script")
    if ns.cmd == "run" and path.is_dir():
        ap.error("run takes a script or a notebook, not a folder")
    min_conf = "high" if ns.high_only else "medium"

    if ns.cmd == "scan":
        reqs = _load(path, min_conf, ns.offline, ns.exclude)
        print(json.dumps(to_json(reqs), indent=2) if ns.json else format_report(path, reqs))
        return 1 if reqs.conflicts else 0

    if ns.cmd == "pin":
        reqs = _load(path, min_conf, ns.offline, ns.exclude)
        if reqs.conflicts:
            print(format_report(path, reqs), file=sys.stderr)
            return 1
        if not is_script:
            return _pin_requirements(ns, path, reqs)
        block = render(reqs)
        if ns.stdout:
            print(block, end="")
            return 0
        source = path.read_text(encoding="utf-8")
        if has_block(source) and not ns.force:
            print(f"depsense: {path} already has a `# /// script` block; use --force to replace it.", file=sys.stderr)
            return 1
        path.write_text(write_block(source, block), encoding="utf-8")
        print(f"Wrote metadata to {path}:\n{block}", end="")
        return 0

    if ns.cmd == "bench":
        return _bench(ns, path, min_conf)
    if ns.cmd == "suggest":
        return _suggest(ns, path, min_conf)

    # run
    if path.suffix == ".ipynb":
        return _run_notebook(ns, path, min_conf)
    source = path.read_text(encoding="utf-8")
    if has_block(source):
        reqs = None  # the script already declares its needs; let uv read them
    else:
        reqs = _load(path, min_conf, ns.offline, ns.exclude)
        if reqs.conflicts:
            print(format_report(path, reqs), file=sys.stderr)
            return 1
    args = ns.args[1:] if ns.args[:1] == ["--"] else ns.args
    cmd = uv_command(path, reqs, args)
    if ns.dry_run:
        print(" ".join(f'"{c}"' if any(ch in c for ch in " <>,") else c for c in cmd))
        return 0
    if shutil.which("uv") is None:
        sys.exit("depsense: `uv` is not installed. See https://docs.astral.sh/uv/getting-started/installation/")
    print("depsense: " + " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd).returncode


def _bench(ns: argparse.Namespace, path: Path, min_conf: str) -> int:
    if shutil.which("uv") is None:
        sys.exit("depsense: `uv` is not installed. See https://docs.astral.sh/uv/getting-started/installation/")
    reqs = _load(path, min_conf, ns.offline, ns.exclude)
    if reqs.conflicts and not ns.tries:
        print(format_report(path, reqs), file=sys.stderr)
        return 1
    pythons = (
        [v.strip() for v in ns.python.split(",") if v.strip()]
        if ns.python
        else bench.candidate_pythons(reqs, bench.installed_pythons())
    )
    if not pythons:
        print(
            f"depsense: no installed Python fits {reqs.python.specifier!r}; pass --python X.Y to download one.",
            file=sys.stderr,
        )
        return 1
    combos, skipped = bench.split_installable(
        bench.build_matrix(reqs, pythons, ns.tries), PyPIClient(offline=ns.offline)
    )
    args = ns.args[1:] if ns.args[:1] == ["--"] else ns.args
    print(f"depsense: {len(combos)} combination(s), {ns.repeat} warm run(s) each", file=sys.stderr)

    def progress(c: bench.Combo) -> None:
        print(f"  running python {c.python} / {c.label} ...", file=sys.stderr, flush=True)

    results = bench.run_bench(path, combos, ns.repeat, args, ns.timeout, progress=progress) + skipped
    print(bench.format_results(results))
    best = bench.ranked(results)
    if ns.pin and best:
        block = bench.winner_block(best[0])
        path.write_text(write_block(path.read_text(encoding="utf-8"), block), encoding="utf-8")
        print(f"\nPinned the fastest combination into {path}:\n{block}", end="")
    return 0 if best else 1


def format_suggestions(path: Path, items: list[suggest.Suggestion]) -> str:
    if not items:
        return f"No suggestions for {path}: nothing matched the known patterns."
    out = [f"depsense suggestions for {path}", ""]
    for i, s in enumerate(items, 1):
        tag = ", verifiable" if s.verifiable else ""
        where = ", ".join(str(n) for n in s.lines[:6]) + (" ..." if len(s.lines) > 6 else "")
        out.append(f"{i}. {s.title}  [{s.effort}{tag}]  line {where}")
        out.append(f"   {s.detail}")
        if s.packages:
            out.append(f"   needs: {', '.join(s.packages)}")
        if s.caveat:
            out.append(f"   note: {s.caveat}")
        out.append("")
    return "\n".join(out).rstrip()


def format_verified(base: bench.Result, verified: list[suggest.Verified], repeat: int) -> str:
    if not base.ok:
        return f"Couldn't run the original script: {base.error}"
    out = [
        f"Verified on Python {base.python_full}, median of {repeat} warm runs:",
        f"  {'original':<20} {bench._fmt(base.warm):>10}",
    ]
    for v in verified:
        name = v.suggestion.id
        if v.speedup is None:
            why = v.result.error if v.result else "could not build the rewritten copy"
            out.append(f"  {name:<20} {'-':>10}   {why}")
            continue
        assert v.result is not None
        if abs(v.speedup - 1) < bench.NOISE:
            verdict = "no real difference"
        elif v.speedup > 1:
            verdict = f"{v.speedup:.2f}x faster"
        else:
            verdict = f"{1 / v.speedup:.2f}x SLOWER"
        same = "same output" if v.same_output else "OUTPUT DIFFERS, check before switching"
        out.append(f"  {name:<20} {bench._fmt(v.result.warm):>10}   {verdict}, {same}")
    return "\n".join(out)


def requirements_txt(reqs: Requirements, source: Path) -> str:
    lines = [f"# Generated by depsense from {source.name}"]
    if reqs.python.specifier:
        lines.append(f"# requires-python: {reqs.python.specifier}")
    lines += [p.requirement for p in reqs.packages]
    return "\n".join(lines) + "\n"


def _pin_requirements(ns: argparse.Namespace, path: Path, reqs: Requirements) -> int:
    text = requirements_txt(reqs, path)
    if ns.stdout:
        print(text, end="")
        return 0
    target = (path if path.is_dir() else path.parent) / "requirements.txt"
    if target.exists() and not ns.force:
        print(f"depsense: {target} already exists; use --force to replace it.", file=sys.stderr)
        return 1
    target.write_text(text, encoding="utf-8")
    print(f"Wrote {target}:\n{text}", end="")
    if reqs.python.specifier:
        print(f"(Python {reqs.python.specifier}: requirements.txt can't enforce this; set it in pyproject.toml.)")
    return 0


def notebook_command(path: Path, reqs: Requirements) -> list[str]:
    cmd = ["uv", "run", "--no-project"]
    if reqs.python.specifier:
        cmd += ["--python", reqs.python.specifier]
    for p in reqs.packages:
        cmd += ["--with", p.requirement]
    return [*cmd, "--with", "jupyterlab", "jupyter", "lab", str(path)]


def _run_notebook(ns: argparse.Namespace, path: Path, min_conf: str) -> int:
    reqs = _load(path, min_conf, ns.offline, ns.exclude)
    if reqs.conflicts:
        print(format_report(path, reqs), file=sys.stderr)
        return 1
    cmd = notebook_command(path, reqs)
    if ns.dry_run:
        print(" ".join(f'"{c}"' if any(ch in c for ch in " <>,") else c for c in cmd))
        return 0
    if shutil.which("uv") is None:
        sys.exit("depsense: `uv` is not installed. See https://docs.astral.sh/uv/getting-started/installation/")
    print("depsense: " + " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd).returncode


def _suggest(ns: argparse.Namespace, path: Path, min_conf: str) -> int:
    if path.is_dir():
        sys.exit("depsense: suggest works on a script or a notebook, not a folder (yet).")
    src = load_file(path)
    try:
        analysis = analyze_source(src.code, str(path))
    except SyntaxError as e:
        sys.exit(f"depsense: could not parse {path}: {e.msg} (line {e.lineno}).")
    items = suggest.find_suggestions(analysis)
    if path.suffix == ".ipynb":
        for s in items:
            s.rewrite = None  # verifying needs a runnable script
    print(format_suggestions(path, items))
    verifiable = [s for s in items if s.verifiable]
    if not ns.verify:
        if verifiable:
            print(f"\nRun with --verify to measure the {len(verifiable)} verifiable one(s) on this script.")
        return 0
    if not verifiable:
        print("\nNothing here can be swapped automatically, so there's nothing to verify.")
        return 0
    if shutil.which("uv") is None:
        sys.exit("depsense: `uv` is not installed. See https://docs.astral.sh/uv/getting-started/installation/")
    reqs = _load(path, min_conf, ns.offline, ns.exclude)
    if reqs.conflicts:
        print(format_report(path, reqs), file=sys.stderr)
        return 1
    python = ns.python
    if not python:
        fits = bench.candidate_pythons(reqs, bench.installed_pythons())
        if not fits:
            print(f"depsense: no installed Python fits {reqs.python.specifier!r}; pass --python X.Y.", file=sys.stderr)
            return 1
        python = fits[-1]
    args = ns.args[1:] if ns.args[:1] == ["--"] else ns.args
    print(f"\nVerifying {len(verifiable)} swap(s) on Python {python} ...", file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(prefix="depsense-suggest-") as tmp:
        base, verified = suggest.verify(
            path, reqs, verifiable, python, Path(tmp), ns.repeat, args, ns.timeout, PyPIClient(offline=ns.offline)
        )
    print()
    print(format_verified(base, verified, ns.repeat))
    return 0 if base.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
