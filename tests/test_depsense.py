import sys
import textwrap
from pathlib import Path

import pytest

from depsense.analyzer import analyze_source
from depsense.cli import main, uv_command
from depsense.pep723 import has_block, render, write_block
from depsense.resolve import resolve


def needs(minor):
    """Mark a case whose syntax the running interpreter must be able to parse."""
    return pytest.mark.skipif(sys.version_info < (3, minor), reason=f"parsing needs Python 3.{minor}+")


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    # Never read the real PyPI cache or hit the network from tests.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def reqs_for(code: str, script_dir: Path | None = None, **kw):
    return resolve(analyze_source(textwrap.dedent(code)), script_dir, **kw)


def pkg(reqs, name):
    return next(p for p in reqs.packages if p.name == name)


# ---------- package detection ----------


def test_stdlib_is_not_a_package():
    r = reqs_for("import os, sys, json\nfrom pathlib import Path\n")
    assert r.packages == []


def test_import_name_maps_to_pypi_name():
    r = reqs_for("import cv2\nfrom sklearn import svm\nimport yaml\nfrom PIL import Image\n")
    assert [p.name for p in r.packages] == ["opencv-python", "scikit-learn", "PyYAML", "Pillow"]


def test_relative_and_local_imports_are_skipped(tmp_path):
    (tmp_path / "helpers.py").write_text("")
    r = reqs_for("from . import x\nimport helpers\nimport requests\n", tmp_path)
    assert [p.name for p in r.packages] == ["requests"]
    assert r.local_modules == ["helpers"]


# ---------- library versions from API usage ----------


def test_alias_resolution_pins_upper_bound():
    r = reqs_for("import numpy as np\nx = np.float(1)\n")
    assert pkg(r, "numpy").requirement == "numpy<1.24"


def test_from_import_resolution():
    r = reqs_for("from numpy import trapezoid\ntrapezoid([1, 2])\n")
    assert pkg(r, "numpy").requirement == "numpy>=2.0"


def test_tightest_bound_wins():
    r = reqs_for("import numpy as np\nnp.float_\nnp.float\n")
    assert pkg(r, "numpy").requirement == "numpy<1.24"


def test_keyword_rule():
    r = reqs_for("import pandas as pd\npd.read_csv('x.csv', error_bad_lines=False)\n")
    assert pkg(r, "pandas").requirement == "pandas<2.0"


def test_method_rule_needs_its_gate_import():
    assert reqs_for("d = {}\nd.iteritems()\n").packages == []
    r = reqs_for("import pandas as pd\ndf = pd.DataFrame()\ndf.iteritems()\n")
    assert pkg(r, "pandas").requirement == "pandas<2.0"


def test_high_only_ignores_method_rules():
    r = reqs_for("import pandas as pd\npd.DataFrame().iteritems()\n", min_confidence="high")
    assert pkg(r, "pandas").requirement == "pandas"


def test_conflict_is_reported():
    r = reqs_for("import numpy as np\nnp.float(1)\nnp.trapezoid([1])\n")
    assert len(r.conflicts) == 1 and "numpy" in r.conflicts[0]


def test_similar_names_do_not_match():
    # functools.cache is 3.9+, cached_property is 3.8+: must not be confused
    r = reqs_for("from functools import cached_property\n")
    assert r.python.specifier == ">=3.8"


# ---------- Python version ----------


@pytest.mark.parametrize(
    "code, expected",
    [
        ("if (n := 1):\n    pass\n", ">=3.8"),
        ("def f(a, /):\n    pass\n", ">=3.8"),
        ("x: list[int] = []\n", ">=3.9"),
        ("def f(x: int | None): ...\n", ">=3.10"),
        ("match 1:\n    case 1:\n        pass\n", ">=3.10"),
        pytest.param("try:\n    pass\nexcept* ValueError:\n    pass\n", ">=3.11", marks=needs(11)),
        ("import tomllib\n", ">=3.11"),
        pytest.param("type X = int\n", ">=3.12", marks=needs(12)),
        pytest.param("def f[T](x: T) -> T: ...\n", ">=3.12", marks=needs(12)),
        pytest.param("class Box[T = int]: ...\n", ">=3.13", marks=needs(13)),
        ("import distutils\n", "<3.12"),
        ("import collections\ncollections.Mapping\n", "<3.10"),
    ],
)
def test_python_version(code, expected):
    assert reqs_for(code).python.specifier == expected


def test_future_annotations_relaxes_union_check():
    code = "from __future__ import annotations\ndef f(x: int | None): ...\n"
    assert reqs_for(code).python.specifier == ""


# ---------- PEP 723 + CLI ----------


def test_render_and_insert_after_shebang():
    r = reqs_for("import tomllib\nimport numpy as np\nnp.trapezoid\n")
    block = render(r)
    assert '# requires-python = ">=3.11"' in block
    assert '"numpy>=2.0",' in block
    out = write_block("#!/usr/bin/env python3\nprint(1)\n", block)
    assert out.startswith("#!/usr/bin/env python3\n# /// script\n")
    assert has_block(out)
    # Re-writing replaces, not duplicates
    assert write_block(out, block).count("# /// script") == 1


def test_uv_command():
    r = reqs_for("import tomllib\nimport numpy as np\nnp.float\n")
    cmd = uv_command(Path("s.py"), r, ["--flag"])
    assert cmd == ["uv", "run", "--no-project", "--python", ">=3.11,<3.12", "--with", "numpy<1.24", "s.py", "--flag"]


def test_cli_pin_writes_file(tmp_path, capsys):
    script = tmp_path / "s.py"
    script.write_text("import numpy as np\nprint(np.trapezoid([1, 2]))\n")
    assert main(["pin", "--offline", str(script)]) == 0
    assert has_block(script.read_text())
    assert main(["pin", "--offline", str(script)]) == 1  # refuses to overwrite without --force
    assert main(["pin", "--force", "--offline", str(script)]) == 0


def test_cli_scan_exit_code_on_conflict(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("import numpy as np\nnp.float\nnp.trapezoid\n")
    assert main(["scan", "--offline", str(script)]) == 1


def test_old_library_caps_python_version():
    r = reqs_for("import numpy as np\nnp.float(1)\n")
    assert r.python.specifier == "<3.12"
    r = reqs_for("import numpy as np\nnp.NaN\n")
    assert r.python.specifier == "<3.13"
    r = reqs_for("import numpy as np\nnp.trapezoid\n")
    assert r.python.specifier == ""


def test_old_compiled_library_pins_numpy_1():
    # scikit-learn 1.1 imports fine with numpy 1.26 and crashes with numpy 2.
    r = reqs_for("from sklearn.datasets import load_boston\n")
    numpy = pkg(r, "numpy")
    assert numpy.requirement == "numpy<2.0"
    assert numpy.via == "scikit-learn<1.2"
    # A new enough release doesn't need it.
    r = reqs_for("import sklearn\n")
    assert all(p.name != "numpy" for p in r.packages)


def test_numpy_abi_pin_can_conflict_with_numpy_2_code():
    r = reqs_for("import numpy as np\nfrom sklearn.datasets import load_boston\nnp.trapezoid\n")
    assert pkg(r, "numpy").bounds.conflict
    assert r.conflicts


def test_import_with_fallback_is_optional():
    r = reqs_for("""
        try:
            from cStringIO import StringIO
        except ImportError:
            from io import BytesIO as StringIO
        try:
            import ujson as json
        except ImportError:
            import json
        StringIO(json.dumps({}))
        """)
    assert r.python.specifier == ""  # not capped at <3.0 by the Python 2 branch
    assert r.packages == []


def test_fallback_branch_does_not_pin_either_side():
    r = reqs_for("""
        import numpy as np
        try:
            from numpy import trapezoid as trap
        except ImportError:
            from numpy import trapz as trap
        trap(np.ones(3))
        """)
    assert pkg(r, "numpy").requirement == "numpy"


def test_import_without_fallback_is_still_required():
    r = reqs_for("""
        import sys
        try:
            import numpy as np
        except ImportError:
            sys.exit("pip install numpy")
        np.float(1)
        """)
    assert pkg(r, "numpy").requirement == "numpy<1.24"
