# depsense

Figure out which Python version and which library versions a script actually needs, by reading the code.

I kept running into old scripts that broke because `np.float` is gone, or `load_boston` was removed, or the code used `match` and I was on 3.9. Pinning everything by hand got old, so this reads the code and works it out.

```
$ depsense scan examples/legacy_numpy.py
Python: <3.12
    <3.12    line 3: scikit-learn<1.2 has no wheels for Python 3.12+
    <3.12    line 6: numpy<1.24 has no wheels for Python 3.12+

Packages:
  numpy<1.24       (import numpy, line 1)
      <1.24    line 6: `numpy.float` was removed in NumPy 1.24 (use the builtin type)
      <2.0     line 7: `numpy.NaN` was removed in NumPy 2.0
  scikit-learn<1.2 (import sklearn, line 3)
      <1.2     line 3: `sklearn.datasets.load_boston` was removed in scikit-learn 1.2
  ...
```

## Commands

```
depsense scan script.py            # explain what it needs and why
depsense scan script.py --json     # same, machine readable
depsense pin  script.py            # write a PEP 723 "# /// script" block into the file
depsense run  script.py [args]     # run it with uv in an environment that fits
depsense run --dry-run script.py   # just print the uv command
depsense bench script.py           # time it across Python/library versions
depsense suggest script.py         # faster libraries and patterns for this code
depsense suggest script.py --verify  # ...and measure the drop-in swaps on your script
```

It also takes notebooks and whole folders:

```
depsense scan analysis.ipynb       # code cells only; %magics and !shell lines are ignored
depsense run  analysis.ipynb       # open it in JupyterLab with matching versions
depsense scan myproject/ --exclude tests --exclude "legacy/*"
depsense pin  myproject/           # writes myproject/requirements.txt
```

Locations in reports point to `src/app/util.py:12` or `analysis.ipynb cell 3, line 2`. Folder scans skip virtualenvs, build output and hidden directories, treat the project's own modules (flat or `src/` layout) as local, and list files that don't parse as warnings instead of stopping.

Options go anywhere; arguments meant for your script go after `--`:
`depsense run script.py -- --input data.csv`.

`--high-only` skips the guess-y rules (ones that match on a method name like `.iteritems()` instead of a fully resolved `module.attr` path).

## What it detects

- **Packages**: absolute imports minus stdlib and local modules, with import→PyPI name mapping (`cv2` → `opencv-python`, `sklearn` → `scikit-learn`, ...).
- **Library versions**: APIs that were added or removed in specific releases of 19 libraries (numpy, pandas, scikit-learn, scipy, torch, tensorflow, transformers, httpx, ... see below), resolved through import aliases, so `np.float` and `from numpy import float` both count. Some rules look at keyword arguments, like `read_csv(error_bad_lines=...)`.
- **Python version**: syntax (walrus, `match`, `except*`, `type` aliases, generics `[T]`, t-strings, ...), stdlib additions (`tomllib`, `itertools.batched`, ...), and stdlib removals (`distutils`, `imp`, `collections.Mapping`, ...).
- **Cross constraints**: an old library pins Python too. depsense asks PyPI which release uv will actually install and which CPython versions that release has wheels for, so `numpy<1.24` resolves to 1.23.5 and caps Python at `<3.12`. Responses are cached for a day in `~/.cache/depsense`. With `--offline`, or if PyPI can't be reached, it falls back to a small built-in table.
- **Optional imports**: `try: import ujson / except ImportError: import json` is treated as either-or, so a Python 2 fallback like `cStringIO` doesn't cap anything.
- **Conflicts**: if the code needs `numpy>=2.0` in one place and `<1.24` in another, it says so and points to both lines.

## Where the rules come from

Most rules are generated, not written by hand. `tools/genrules.py` installs the latest patch of every minor release of a library (and every Python from 3.8 to 3.15) in throwaway uv environments, records the public API of each one (module attributes, class members including inherited ones, and the keyword arguments each callable accepts), and diffs consecutive releases. A name that appears in numpy 2.0 becomes `numpy>=2.0`; a keyword that disappears from `read_csv` in pandas 2.0 becomes `pandas<2.0`. Only names that changed are stored, in `src/depsense/data/`.

The generator skips anything it can't be sure about: modules that imported in some releases but not others, keywords of callables whose signature isn't visible everywhere, and member names that also exist in the standard library. Hand-written rules in `knowledge.py` cover what the generator can't see and replace generated rules for the same name, since their messages are clearer.

Current data: the stdlib (3.8 to 3.15) plus numpy (from 1.17), pandas (1.0), scikit-learn (0.22), scipy (1.4), matplotlib (3.1), pydantic (1.8), SQLAlchemy (1.3), networkx (2.4), Pillow (8.0), requests (2.20), httpx (0.18), opencv-python (4.1), seaborn (0.9), statsmodels (0.10), scikit-image (0.16), plotly (4.0), transformers (4.10), torch (1.13; older builds don't load on current Linux) and tensorflow (2.4). Library data is generated on Linux by the **Generate rules** workflow, since many older releases have no Apple Silicon wheels. Each release is installed with dependencies from its own era (`uv --exclude-newer`), so a submodule doesn't fail to import just because the scipy next to it is years newer. Submodules that still fail to import are skipped rather than read as missing. If a release in the middle can't be installed, rules next to it keep a safe bound and say which versions weren't checked.

## How well it works

`tools/evaluate.py` takes the example galleries shipped with old releases (scikit-learn 0.22.2 and 0.24.2, matplotlib 3.3.4, networkx 2.4), resolves each script with depsense, builds that environment with uv, and checks that every library API the script references actually exists there. Scripts are never executed. The baseline is what you get from a plain `pip install` today: the latest versions on Python 3.12.

| examples from | scripts | baseline | depsense |
|---|---|---|---|
| scikit-learn 0.22.2 | 252 | 204 (81%) | 233 (92%) |
| scikit-learn 0.24.2 | 270 | 239 (89%) | 255 (94%) |
| matplotlib 3.3.4 | 509 | 425 (83%) | 436 (86%) |
| networkx 2.4 | 51 | 44 (86%) | 45 (88%) |
| **total** | 1082 | 912 (84%) | **969 (90%)** |

depsense fixed 58 scripts the baseline breaks. The one it "breaks" is a platform artifact: it correctly pins `matplotlib<3.5` (the script uses `SpanSelector(rectprops=...)`, removed in 3.5), and 3.4.3 has wheels for Linux, Windows and Intel Macs but not the Apple Silicon machine the check ran on. Most of what's left fails both ways, usually methods on objects whose type depsense can't infer. The first run of this check is what found the NumPy 2 binary break below, so it's worth rerunning after rule changes.

Old compiled libraries (scikit-learn before 1.4.2, matplotlib before 3.8.4, scipy, pandas, ...) were built against NumPy 1.x and crash on import under NumPy 2, and nothing in their metadata says so. When the code needs one of those, depsense also pins `numpy<2.0`.

## Benchmarking

```
$ depsense bench examples/bench_demo.py --python 3.11,3.12,3.13,3.14 --try "numpy==1.26.4" --repeat 3
 #  python    variant                 warm (median)      cold  vs best  packages
 1  3.11.15   numpy==1.26.4                 86.3 ms    1.41 s    x1.00  numpy==1.26.4
 2  3.12.13   numpy==1.26.4                 91.5 ms    1.50 s    x1.06  numpy==1.26.4
 3  3.11.15   detected                     132.5 ms  407.7 ms    x1.54  numpy==2.4.6
 ...
 -  python 3.13   numpy==1.26.4          SKIPPED skipped: numpy==1.26.4 has no wheels for Python 3.13
```

Each combination gets its own uv environment. The script runs once cold (imports included) and then `--repeat` more times warm in the same process; the ranking uses the warm median. Combinations PyPI says can't install from wheels are skipped up front instead of failing slowly in a source build. Gaps under 5% are reported as noise. `--pin` writes the winner into the script with exact versions.

Without `--python`, it tries every installed Python that fits the detected range (`uv python list --only-installed`).

Caveats: warm runs re-execute the whole script, so scripts with side effects (writing files, network calls) aren't good bench targets. Timings on a laptop are noisy, so use a bigger `--repeat` before trusting small differences.

## Suggestions

`depsense suggest` looks for code with a known faster alternative:

| Pattern | Suggestion | Auto-verified |
|---|---|---|
| `json.dumps/loads/dump/load` | orjson | yes |
| `asyncio.run(...)` | uvloop | yes |
| `pd.read_csv(...)` | `engine="pyarrow"` | yes, unless it uses options pyarrow lacks |
| `df.iterrows()` | vectorize / `itertuples()` / polars | no |
| `requests.get` in a loop | one `requests.Session()` | no |
| `list.pop(0)` in a loop | `collections.deque` | no |
| `s += "..."` in a loop | `"".join(parts)` | no |
| `difflib.SequenceMatcher` | rapidfuzz | no |
| `np.vectorize` | real array operations | no |

With `--verify`, each auto-verifiable swap is applied to a temp copy of the script (your file is never touched) and benchmarked against the original on the same Python. It also compares stdout from the first run, so a swap that changes behavior is flagged:

```
$ depsense suggest examples/slow_patterns.py --verify
...
Verified on Python 3.15.2, median of 5 warm runs:
  original               196.3 ms
  json-orjson             46.8 ms   4.19x faster, OUTPUT DIFFERS, check before switching
  asyncio-uvloop         197.9 ms   no real difference, same output
```

Here orjson is 4x faster, but it writes compact JSON, so the printed length changed. uvloop doesn't help because the script does no network I/O. Both are the kind of answer you only get by measuring on your own code.

## Development

```
uv sync
uv run pytest
```

Rules live in `src/depsense/knowledge.py`. Each rule carries the reason shown to the user, so adding one is a one-liner.

## Known gaps / next up

- More libraries, and submodules deeper than one level (`statsmodels.tsa.arima_model`).
- Method calls on unknown objects (`df.append`) can't be resolved without type inference.
- Bench whole projects, not just single scripts, and let you mark the function to time.
- More swaps (polars for simple pandas pipelines, msgspec, rapidfuzz rewrites) and an `--apply` that edits the file once you accept a suggestion.
