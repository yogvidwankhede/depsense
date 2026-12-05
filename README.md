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
```

Options go anywhere; arguments meant for your script go after `--`:
`depsense run script.py -- --input data.csv`.

`--high-only` skips the guess-y rules (ones that match on a method name like `.iteritems()` instead of a fully resolved `module.attr` path).

## What it detects

- **Packages**: absolute imports minus stdlib and local modules, with import→PyPI name mapping (`cv2` → `opencv-python`, `sklearn` → `scikit-learn`, ...).
- **Library versions**: APIs that were added or removed in specific releases (numpy, pandas, scikit-learn, scipy, pydantic, SQLAlchemy, Pillow, matplotlib, networkx, tensorflow), resolved through import aliases, so `np.float` and `from numpy import float` both count. Some rules look at keyword arguments, like `read_csv(error_bad_lines=...)`.
- **Python version**: syntax (walrus, `match`, `except*`, `type` aliases, generics `[T]`, t-strings, ...), stdlib additions (`tomllib`, `itertools.batched`, ...), and stdlib removals (`distutils`, `imp`, `collections.Mapping`, ...).
- **Cross constraints**: an old library pins Python too. depsense asks PyPI which release uv will actually install and which CPython versions that release has wheels for, so `numpy<1.24` resolves to 1.23.5 and caps Python at `<3.12`. Responses are cached for a day in `~/.cache/depsense`. With `--offline`, or if PyPI can't be reached, it falls back to a small built-in table.
- **Conflicts**: if the code needs `numpy>=2.0` in one place and `<1.24` in another, it says so and points to both lines.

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

## Development

```
uv sync
uv run pytest
```

Rules live in `src/depsense/knowledge.py`. Each rule carries the reason shown to the user, so adding one is a one-liner.

## Known gaps / next up

- Rules are hand-curated. The plan is to generate them by diffing library APIs across releases.
- Method calls on unknown objects (`df.append`) can't be resolved without type inference.
- Bench whole projects, not just single scripts, and let you mark the function to time.
- Suggest faster libraries (e.g. `json` → `orjson`) and verify the suggestion with `bench`.
