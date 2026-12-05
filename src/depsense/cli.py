"""depsense command line.

    depsense scan script.py         # explain what Python + library versions it needs
    depsense pin  script.py         # write a PEP 723 block into the script
    depsense run  script.py [args]  # run it with uv in an environment that fits
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from packaging.version import Version

from . import __version__
from .pep723 import has_block, render, write_block
from .resolve import Bounds, Requirements, resolve_file


def _evidence_lines(b: Bounds, indent: str) -> list[str]:
    grouped: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for ev in b.evidence:
        grouped[(ev.spec, ev.reason, ev.confidence)].append(ev.line)
    out = []
    def order(item):
        (spec, _, _), lines = item
        return (Version(spec.lstrip(">=<")), min(lines))

    for (spec, reason, conf), lines in sorted(grouped.items(), key=order):
        where = ", ".join(str(n) for n in sorted(set(lines))[:5]) + (" ..." if len(set(lines)) > 5 else "")
        tag = "" if conf == "high" else "  [medium confidence]"
        out.append(f"{indent}{spec:<8} line {where}: {reason}{tag}")
    return out


def format_report(path: Path, reqs: Requirements) -> str:
    out = [f"depsense report for {path}", ""]
    out.append(f"Python: {reqs.python.specifier or 'any (no version-specific syntax or stdlib found)'}")
    out += _evidence_lines(reqs.python, "    ")
    out.append("")
    if reqs.packages:
        out.append("Packages:")
        for p in reqs.packages:
            out.append(f"  {p.requirement:<28} (import {p.import_name}, line {p.line})")
            out += _evidence_lines(p.bounds, "      ")
    else:
        out.append("Packages: none (stdlib only)")
    if reqs.local_modules:
        out += ["", f"Local modules (not installed): {', '.join(reqs.local_modules)}"]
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
            {"name": p.name, "import": p.import_name, "requirement": p.requirement, "guessed_name": p.guessed,
             "evidence": ev(p.bounds)}
            for p in reqs.packages
        ],
        "local_modules": reqs.local_modules,
        "conflicts": reqs.conflicts,
    }


def uv_command(script: Path, reqs: Requirements | None, args: list[str]) -> list[str]:
    cmd = ["uv", "run", "--no-project"]
    if reqs is not None:
        if reqs.python.specifier:
            cmd += ["--python", reqs.python.specifier]
        for p in reqs.packages:
            cmd += ["--with", p.requirement]
    return [*cmd, str(script), *args]


def _load(path: Path, min_conf: str) -> Requirements:
    try:
        return resolve_file(path, min_conf)
    except SyntaxError as e:
        sys.exit(
            f"depsense: could not parse {path}: {e.msg} (line {e.lineno}).\n"
            f"It may be Python 2 code, or use syntax newer than the Python running depsense "
            f"({sys.version.split()[0]})."
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="depsense", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"depsense {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("script", type=Path)
        p.add_argument("--high-only", action="store_true", help="ignore medium-confidence (method-name) rules")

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
    r.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to the script")

    ns = ap.parse_args(argv)
    path: Path = ns.script
    if not path.is_file():
        ap.error(f"no such file: {path}")
    min_conf = "high" if ns.high_only else "medium"

    if ns.cmd == "scan":
        reqs = _load(path, min_conf)
        print(json.dumps(to_json(reqs), indent=2) if ns.json else format_report(path, reqs))
        return 1 if reqs.conflicts else 0

    if ns.cmd == "pin":
        reqs = _load(path, min_conf)
        if reqs.conflicts:
            print(format_report(path, reqs), file=sys.stderr)
            return 1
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

    # run
    source = path.read_text(encoding="utf-8")
    if has_block(source):
        reqs = None  # the script already declares its needs; let uv read them
    else:
        reqs = _load(path, min_conf)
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


if __name__ == "__main__":
    raise SystemExit(main())
