import json

import pytest

from depsense.cli import main, notebook_command, requirements_txt
from depsense.resolve import resolve_file
from depsense.sources import iter_project_files, load_notebook, local_module_names


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def write_nb(path, cells):
    nb = {
        "cells": [
            {"cell_type": kind, "source": src.splitlines(keepends=True), "metadata": {}, "outputs": []}
            if kind == "code"
            else {"cell_type": kind, "source": src, "metadata": {}}
            for kind, src in cells
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    path.write_text(json.dumps(nb))
    return path


def test_notebook_magics_are_ignored_and_lines_map_to_cells(tmp_path):
    nb = write_nb(
        tmp_path / "a.ipynb",
        [
            ("markdown", "# Title\nimport fake_from_markdown"),
            ("code", "%matplotlib inline\n!pip install numpy\nimport numpy as np"),
            ("code", "%%bash\necho hi"),
            ("code", "x = np.float(1)\nnp.mean?"),
        ],
    )
    src = load_notebook(nb)
    assert "pip install" not in src.code and "echo hi" not in src.code
    r = resolve_file(nb)
    assert [p.name for p in r.packages] == ["numpy"]
    numpy = r.packages[0]
    assert numpy.loc == "a.ipynb cell 1, line 3"
    assert numpy.requirement == "numpy<1.24"
    assert numpy.bounds.evidence[0].loc == "a.ipynb cell 3, line 1"


def make_project(root):
    (root / "src" / "app").mkdir(parents=True)
    (root / "src" / "app" / "__init__.py").write_text("")
    (root / "src" / "app" / "core.py").write_text("import tomllib\nimport pandas as pd\nfrom app import util\n")
    (root / "src" / "app" / "util.py").write_text("import numpy as np\nnp.trapezoid([1])\n")
    (root / "scripts").mkdir()
    (root / "scripts" / "run.py").write_text("import helpers\nimport requests\n")
    (root / "scripts" / "helpers.py").write_text("")
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / ".venv" / "lib" / "junk.py").write_text("import should_not_be_seen\n")
    (root / "broken.py").write_text("def (:\n")
    write_nb(root / "explore.ipynb", [("code", "import matplotlib.pyplot as plt")])


def test_project_scan_merges_files(tmp_path):
    make_project(tmp_path)
    files = [f.relative_to(tmp_path).as_posix() for f in iter_project_files(tmp_path)]
    assert ".venv/lib/junk.py" not in files
    assert {"app", "helpers", "core"} <= local_module_names(tmp_path)

    r = resolve_file(tmp_path)
    assert sorted(p.name for p in r.packages) == ["matplotlib", "numpy", "pandas", "requests"]
    assert r.python.specifier == ">=3.11"
    numpy = next(p for p in r.packages if p.name == "numpy")
    assert numpy.requirement == "numpy>=2.0"
    assert numpy.bounds.evidence[0].loc == "src/app/util.py:2"
    assert any("broken.py" in w for w in r.warnings)


def test_pin_folder_writes_requirements_txt(tmp_path, capsys):
    make_project(tmp_path)
    assert main(["pin", "--offline", str(tmp_path)]) == 0
    text = (tmp_path / "requirements.txt").read_text()
    assert "# requires-python: >=3.11" in text
    assert "numpy>=2.0" in text.splitlines()
    assert main(["pin", "--offline", str(tmp_path)]) == 1  # no overwrite without --force


def test_requirements_txt_and_notebook_command(tmp_path):
    nb = write_nb(tmp_path / "n.ipynb", [("code", "import tomllib\nimport numpy as np\nnp.trapezoid")])
    r = resolve_file(nb)
    assert requirements_txt(r, nb).splitlines()[1:] == ["# requires-python: >=3.11", "numpy>=2.0"]
    cmd = notebook_command(nb, r)
    assert cmd[-3:] == ["jupyter", "lab", str(nb)] and "jupyterlab" in cmd


def test_bench_rejects_notebooks(tmp_path):
    nb = write_nb(tmp_path / "n.ipynb", [("code", "x = 1")])
    with pytest.raises(SystemExit):
        main(["bench", str(nb)])


def test_exclude_globs(tmp_path):
    make_project(tmp_path)
    r = resolve_file(tmp_path, exclude=["scripts", "*.ipynb", "src/app/util.py"])
    assert sorted(p.name for p in r.packages) == ["pandas"]
