import json
import shutil
import subprocess

import pytest

from depsense import bench
from depsense.analyzer import analyze_source
from depsense.pypi import PyPIClient, PyPIError
from depsense.resolve import resolve


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def reqs(code):
    return resolve(analyze_source(code))


def test_candidate_pythons_respect_range():
    available = ["3.9", "3.10", "3.11", "3.12", "3.13"]
    assert bench.candidate_pythons(reqs("import tomllib\n"), available) == ["3.11", "3.12", "3.13"]
    assert bench.candidate_pythons(reqs("import distutils\n"), available) == ["3.9", "3.10", "3.11"]
    assert bench.candidate_pythons(reqs("x = 1\n"), available) == available


def test_matrix_swaps_tried_package():
    r = reqs("import numpy as np\nimport requests\nnp.trapezoid\n")
    combos = bench.build_matrix(r, ["3.12", "3.13"], ["NumPy==2.1.0"])
    assert len(combos) == 4
    assert combos[0].requirements == ["numpy>=2.0", "requests"]
    assert combos[1].label == "NumPy==2.1.0"
    assert combos[1].requirements == ["requests", "NumPy==2.1.0"]


class FakeClient(PyPIClient):
    def __init__(self, data):
        self.data = data

    def files(self, name):
        if name not in self.data:
            raise PyPIError("missing")
        return self.data[name]


def test_split_installable_skips_wheel_less_combos():
    data = {"numpy": [{"filename": "numpy-1.26.4-cp312-cp312-win_amd64.whl", "requires-python": ">=3.9",
                       "yanked": False}]}
    combos = [bench.Combo(py, ["numpy==1.26.4"], "x") for py in ("3.8", "3.12", "3.13")]
    ok, skipped = bench.split_installable(combos, FakeClient(data))
    assert [c.python for c in ok] == ["3.12"]
    assert "needs Python >=3.9" in skipped[0].error
    assert "no wheels for Python 3.13" in skipped[1].error


def fake_runner(timings):
    """Pretend each Python version takes a fixed time."""
    def run(cmd, timeout):
        py = cmd[cmd.index("--python") + 1]
        if py == "3.9":
            return 1, "", "boom\nImportError: nope"
        t = timings[py]
        payload = {"python": py + ".1", "times": [t * 3, t, t * 1.1, t * 0.9], "versions": {"numpy": "2.0.0"}}
        return 0, "script noise\n" + bench.MARKER + json.dumps(payload), ""
    return run


def test_run_bench_ranks_and_reports_failures(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("print(1)\n")
    combos = [bench.Combo(py, ["numpy"], "detected") for py in ("3.9", "3.11", "3.12")]
    results = bench.run_bench(script, combos, runner=fake_runner({"3.11": 0.2, "3.12": 0.1}))
    best = bench.ranked(results)
    assert [r.combo.python for r in best] == ["3.12", "3.11"]
    assert best[0].warm == pytest.approx(0.1)
    assert best[0].cold == pytest.approx(0.3)
    text = bench.format_results(results)
    assert "FAILED" in text and "ImportError: nope" in text
    assert "2.00x faster" in text
    block = bench.winner_block(best[0])
    assert '"==3.12.*"' in block and '"numpy==2.0.0",' in block


def test_noise_is_called_noise(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("")
    combos = [bench.Combo(py, [], "detected") for py in ("3.11", "3.12")]
    results = bench.run_bench(script, combos, runner=fake_runner({"3.11": 0.100, "3.12": 0.102}))
    assert "noise" in bench.format_results(results)


def _two_installed_pythons():
    if shutil.which("uv") is None:
        return []
    try:
        return bench.installed_pythons()[-2:]
    except (subprocess.CalledProcessError, OSError):
        return []


@pytest.mark.skipif(len(_two_installed_pythons()) < 2, reason="needs uv and two installed Pythons")
def test_real_bench_end_to_end(tmp_path):
    script = tmp_path / "work.py"
    script.write_text("import sys\nprint(sum(i * i for i in range(20000)))\nsys.exit(0)\n")
    pythons = _two_installed_pythons()
    results = bench.run_bench(script, [bench.Combo(py, [], "detected") for py in pythons], repeat=2, timeout=120)
    assert all(r.ok for r in results), [r.error for r in results]
    assert sorted(r.python_full.rsplit(".", 1)[0] for r in results) == sorted(pythons)
