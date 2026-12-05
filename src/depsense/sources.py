"""Turn the things people point depsense at into Python source it can analyze:
single scripts, Jupyter notebooks, and whole project folders.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    "node_modules",
    "__pycache__",
    "build",
    "dist",
    "site-packages",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".ipynb_checkpoints",
}


@dataclass
class Source:
    path: Path
    code: str
    locate: Callable[[int], str]  # source line -> human location ("cell 3, line 2", "pkg/x.py:12")


def _magic(line: str) -> bool:
    s = line.lstrip()
    return s.startswith(("%", "!")) or (s.endswith("?") and not s.startswith("#"))


def load_notebook(path: Path, label: str | None = None) -> Source:
    """Join a notebook's code cells. IPython magics and shell lines become blank lines so
    line numbers still map back to (cell, line)."""
    nb = json.loads(path.read_text(encoding="utf-8"))
    lines: list[str] = []
    where: list[tuple[int, int]] = []
    cell_no = 0
    for cell in nb.get("cells", []):
        if cell.get("cell_type") != "code":
            continue
        cell_no += 1
        src = cell.get("source", "")
        text = "".join(src) if isinstance(src, list) else src
        cell_lines = text.splitlines()
        whole_magic = bool(cell_lines) and cell_lines[0].lstrip().startswith("%%")
        for i, line in enumerate(cell_lines, 1):
            lines.append("" if whole_magic or _magic(line) else line)
            where.append((cell_no, i))
        lines.append("")  # keep cells separate
        where.append((cell_no, len(cell_lines) + 1))
    name = label or path.name

    def locate(line: int) -> str:
        if 1 <= line <= len(where):
            cell, ln = where[line - 1]
            return f"{name} cell {cell}, line {ln}"
        return f"{name} line {line}"

    return Source(path, "\n".join(lines) + "\n", locate)


def load_file(path: Path, label: str | None = None) -> Source:
    if path.suffix == ".ipynb":
        return load_notebook(path, label)
    name = label

    def locate(line: int) -> str:
        return f"{name}:{line}" if name else f"line {line}"

    return Source(path, path.read_text(encoding="utf-8"), locate)


def iter_project_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(filenames):
            if f.endswith((".py", ".ipynb")):
                yield Path(dirpath) / f


def local_module_names(root: Path) -> set[str]:
    """Top-level names a project can import from itself (flat layout and src/ layout)."""
    names: set[str] = set()
    for base in (root, root / "src"):
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.name.startswith(".") or entry.name in SKIP_DIRS:
                continue
            if entry.is_file() and entry.suffix == ".py":
                names.add(entry.stem)
            elif entry.is_dir() and any(entry.glob("*.py")):
                names.add(entry.name)
    # Every directory holding Python files can be a sys.path root for scripts run from it.
    for f in iter_project_files(root):
        if f.suffix == ".py":
            names.add(f.stem)
    return names
