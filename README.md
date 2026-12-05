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
```

`--high-only` skips the guess-y rules (ones that match on a method name like `.iteritems()` instead of a fully resolved `module.attr` path).

## What it detects

- **Packages**: absolute imports minus stdlib and local modules, with import→PyPI name mapping (`cv2` → `opencv-python`, `sklearn` → `scikit-learn`, ...).
- **Library versions**: APIs that were added or removed in specific releases (numpy, pandas, scikit-learn, scipy, pydantic, SQLAlchemy, Pillow, matplotlib, networkx, tensorflow), resolved through import aliases, so `np.float` and `from numpy import float` both count. Some rules look at keyword arguments, like `read_csv(error_bad_lines=...)`.
- **Python version**: syntax (walrus, `match`, `except*`, `type` aliases, generics `[T]`, t-strings, ...), stdlib additions (`tomllib`, `itertools.batched`, ...), and stdlib removals (`distutils`, `imp`, `collections.Mapping`, ...).
- **Cross constraints**: an old library pins Python too, e.g. `numpy<1.24` has no wheels past 3.11.
- **Conflicts**: if the code needs `numpy>=2.0` in one place and `<1.24` in another, it says so and points to both lines.

## Development

```
uv sync
uv run pytest
```

Rules live in `src/depsense/knowledge.py`. Each rule carries the reason shown to the user, so adding one is a one-liner.

## Known gaps / next up

- Rules are hand-curated. The plan is to generate them by diffing library APIs across releases.
- `PYTHON_CAPS` should come from PyPI wheel tags, not a hand-written table.
- Method calls on unknown objects (`df.append`) can't be resolved without type inference.
- Benchmarking a script across Python/library combinations to suggest the fastest one.
