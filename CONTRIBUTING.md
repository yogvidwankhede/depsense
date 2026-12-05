# Contributing to depsense

Thanks for helping out. Bug reports with a small script that shows the problem are the most useful thing you can send.

## Setup

You need [uv](https://docs.astral.sh/uv/).

```
git clone https://github.com/yogvidwankhede/depsense
cd depsense
uv sync
uv run pytest
```

Before opening a PR:

```
uvx ruff check src tests tools
uvx ruff format src tests tools
uv run pytest
```

CI runs the same on Linux, macOS and Windows for Python 3.10 to 3.15.

## How it fits together

| File | What it does |
|---|---|
| `src/depsense/analyzer.py` | Walks the AST: imports, resolved API paths (`np.float` → `numpy.float`), keyword args, syntax features |
| `src/depsense/knowledge.py` | Hand-written rules, import → PyPI name map, removed stdlib modules |
| `src/depsense/generated.py` | Loads the generated rules in `src/depsense/data/*.json` |
| `src/depsense/resolve.py` | Turns analysis + rules into version ranges, merges files, applies PyPI caps |
| `src/depsense/pypi.py` | Reads wheel tags from the PyPI JSON API to find which Pythons a release supports |
| `src/depsense/sources.py` | Notebooks and project folders |
| `src/depsense/bench.py`, `suggest.py` | Benchmarking and faster-library suggestions |
| `tools/genrules.py` | Regenerates `src/depsense/data/` by diffing real releases |
| `tools/evaluate.py` | Accuracy check against example code from old library releases |

## Adding a rule by hand

Most rules are generated. Write one by hand when the generator can't see the change: a builtin whose signature older Pythons don't expose, a renamed keyword, or anything where a clearer message helps. Add it to `RULES` in `knowledge.py`:

```python
Rule("pandas", "keyword", "pandas.read_csv", "<2.0", "`read_csv(squeeze=...)` was removed in pandas 2.0", keyword="squeeze"),
```

A hand-written rule replaces a generated one for the same name and direction. Add a test in `tests/`.

## Regenerating rules

```
uv run python tools/genrules.py stdlib          # Python 3.8 .. 3.15
uv run python tools/genrules.py numpy pandas    # libraries listed in PACKAGES
uv run python tools/genrules.py all
```

It installs the latest patch of every minor release in throwaway uv environments, dumps the public API with `tools/introspect.py`, and keeps only the names that changed. Raw dumps are cached in `tools/.cache/` (git-ignored). Old releases without arm64 macOS wheels can only be sampled on Linux: run the **Generate rules** workflow from the Actions tab (it pushes a `rules/linux-<run id>` branch to open a PR from). To add a library, add it to `PACKAGES` in `tools/genrules.py` with its import name and the oldest minor version worth sampling.

## Measuring accuracy

```
uv run python tools/evaluate.py path/to/corpus --out report.md
```

The corpus is one folder per source (`sklearn-0.22.2/`, ...) holding scripts written for that release. Scripts are parsed, never executed.

## Releasing

1. Move the `CHANGELOG.md` entry from "unreleased" to a date, and bump `version` in `pyproject.toml` and `__version__` in `src/depsense/__init__.py`.
2. Commit, then tag and push: `git tag v0.1.0 && git push origin v0.1.0`.
3. `.github/workflows/release.yml` runs the tests, builds, and publishes to PyPI with trusted publishing (no token in the repo).

One-time setup before the first release: on PyPI, add a pending trusted publisher for project `depsense` with owner `yogvidwankhede`, repository `depsense`, workflow `release.yml` and environment `pypi`; and on GitHub, create an environment named `pypi` (Settings → Environments).
