import ast
import json
import shutil
import textwrap

import pytest

from depsense import bench, suggest
from depsense.analyzer import analyze_source
from depsense.cli import main
from depsense.resolve import resolve


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def ids(code):
    return [s.id for s in suggest.find_suggestions(analyze_source(textwrap.dedent(code)))]


def test_detects_each_pattern():
    code = """
    import asyncio, difflib, json
    import numpy as np
    import pandas as pd
    import requests

    json.dumps({})
    asyncio.run(None)
    df = pd.read_csv("x.csv")
    for i, row in df.iterrows():
        requests.get("https://example.com")
    q = [1, 2]
    out = ""
    while q:
        q.pop(0)
        out += "x"
    difflib.SequenceMatcher(None, "a", "b")
    np.vectorize(abs)
    """
    assert ids(code) == [
        "json-orjson",
        "asyncio-uvloop",
        "read-csv-pyarrow",
        "pandas-iterrows",
        "requests-session",
        "deque-popleft",
        "str-join",
        "difflib-rapidfuzz",
        "numpy-vectorize",
    ]


def test_no_false_positives_outside_loops():
    code = """
    import requests
    items = [1, 2]
    items.pop(0)
    s = ""
    s += "x"
    requests.get("https://example.com")
    """
    assert ids(code) == []


def test_aliased_json_and_from_import():
    assert ids("import json as j\nj.loads('1')\n") == ["json-orjson"]
    assert ids("from json import dumps\ndumps(1)\n") == ["json-orjson"]


def test_read_csv_with_unsupported_option_is_manual():
    items = suggest.find_suggestions(analyze_source("import pandas as pd\npd.read_csv('x', chunksize=10)\n"))
    assert items[0].id == "read-csv-pyarrow"
    assert not items[0].verifiable
    assert "chunksize" in items[0].caveat


def rewrite(code, sid):
    a = analyze_source(code)
    s = next(x for x in suggest.find_suggestions(a) if x.id == sid)
    tree, helpers = s.rewrite(ast.parse(code), a)
    return ast.unparse(tree), helpers


def test_json_rewrite_swaps_imports_only():
    code = "import json\nfrom json import loads as L\nprint(json.dumps([1]), L('2'))\n"
    out, helpers = rewrite(code, "json-orjson")
    assert "import _depsense_json_shim as json" in out
    assert "from _depsense_json_shim import loads as L" in out
    assert "_depsense_json_shim.py" in helpers
    compile(helpers["_depsense_json_shim.py"], "shim", "exec")


def test_uvloop_rewrite_goes_after_future_import():
    code = '"""doc"""\nfrom __future__ import annotations\nimport asyncio\nasyncio.run(f())\n'
    out, _ = rewrite(code, "asyncio-uvloop")
    lines = out.splitlines()
    assert lines[1] == "from __future__ import annotations"
    assert lines[2] == "import uvloop"
    assert "uvloop.run(f())" in out


def test_read_csv_rewrite_adds_engine():
    out, _ = rewrite("import pandas as pd\ndf = pd.read_csv('x.csv', sep=';')\n", "read-csv-pyarrow")
    assert "pd.read_csv('x.csv', sep=';', engine='pyarrow')" in out


def test_build_variant_keeps_local_imports_and_file(tmp_path):
    src = tmp_path / "proj" / "s.py"
    src.parent.mkdir()
    src.write_text("import json\nprint(json.dumps(1))\n")
    a = analyze_source(src.read_text())
    s = suggest.find_suggestions(a)[0]
    out = suggest.build_variant(src, ast.parse(src.read_text()), a, s, tmp_path / "work")
    text = out.read_text()
    assert repr(str(src.parent)) in text and f"__file__ = {str(src)!r}" in text
    assert (tmp_path / "work" / "_depsense_json_shim.py").exists()


def fake_runner(times_by_script, hashes):
    def run(cmd, timeout):
        target = cmd[cmd.index("python") + 2]
        key = "variant" if "work" in target else "original"
        t = times_by_script[key]
        payload = {"python": "3.12.1", "times": [t] * 4, "versions": {}, "output": hashes[key]}
        return 0, bench.MARKER + json.dumps(payload), ""

    return run


def test_verify_reports_speedup_and_output_change(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("import json\nprint(json.dumps({'a': 1}))\n")
    r = resolve(analyze_source(script.read_text()))
    items = suggest.find_suggestions(analyze_source(script.read_text()))
    base, verified = suggest.verify(
        script,
        r,
        items,
        "3.12",
        tmp_path / "work",
        runner=fake_runner({"original": 0.4, "variant": 0.1}, {"original": "aaa", "variant": "bbb"}),
    )
    assert base.ok
    assert verified[0].speedup == pytest.approx(4.0)
    assert verified[0].same_output is False


def test_cli_suggest_without_verify(tmp_path, capsys):
    script = tmp_path / "s.py"
    script.write_text("import json\njson.loads('1')\n")
    assert main(["suggest", "--offline", str(script)]) == 0
    out = capsys.readouterr().out
    assert "Use orjson instead of json" in out and "--verify" in out


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv (and network or a warm uv cache for orjson)")
def test_real_verify_json(tmp_path):
    script = tmp_path / "s.py"
    script.write_text(
        "import json\ndata = json.loads(json.dumps([{'k': i} for i in range(20000)]))\nprint(len(data))\n"
    )
    r = resolve(analyze_source(script.read_text()))
    items = suggest.find_suggestions(analyze_source(script.read_text()))
    py = bench.installed_pythons()[-1]
    base, verified = suggest.verify(script, r, items, py, tmp_path / "work", repeat=2, timeout=300)
    assert base.ok, base.error
    assert verified[0].result is not None and verified[0].result.ok, verified[0].result
    assert verified[0].same_output is True  # only len() is printed, so output must match
