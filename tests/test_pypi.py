import json

import pytest

from depsense.analyzer import analyze_source
from depsense.pypi import PyPIClient, PyPIError, python_support, releases_from_files
from depsense.resolve import resolve


def files(*names, rp=None):
    return [{"filename": n, "requires-python": rp, "yanked": False} for n in names]


# A compiled package: 1.0 is sdist-only (old), 1.5 has cp39-cp311 wheels, 2.0 has cp311-cp313.
COMPILED = (
    files("fastlib-1.0.tar.gz")
    + files(
        "fastlib-1.5.tar.gz",
        "fastlib-1.5-cp39-cp39-macosx_11_0_arm64.whl",
        "fastlib-1.5-cp311-cp311-manylinux_2_17_x86_64.whl",
        rp=">=3.9",
    )
    + files(
        "fastlib-2.0.tar.gz",
        "fastlib-2.0-cp311-cp311-win_amd64.whl",
        "fastlib-2.0-cp313-cp313-macosx_11_0_arm64.whl",
        rp=">=3.11",
    )
    + files("fastlib-2.1rc1-cp314-cp314-win_amd64.whl", rp=">=3.11")
)


def test_cap_comes_from_newest_allowed_release():
    rels = releases_from_files(COMPILED)
    assert python_support("fastlib", rels, "<2.0").upper == "3.12"
    assert python_support("fastlib", rels, "").upper == "3.14"  # prerelease ignored


def test_lower_is_most_permissive_requires_python():
    rels = releases_from_files(COMPILED)
    assert python_support("fastlib", rels, ">=1.5").lower == "3.9"
    assert python_support("fastlib", rels, ">=2.0").lower == "3.11"
    # 1.0 has no requires-python, so no lower bound can be claimed
    assert python_support("fastlib", rels, "").lower is None


def test_pure_python_and_abi3_have_no_cap():
    pure = releases_from_files(files("purelib-1.0-py3-none-any.whl"))
    assert python_support("purelib", pure).upper is None
    abi3 = releases_from_files(files("ablib-1.0-cp38-abi3-manylinux_2_17_x86_64.whl"))
    assert python_support("ablib", abi3).upper is None


def test_yanked_files_ignored():
    data = files("fastlib-1.5-cp311-cp311-win_amd64.whl") + [
        {"filename": "fastlib-1.6-cp39-cp39-win_amd64.whl", "requires-python": None, "yanked": True}
    ]
    assert python_support("fastlib", releases_from_files(data)).upper == "3.12"


class FakeClient(PyPIClient):
    def __init__(self, data):
        self.data = data

    def files(self, name):
        if name not in self.data:
            raise PyPIError(f"{name}: not found")
        return self.data[name]


def test_resolver_uses_pypi_caps():
    data = {
        "numpy": json.loads(
            json.dumps(
                files("numpy-1.23.5-cp311-cp311-win_amd64.whl", "numpy-1.23.5-cp38-cp38-win_amd64.whl", rp=">=3.8")
                + files("numpy-2.2.0-cp313-cp313-win_amd64.whl", rp=">=3.10")
            )
        )
    }
    r = resolve(analyze_source("import numpy as np\nnp.float(1)\n"), pypi=FakeClient(data))
    assert r.python.specifier == ">=3.8,<3.12"
    assert r.warnings == []


def test_resolver_falls_back_to_table_when_pypi_fails():
    r = resolve(analyze_source("import numpy as np\nnp.float(1)\n"), pypi=FakeClient({}))
    assert r.python.specifier == "<3.12"
    assert "built-in table" in r.warnings[0]


def test_offline_without_cache_raises(tmp_path):
    with pytest.raises(PyPIError):
        PyPIClient(cache=tmp_path, offline=True).files("numpy")
