"""Curated knowledge: import-name -> PyPI name, removed stdlib modules, and
API-usage rules that pin a library (or Python itself) to a version range.

Every rule says *why* it exists so the tool can explain its decisions.
Specs are always a single bound: ">=X" (needs at least X) or "<X" (removed in X).
"""

from __future__ import annotations

from dataclasses import dataclass

PYTHON = "python"

# Import names that differ from the name you `pip install`.
IMPORT_TO_PACKAGE: dict[str, str] = {
    "attr": "attrs",
    "Bio": "biopython",
    "bs4": "beautifulsoup4",
    "Crypto": "pycryptodome",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "discord": "discord.py",
    "dns": "dnspython",
    "docx": "python-docx",
    "dotenv": "python-dotenv",
    "faiss": "faiss-cpu",
    "fitz": "PyMuPDF",
    "gi": "PyGObject",
    "git": "GitPython",
    "github": "PyGithub",
    "jose": "python-jose",
    "jwt": "PyJWT",
    "ldap": "python-ldap",
    "magic": "python-magic",
    "markdown": "Markdown",
    "multipart": "python-multipart",
    "MySQLdb": "mysqlclient",
    "nacl": "PyNaCl",
    "OpenGL": "PyOpenGL",
    "OpenSSL": "pyOpenSSL",
    "PIL": "Pillow",
    "pkg_resources": "setuptools",
    "pptx": "python-pptx",
    "pythoncom": "pywin32",
    "serial": "pyserial",
    "skimage": "scikit-image",
    "sklearn": "scikit-learn",
    "slugify": "python-slugify",
    "socks": "PySocks",
    "speech_recognition": "SpeechRecognition",
    "telegram": "python-telegram-bot",
    "usb": "pyusb",
    "websocket": "websocket-client",
    "win32api": "pywin32",
    "win32con": "pywin32",
    "wx": "wxPython",
    "yaml": "PyYAML",
    "zmq": "pyzmq",
}

# Stdlib modules that no longer exist in modern Python -> version they were removed in.
REMOVED_STDLIB: dict[str, str] = {
    **{m: "3.12" for m in ("distutils", "imp", "asynchat", "asyncore", "smtpd")},
    **{
        m: "3.13"
        for m in (
            "aifc",
            "audioop",
            "cgi",
            "cgitb",
            "chunk",
            "crypt",
            "imghdr",
            "lib2to3",
            "mailcap",
            "msilib",
            "nis",
            "nntplib",
            "ossaudiodev",
            "pipes",
            "sndhdr",
            "spwd",
            "sunau",
            "telnetlib",
            "uu",
            "xdrlib",
        )
    },
    # Python 2-only module names.
    **{
        m: "3.0"
        for m in (
            "__builtin__",
            "ConfigParser",
            "Queue",
            "StringIO",
            "Tkinter",
            "cPickle",
            "cStringIO",
            "httplib",
            "urllib2",
            "urlparse",
        )
    },
}

# Stdlib modules added after Python 3.10 (the oldest Python depsense runs on). The running
# interpreter's sys.stdlib_module_names doesn't know these, so they'd look like PyPI packages.
NEW_STDLIB: set[str] = {"tomllib", "annotationlib", "compression"}

REMOVED_STDLIB_NOTES: dict[str, str] = {
    "distutils": "setuptools still ships a distutils shim, so adding setuptools is an alternative",
}


@dataclass(frozen=True)
class Rule:
    target: str  # PyPI name, or PYTHON for the interpreter
    kind: str  # "path" | "keyword" | "method" | "attr"
    match: str  # dotted path for path/keyword, bare name for method/attr
    spec: str  # ">=X" or "<X"
    reason: str
    keyword: str | None = None  # for kind == "keyword"
    gate: str | None = None  # method/attr rules only fire if this top-level module is imported

    @property
    def confidence(self) -> str:
        return "medium" if self.kind in ("method", "attr") else "high"


def _paths(target: str, spec: str, paths: list[str], why: str) -> list[Rule]:
    return [Rule(target, "path", p, spec, f"`{p}` {why}") for p in paths]


_ABC_NAMES = [
    "AsyncIterable",
    "AsyncIterator",
    "Awaitable",
    "ByteString",
    "Callable",
    "Container",
    "Coroutine",
    "Generator",
    "Hashable",
    "ItemsView",
    "Iterable",
    "Iterator",
    "KeysView",
    "Mapping",
    "MappingView",
    "MutableMapping",
    "MutableSequence",
    "MutableSet",
    "Sequence",
    "Set",
    "Sized",
    "ValuesView",
]

RULES: list[Rule] = [
    # ---------------- Python itself: stdlib additions ----------------
    *_paths(
        PYTHON,
        ">=3.8",
        [
            "typing.Literal",
            "typing.Final",
            "typing.Protocol",
            "typing.TypedDict",
            "importlib.metadata",
            "functools.cached_property",
        ],
        "was added in Python 3.8",
    ),
    *_paths(
        PYTHON,
        ">=3.9",
        ["zoneinfo", "graphlib", "functools.cache", "math.lcm", "asyncio.to_thread", "importlib.resources.files"],
        "was added in Python 3.9",
    ),
    *_paths(
        PYTHON,
        ">=3.10",
        [
            "itertools.pairwise",
            "typing.TypeAlias",
            "typing.ParamSpec",
            "typing.Concatenate",
            "typing.TypeGuard",
            "dataclasses.KW_ONLY",
            "statistics.correlation",
        ],
        "was added in Python 3.10",
    ),
    *_paths(
        PYTHON,
        ">=3.11",
        [
            "tomllib",
            "typing.Self",
            "typing.LiteralString",
            "typing.Never",
            "typing.assert_never",
            "typing.reveal_type",
            "typing.Required",
            "typing.NotRequired",
            "typing.TypeVarTuple",
            "typing.Unpack",
            "typing.dataclass_transform",
            "asyncio.TaskGroup",
            "asyncio.timeout",
            "contextlib.chdir",
            "datetime.UTC",
            "enum.StrEnum",
        ],
        "was added in Python 3.11",
    ),
    *_paths(PYTHON, ">=3.12", ["itertools.batched", "typing.override"], "was added in Python 3.12"),
    *_paths(
        PYTHON,
        ">=3.13",
        ["typing.TypeIs", "typing.ReadOnly", "warnings.deprecated", "copy.replace"],
        "was added in Python 3.13",
    ),
    *_paths(PYTHON, ">=3.14", ["annotationlib", "string.templatelib", "compression.zstd"], "was added in Python 3.14"),
    # Builtins whose signature older Pythons don't expose, so the generator can't diff them.
    Rule(PYTHON, "keyword", "builtins.zip", ">=3.10", "`zip(strict=...)` was added in Python 3.10", keyword="strict"),
    Rule(PYTHON, "method", "removeprefix", ">=3.9", "`str.removeprefix()` was added in Python 3.9"),
    Rule(PYTHON, "method", "removesuffix", ">=3.9", "`str.removesuffix()` was added in Python 3.9"),
    # ---------------- Python itself: stdlib removals ----------------
    *_paths(
        PYTHON, "<3.10", [f"collections.{n}" for n in _ABC_NAMES], "was removed in Python 3.10 (use collections.abc)"
    ),
    *_paths(PYTHON, "<3.11", ["asyncio.coroutine", "inspect.getargspec"], "was removed in Python 3.11"),
    *_paths(
        PYTHON,
        "<3.12",
        ["configparser.SafeConfigParser", "ssl.wrap_socket", "locale.format", "pkgutil.ImpImporter"],
        "was removed in Python 3.12",
    ),
    *_paths(
        PYTHON,
        "<3.13",
        ["typing.io", "typing.re", "unittest.makeSuite", "unittest.findTestCases"],
        "was removed in Python 3.13",
    ),
    # ---------------- numpy ----------------
    *_paths(
        "numpy",
        "<1.24",
        ["numpy.float", "numpy.int", "numpy.object", "numpy.complex", "numpy.str", "numpy.unicode"],
        "was removed in NumPy 1.24 (use the builtin type)",
    ),
    *_paths(
        "numpy",
        "<2.0",
        [
            "numpy.NaN",
            "numpy.NAN",
            "numpy.Inf",
            "numpy.Infinity",
            "numpy.NINF",
            "numpy.PINF",
            "numpy.infty",
            "numpy.float_",
            "numpy.complex_",
            "numpy.unicode_",
            "numpy.string_",
            "numpy.cfloat",
            "numpy.longfloat",
            "numpy.singlecomplex",
            "numpy.product",
            "numpy.cumproduct",
            "numpy.sometrue",
            "numpy.alltrue",
            "numpy.asfarray",
            "numpy.find_common_type",
            "numpy.round_",
            "numpy.msort",
            "numpy.issubclass_",
            "numpy.mat",
            "numpy.safe_eval",
            "numpy.set_string_function",
            "numpy.recfromcsv",
            "numpy.recfromtxt",
            "numpy.deprecate",
            "numpy.disp",
            "numpy.byte_bounds",
            "numpy.compat",
            "numpy.int0",
            "numpy.uint0",
            "numpy.bool8",
            "numpy.object0",
            "numpy.str0",
            "numpy.bytes0",
            "numpy.void0",
        ],
        "was removed in NumPy 2.0",
    ),
    *_paths(
        "numpy",
        ">=2.0",
        [
            "numpy.trapezoid",
            "numpy.concat",
            "numpy.isdtype",
            "numpy.permute_dims",
            "numpy.matrix_transpose",
            "numpy.acos",
            "numpy.asin",
            "numpy.atan",
            "numpy.atan2",
            "numpy.pow",
        ],
        "was added in NumPy 2.0",
    ),
    *_paths("numpy", ">=2.1", ["numpy.cumulative_sum", "numpy.unstack"], "was added in NumPy 2.1"),
    *_paths("numpy", ">=2.2", ["numpy.matvec", "numpy.vecmat"], "was added in NumPy 2.2"),
    # ---------------- pandas ----------------
    *_paths("pandas", "<0.25", ["pandas.Panel"], "was removed in pandas 0.25"),
    *_paths("pandas", "<1.0", ["pandas.SparseDataFrame", "pandas.SparseSeries"], "was removed in pandas 1.0"),
    *_paths(
        "pandas",
        "<2.0",
        [
            "pandas.Int64Index",
            "pandas.UInt64Index",
            "pandas.Float64Index",
            "pandas.datetime",
            "pandas.np",
            "pandas.util.testing",
        ],
        "was removed in pandas 2.0",
    ),
    *_paths("pandas", ">=1.5", ["pandas.ArrowDtype"], "was added in pandas 1.5"),
    *[
        Rule(
            "pandas",
            "keyword",
            "pandas.read_csv",
            "<2.0",
            f"`read_csv({kw}=...)` was removed in pandas 2.0",
            keyword=kw,
        )
        for kw in ("error_bad_lines", "warn_bad_lines", "squeeze", "prefix")
    ],
    Rule(
        "pandas",
        "keyword",
        "pandas.read_csv",
        ">=1.3",
        "`read_csv(on_bad_lines=...)` was added in pandas 1.3",
        keyword="on_bad_lines",
    ),
    *[
        Rule(
            "pandas", "keyword", "pandas.read_csv", ">=2.0", f"`read_csv({kw}=...)` was added in pandas 2.0", keyword=kw
        )
        for kw in ("date_format", "dtype_backend")
    ],
    Rule(
        "pandas",
        "method",
        "iteritems",
        "<2.0",
        "`.iteritems()` was removed in pandas 2.0 (use .items())",
        gate="pandas",
    ),
    Rule("pandas", "method", "mad", "<2.0", "`.mad()` was removed in pandas 2.0", gate="pandas"),
    Rule("pandas", "attr", "ix", "<1.0", "`.ix[]` indexing was removed in pandas 1.0 (use .loc/.iloc)", gate="pandas"),
    Rule(
        "pandas",
        "method",
        "tshift",
        "<2.0",
        "`.tshift()` was removed in pandas 2.0 (use .shift(freq=...))",
        gate="pandas",
    ),
    Rule(
        "pandas",
        "method",
        "applymap",
        "<3.0",
        "`DataFrame.applymap()` was removed in pandas 3.0 (use .map())",
        gate="pandas",
    ),
    # ---------------- scikit-learn ----------------
    *_paths(
        "scikit-learn",
        "<0.20",
        ["sklearn.cross_validation", "sklearn.grid_search", "sklearn.learning_curve"],
        "was removed in scikit-learn 0.20",
    ),
    *_paths(
        "scikit-learn",
        "<0.23",
        ["sklearn.externals.joblib", "sklearn.externals.six"],
        "was removed in scikit-learn 0.23",
    ),
    *_paths("scikit-learn", "<0.24", ["sklearn.utils.testing"], "was removed in scikit-learn 0.24"),
    *_paths(
        "scikit-learn",
        "<1.2",
        [
            "sklearn.datasets.load_boston",
            "sklearn.metrics.plot_confusion_matrix",
            "sklearn.metrics.plot_roc_curve",
            "sklearn.metrics.plot_precision_recall_curve",
        ],
        "was removed in scikit-learn 1.2",
    ),
    *_paths(
        "scikit-learn",
        ">=1.0",
        [
            "sklearn.metrics.ConfusionMatrixDisplay.from_estimator",
            "sklearn.metrics.ConfusionMatrixDisplay.from_predictions",
            "sklearn.metrics.RocCurveDisplay.from_estimator",
        ],
        "was added in scikit-learn 1.0",
    ),
    *_paths("scikit-learn", ">=1.3", ["sklearn.preprocessing.TargetEncoder"], "was added in scikit-learn 1.3"),
    Rule(
        "scikit-learn",
        "keyword",
        "sklearn.preprocessing.OneHotEncoder",
        "<1.4",
        "`OneHotEncoder(sparse=...)` was removed in scikit-learn 1.4 (use sparse_output)",
        keyword="sparse",
    ),
    Rule(
        "scikit-learn",
        "keyword",
        "sklearn.preprocessing.OneHotEncoder",
        ">=1.2",
        "`OneHotEncoder(sparse_output=...)` was added in scikit-learn 1.2",
        keyword="sparse_output",
    ),
    Rule(
        "scikit-learn",
        "keyword",
        "sklearn.set_config",
        ">=1.2",
        "`set_config(transform_output=...)` was added in scikit-learn 1.2",
        keyword="transform_output",
    ),
    # ---------------- scipy ----------------
    *_paths("scipy", "<1.2", ["scipy.misc.imread", "scipy.misc.imsave"], "was removed in SciPy 1.2"),
    *_paths("scipy", "<1.3", ["scipy.misc.imresize"], "was removed in SciPy 1.3"),
    *_paths(
        "scipy",
        "<1.14",
        ["scipy.integrate.simps", "scipy.integrate.trapz", "scipy.integrate.cumtrapz"],
        "was removed in SciPy 1.14",
    ),
    # ---------------- tensorflow ----------------
    *_paths(
        "tensorflow",
        "<2.0",
        ["tensorflow.Session", "tensorflow.placeholder", "tensorflow.contrib"],
        "is TensorFlow 1.x API (removed in 2.0)",
    ),
    # ---------------- pydantic ----------------
    *_paths("pydantic", "<2.0", ["pydantic.BaseSettings"], "moved to pydantic-settings in pydantic 2.0"),
    *_paths(
        "pydantic",
        ">=2.0",
        ["pydantic.field_validator", "pydantic.model_validator", "pydantic.ConfigDict", "pydantic.computed_field"],
        "was added in pydantic 2.0",
    ),
    Rule("pydantic", "method", "model_dump", ">=2.0", "`.model_dump()` was added in pydantic 2.0", gate="pydantic"),
    Rule(
        "pydantic",
        "method",
        "model_validate",
        ">=2.0",
        "`.model_validate()` was added in pydantic 2.0",
        gate="pydantic",
    ),
    # ---------------- SQLAlchemy ----------------
    *_paths(
        "sqlalchemy",
        ">=2.0",
        ["sqlalchemy.orm.DeclarativeBase", "sqlalchemy.orm.Mapped", "sqlalchemy.orm.mapped_column"],
        "was added in SQLAlchemy 2.0",
    ),
    # ---------------- matplotlib / networkx / Pillow ----------------
    *_paths("matplotlib", "<3.9", ["matplotlib.cm.get_cmap"], "was removed in matplotlib 3.9"),
    *_paths(
        "networkx", "<3.0", ["networkx.from_numpy_matrix", "networkx.to_numpy_matrix"], "was removed in NetworkX 3.0"
    ),
    *_paths(
        "Pillow",
        "<10.0",
        ["PIL.Image.ANTIALIAS", "PIL.Image.LINEAR", "PIL.Image.CUBIC"],
        "was removed in Pillow 10.0 (use Image.Resampling)",
    ),
    *_paths("Pillow", ">=9.1", ["PIL.Image.Resampling"], "was added in Pillow 9.1"),
    Rule(
        "Pillow",
        "method",
        "textsize",
        "<10.0",
        "`ImageDraw.textsize()` was removed in Pillow 10 (use textbbox)",
        gate="PIL",
    ),
    # ndarray.itemset still exists after 2.0 but only raises, so the generator thinks it's there.
    Rule("numpy", "method", "itemset", "<2.0", "`.itemset()` was removed in NumPy 2.0 (use a[i] = v)", gate="numpy"),
]


# First release of each library built against NumPy 2. Anything older was compiled
# against NumPy 1.x and fails on import under NumPy 2 ("numpy.dtype size changed"),
# and its metadata doesn't say so, so uv happily pairs scikit-learn 1.1 with numpy 2.4.
NUMPY2_READY: dict[str, str] = {
    "scikit-learn": "1.4.2",
    "scipy": "1.13.0",
    "pandas": "2.2.2",
    "matplotlib": "3.8.4",
    "scikit-image": "0.23.0",
    "statsmodels": "0.14.2",
    "h5py": "3.11.0",
    "pyarrow": "16.0.0",
    "shapely": "2.0.4",
    "astropy": "6.1.0",
    "opencv-python": "4.10.0.84",
    "torch": "2.3.0",  # older ones import, but every tensor <-> array conversion fails
}


# Old library releases ship no wheels for newer Pythons. If a package is capped
# below `before`, Python must stay below `python_upper` or uv falls back to a
# source build (which usually fails). Format: package -> [(before, python_upper)].
# Long-term this table should be generated from PyPI wheel tags instead of curated.
PYTHON_CAPS: dict[str, list[tuple[str, str]]] = {
    "numpy": [("1.24", "3.12"), ("2.0", "3.13")],
    "pandas": [("2.0", "3.12")],
    "scikit-learn": [("1.2", "3.12")],
    "scipy": [("1.14", "3.13")],
    "Pillow": [("10.0", "3.12")],
    "matplotlib": [("3.9", "3.13")],
    "tensorflow": [("2.0", "3.8")],
}
