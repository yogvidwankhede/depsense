"""Read and write PEP 723 inline script metadata blocks (``# /// script``)."""

from __future__ import annotations

import re

from .resolve import Requirements

# Reference regex from PEP 723.
BLOCK_RE = re.compile(r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$")
_CODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=]")


def has_block(source: str) -> bool:
    return any(m.group("type") == "script" for m in BLOCK_RE.finditer(source))


def render(reqs: Requirements) -> str:
    lines = ["# /// script"]
    if reqs.python.specifier:
        lines.append(f'# requires-python = "{reqs.python.specifier}"')
    if reqs.packages:
        lines.append("# dependencies = [")
        lines += [f'#     "{p.requirement}",' for p in reqs.packages]
        lines.append("# ]")
    else:
        lines.append("# dependencies = []")
    lines.append("# ///")
    return "\n".join(lines) + "\n"


def write_block(source: str, block: str) -> str:
    """Replace an existing ``script`` block, or insert one after any shebang/encoding lines."""
    for m in BLOCK_RE.finditer(source):
        if m.group("type") == "script":
            return source[: m.start()] + block.rstrip("\n") + source[m.end() :]
    lines = source.splitlines(keepends=True)
    idx = 0
    if lines and lines[0].startswith("#!"):
        idx = 1
    if idx < len(lines) and _CODING_RE.match(lines[idx]):
        idx += 1
    return "".join(lines[:idx]) + block + "\n" + "".join(lines[idx:])
