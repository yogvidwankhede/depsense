"""Spot code that has a known faster alternative, and (where the swap is
mechanical) build a rewritten copy so ``bench`` can prove the speedup.

Two kinds of suggestion:

* **verifiable**: a drop-in swap we can apply automatically to a temp copy
  (json -> orjson, asyncio.run -> uvloop.run, read_csv -> pyarrow engine).
* **manual**: a pattern worth changing by hand (iterrows, requests in a loop, ...).

The user's file is never modified.
"""

from __future__ import annotations

import ast
import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import Requirement

from . import bench
from .analyzer import Analysis, analyze_source
from .bench import Result
from .pypi import PyPIClient
from .resolve import Requirements, normalize

# read_csv options the pyarrow engine doesn't support.
_PYARROW_UNSUPPORTED = {
    "chunksize",
    "iterator",
    "nrows",
    "skipfooter",
    "low_memory",
    "converters",
    "memory_map",
    "float_precision",
    "thousands",
    "comment",
    "dialect",
    "quoting",
    "lineterminator",
    "skip_blank_lines",
}

JSON_SHIM_NAME = "_depsense_json_shim"
# orjson behind the json module's API, for benchmarking only.
JSON_SHIM_SOURCE = """
import json as _json
import orjson as _orjson

JSONDecodeError = _json.JSONDecodeError


def dumps(obj, *, indent=None, sort_keys=False, default=None, **kw):
    if kw or indent not in (None, 2):
        return _json.dumps(obj, indent=indent, sort_keys=sort_keys, default=default, **kw)
    option = 0
    if indent == 2:
        option |= _orjson.OPT_INDENT_2
    if sort_keys:
        option |= _orjson.OPT_SORT_KEYS
    return _orjson.dumps(obj, default=default, option=option).decode()


def loads(s, **kw):
    return _json.loads(s, **kw) if kw else _orjson.loads(s)


def dump(obj, fp, **kw):
    fp.write(dumps(obj, **kw))


def load(fp, **kw):
    return loads(fp.read(), **kw)


def __getattr__(name):
    return getattr(_json, name)
"""


@dataclass
class Suggestion:
    id: str
    title: str
    lines: list[int]
    detail: str
    effort: str  # "drop-in" | "small edit" | "rewrite"
    packages: list[str] = field(default_factory=list)  # extra requirements the swap needs
    caveat: str = ""
    # Builds the rewritten module (and any helper files) for verification; None = manual only.
    rewrite: Callable[[ast.Module, Analysis], tuple[ast.Module, dict[str, str]]] | None = None

    @property
    def verifiable(self) -> bool:
        return self.rewrite is not None


def _calls_to(a: Analysis, *paths: str) -> list[int]:
    return sorted({line for p, _, line in a.calls if p in paths})


def _resolved(node: ast.AST, aliases: dict[str, str]) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in aliases:
        return ".".join([aliases[node.id], *reversed(parts)])
    return None


def _insert_top(tree: ast.Module, stmts: list[ast.stmt]) -> None:
    """Insert after the docstring and any ``from __future__`` imports."""
    i = 0
    body = tree.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(getattr(body[0], "value", None), ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        i = 1
    while i < len(body) and isinstance(body[i], ast.ImportFrom) and body[i].module == "__future__":
        i += 1
    tree.body[i:i] = stmts


# ---------------- rewrites ----------------


def _rewrite_json(tree: ast.Module, a: Analysis) -> tuple[ast.Module, dict[str, str]]:
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                if al.name == "json":
                    al.asname = al.asname or "json"
                    al.name = JSON_SHIM_NAME
        elif isinstance(node, ast.ImportFrom) and node.module == "json" and not node.level:
            node.module = JSON_SHIM_NAME
    return tree, {f"{JSON_SHIM_NAME}.py": JSON_SHIM_SOURCE}


def _rewrite_uvloop(tree: ast.Module, a: Analysis) -> tuple[ast.Module, dict[str, str]]:
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _resolved(node.func, a.aliases) == "asyncio.run":
            node.func = ast.Attribute(value=ast.Name("uvloop", ast.Load()), attr="run", ctx=ast.Load())
    _insert_top(tree, [ast.Import(names=[ast.alias("uvloop")])])
    return tree, {}


def _rewrite_read_csv(tree: ast.Module, a: Analysis) -> tuple[ast.Module, dict[str, str]]:
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and _resolved(node.func, a.aliases) == "pandas.read_csv"
            and not any(k.arg == "engine" for k in node.keywords)
        ):
            node.keywords.append(ast.keyword("engine", ast.Constant("pyarrow")))
    return tree, {}


# ---------------- detection ----------------


def find_suggestions(a: Analysis) -> list[Suggestion]:
    out: list[Suggestion] = []

    lines = _calls_to(a, "json.dumps", "json.loads", "json.dump", "json.load")
    if lines:
        out.append(
            Suggestion(
                "json-orjson",
                "Use orjson instead of json",
                lines,
                "orjson is a Rust JSON library. It is usually several times faster than the stdlib "
                "json module for both encoding and decoding, especially on large payloads.",
                "small edit",
                ["orjson"],
                caveat="orjson.dumps returns bytes (add .decode()), writes compact JSON without spaces, "
                "and only supports indent=2.",
                rewrite=_rewrite_json,
            )
        )

    lines = _calls_to(a, "asyncio.run")
    if lines:
        out.append(
            Suggestion(
                "asyncio-uvloop",
                "Run the event loop on uvloop",
                lines,
                "uvloop replaces asyncio's event loop with one built on libuv. Network-heavy async code "
                "often gets noticeably faster with no other changes.",
                "drop-in",
                ["uvloop>=0.18"],
                caveat="uvloop doesn't support Windows.",
                rewrite=_rewrite_uvloop,
            )
        )

    csv_calls = [(kws, line) for p, kws, line in a.calls if p == "pandas.read_csv" and "engine" not in kws]
    if csv_calls:
        blocked = sorted({k for kws, _ in csv_calls for k in kws & _PYARROW_UNSUPPORTED})
        out.append(
            Suggestion(
                "read-csv-pyarrow",
                'Read CSVs with engine="pyarrow"',
                sorted({ln for _, ln in csv_calls}),
                "pandas can parse CSVs with Arrow's multithreaded reader instead of its own C parser. "
                "On large files this is often much faster.",
                "drop-in",
                ["pyarrow"],
                caveat=(
                    "needs pandas>=1.4. Not usable here as-is: the pyarrow engine doesn't support "
                    f"{', '.join(blocked)}."
                    if blocked
                    else "needs pandas>=1.4. A few read_csv options aren't supported by the pyarrow engine."
                ),
                rewrite=None if blocked else _rewrite_read_csv,
            )
        )

    if "pandas" in a.imports:
        lines = sorted({ln for name, ln in a.methods if name == "iterrows"})
        if lines:
            out.append(
                Suggestion(
                    "pandas-iterrows",
                    "Avoid DataFrame.iterrows()",
                    lines,
                    "iterrows builds a Series for every row, which is slow. Use vectorized column "
                    "operations where possible, or itertuples() (rows become namedtuples, often 10x+ "
                    "faster). For heavy row-wise work, polars is worth a look.",
                    "small edit",
                )
            )

    lines = sorted(
        {
            ln
            for name, ln in a.loop_calls
            if name.startswith("requests.")
            and name.rsplit(".", 1)[-1] in {"get", "post", "put", "patch", "delete", "head", "request"}
        }
    )
    if lines:
        out.append(
            Suggestion(
                "requests-session",
                "Reuse one requests.Session() in loops",
                lines,
                "Each requests.get() opens a new connection. A Session keeps connections alive, which "
                "saves a TCP/TLS handshake per request to the same host.",
                "small edit",
            )
        )

    if a.loop_pop0:
        out.append(
            Suggestion(
                "deque-popleft",
                "Use collections.deque for queues",
                sorted(set(a.loop_pop0)),
                "list.pop(0) shifts every remaining element, so a loop of them is O(n^2). deque.popleft() is O(1).",
                "small edit",
            )
        )

    if a.loop_str_concat:
        out.append(
            Suggestion(
                "str-join",
                "Build strings with ''.join()",
                sorted(set(a.loop_str_concat)),
                "Growing a string with += in a loop can copy it every time. Collect the parts in a "
                "list and ''.join() them once.",
                "small edit",
            )
        )

    lines = _calls_to(a, "difflib.SequenceMatcher", "difflib.get_close_matches")
    if lines:
        out.append(
            Suggestion(
                "difflib-rapidfuzz",
                "Use rapidfuzz for fuzzy matching",
                lines,
                "rapidfuzz implements string similarity in C++ and is typically far faster than difflib.",
                "rewrite",
                ["rapidfuzz"],
                caveat="scores aren't identical to difflib's ratio(), so check thresholds.",
            )
        )

    lines = _calls_to(a, "numpy.vectorize")
    if lines:
        out.append(
            Suggestion(
                "numpy-vectorize",
                "np.vectorize is a Python loop",
                lines,
                "np.vectorize is for convenience, not speed: it calls your function once per element. "
                "Rewrite with array operations (np.where, broadcasting) to get real numpy speed.",
                "rewrite",
            )
        )

    return out


def build_variant(source_path: Path, tree: ast.Module, a: Analysis, s: Suggestion, out_dir: Path) -> Path:
    """Write a rewritten copy of the script (plus helpers) into ``out_dir`` for benchmarking."""
    assert s.rewrite is not None
    new_tree, helpers = s.rewrite(tree, a)
    orig = str(source_path.resolve())
    prelude = ast.parse(
        "import sys as _depsense_sys\n"
        f"_depsense_sys.path.insert(1, {str(source_path.resolve().parent)!r})\n"
        f"__file__ = {orig!r}\n"
    ).body
    _insert_top(new_tree, prelude)
    ast.fix_missing_locations(new_tree)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in helpers.items():
        (out_dir / name).write_text(text)
    target = out_dir / source_path.name
    target.write_text(ast.unparse(new_tree) + "\n")
    return target


# ---------------- verification ----------------


@dataclass
class Verified:
    suggestion: Suggestion
    result: Result | None  # None if it couldn't be built
    speedup: float | None  # original warm time / variant warm time
    same_output: bool | None


def verify(
    script: Path,
    reqs: Requirements,
    suggestions: list[Suggestion],
    python: str,
    work_dir: Path,
    repeat: int = 5,
    args: list[str] | None = None,
    timeout: float = 600,
    client: PyPIClient | None = None,
    runner: bench.Runner | None = None,
) -> tuple[Result, list[Verified]]:
    """Benchmark the original script against a rewritten copy for each verifiable suggestion."""
    source = script.read_text(encoding="utf-8")
    tree = ast.parse(source)
    a = analyze_source(source)
    base = [p.requirement for p in reqs.packages]
    base_names = {normalize(Requirement(r).name) for r in base}

    original = bench.Combo(python, base, "original")
    variants: list[tuple[Suggestion, bench.Combo]] = []
    for s in suggestions:
        if not s.verifiable:
            continue
        path = build_variant(script, tree, a, s, work_dir / s.id)
        extra = [r for r in s.packages if normalize(Requirement(r).name) not in base_names]
        variants.append((s, bench.Combo(python, base + extra, s.id, script=path)))

    runnable, skipped = bench.split_installable([original, *[c for _, c in variants]], client)
    kwargs = {"runner": runner} if runner else {}
    results = bench.run_bench(script, runnable, repeat, args, timeout, **kwargs) + skipped
    by_label = {r.combo.label: r for r in results}
    base_result = by_label["original"]

    verified = []
    for s, combo in variants:
        r = by_label.get(combo.label)
        if r is None or not r.ok or not base_result.ok:
            verified.append(Verified(s, r, None, None))
            continue
        verified.append(Verified(s, r, base_result.warm / r.warm, r.output_hash == base_result.output_hash))
    return base_result, verified
