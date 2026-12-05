"""Generate depsense's API rules by diffing real releases.

    uv run python tools/genrules.py stdlib            # Python 3.8 ... 3.15
    uv run python tools/genrules.py numpy pandas ...   # libraries from PACKAGES
    uv run python tools/genrules.py all

For each release (latest patch of every minor version) it installs the package
in a throwaway uv environment, runs tools/introspect.py inside it, and caches
the raw API dump under tools/.cache/. Then it diffs consecutive releases and
writes src/depsense/data/<target>.json with only the names that changed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from depsense.pypi import PyPIClient  # noqa: E402

CACHE = ROOT / "tools" / ".cache"
DATA = ROOT / "src" / "depsense" / "data"
INTROSPECT = ROOT / "tools" / "introspect.py"
PYTHONS = ["3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14", "3.15"]

# PyPI name -> (import name, oldest minor version to sample)
PACKAGES: dict[str, tuple[str, str]] = {
    "numpy": ("numpy", "1.17"),
    "pandas": ("pandas", "1.0"),
    "scikit-learn": ("sklearn", "0.22"),
    "scipy": ("scipy", "1.4"),
    "matplotlib": ("matplotlib", "3.1"),
    "pydantic": ("pydantic", "1.8"),
    "sqlalchemy": ("sqlalchemy", "1.3"),
    "networkx": ("networkx", "2.4"),
    "Pillow": ("PIL", "8.0"),
    "requests": ("requests", "2.20"),
    "httpx": ("httpx", "0.18"),
    "opencv-python": ("cv2", "4.1"),
    "seaborn": ("seaborn", "0.9"),
    "statsmodels": ("statsmodels", "0.10"),
    "scikit-image": ("skimage", "0.16"),
    "plotly": ("plotly", "4.0"),
    "transformers": ("transformers", "4.10"),
    # Older torch binaries need an executable stack, which current glibc refuses to load.
    "torch": ("torch", "1.13"),
    "tensorflow": ("tensorflow", "2.4"),
}
# Optional dependencies a package's public submodules need (plotly.figure_factory needs numpy).
EXTRA_DEPS: dict[str, list[str]] = {
    "plotly": ["numpy", "pandas"],
}
# Packages whose own wheels are fine but which depend on sdist-only helpers (termcolor, clang).
ALLOW_BUILD = {"tensorflow"}
# No unresolved `.name` rules for these: their classes moved API to instance attributes
# (transformers 5's `tokenizer.eos_token`), so a "removed" member is often still there.
NO_ATTR_RULES = {"transformers", "torch", "tensorflow"}
# Extra uv flags per package. CPU-only torch wheels are ~200 MB instead of ~2 GB with CUDA.
INSTALL_FLAGS: dict[str, list[str]] = {
    "torch": ["--index", "https://download.pytorch.org/whl/cpu"],
}
BUILTIN_TYPES = {
    "str",
    "bytes",
    "bytearray",
    "int",
    "float",
    "complex",
    "list",
    "tuple",
    "dict",
    "set",
    "frozenset",
    "memoryview",
    "range",
}
GENERIC_METHODS = {"from_number"}  # plausible on user classes too; don't use as a Python-version signal
WIDESPREAD = 25  # a member change seen on this many classes at once came from a shared base class
MIN_ATTR_LEN = 5  # unresolved attribute rules: skip short, generic names


# ---------------------------------------------------------------- collection


def _run(cmd: list[str], stdin: str | None = None, timeout: int = 900) -> dict | None:
    return _run_ex(cmd, stdin, timeout)[0]


def _run_ex(cmd: list[str], stdin: str | None = None, timeout: int = 900) -> tuple[dict | None, str]:
    """(parsed JSON from the last stdout line, or None; last stderr line on failure)."""
    try:
        # Headless backend: old matplotlib picks Tk on import, which fails in uv's standalone Pythons.
        env = {**os.environ, "MPLBACKEND": "Agg"}
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s"
    err = ((p.stderr or "").strip().splitlines() or [""])[-1][:300]
    if p.returncode != 0:
        return None, err or f"exit code {p.returncode}"
    try:
        return json.loads(p.stdout.strip().splitlines()[-1]), ""
    except (json.JSONDecodeError, IndexError):
        return None, err or "no JSON on stdout"


def uv_python(version: str, extra: list[str] | None = None) -> list[str]:
    # --no-build: a release without wheels for this platform fails fast instead of compiling.
    cmd = ["uv", "run", "--no-project", "--isolated", "--managed-python", "--no-build", "--quiet", "--python", version]
    for e in extra or []:
        cmd += ["--with", e]
    return cmd


def collect_stdlib() -> dict[str, dict]:
    # 3.8/3.9 have no sys.stdlib_module_names. Give them 3.10's list (which still has modules
    # removed later, like distutils) plus the newest one.
    get = "import sys, json; print(json.dumps(sorted(sys.stdlib_module_names)))"
    names = set(_run([*uv_python("3.10"), "python", "-c", get], timeout=120) or [])
    names |= set(_run([*uv_python(PYTHONS[-1]), "python", "-c", get], timeout=120) or [])
    stdin = json.dumps(sorted(names))
    out = {}
    for v in PYTHONS:
        cached = CACHE / "stdlib" / f"{v}.json"
        if cached.exists():
            out[v] = json.loads(cached.read_text())
            continue
        data = _run([*uv_python(v), "python", str(INTROSPECT), "stdlib"], stdin=stdin)
        if data is None:
            print(f"  stdlib {v}: FAILED", file=sys.stderr)
            continue
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(data))
        out[v] = data
        print(f"  stdlib {v}: {len(data['paths'])} names", file=sys.stderr)
    return out


def minor_releases(client: PyPIClient, name: str, oldest: str) -> list[Version]:
    latest: dict[tuple[int, int], Version] = {}
    for r in client.releases(name):
        v = r.version
        if v.is_prerelease or v.is_devrelease or v < Version(oldest):
            continue
        key = (v.major, v.minor)
        if key not in latest or v > latest[key]:
            latest[key] = v
    return [latest[k] for k in sorted(latest)]


def pythons_for(client: PyPIClient, name: str, version: Version) -> list[str]:
    """Pythons to try for one release, newest first, limited to ones it has wheels for."""
    sup = client.python_support(name, f"=={version}")
    ok = [
        p
        for p in PYTHONS
        if (not sup.upper or Version(p) < Version(sup.upper)) and (not sup.lower or Version(p) >= Version(sup.lower))
    ]
    return list(reversed(ok))


def tries(pythons: list[str]) -> list[str]:
    """Newest two, then a few older ones: a pure-python release (pydantic 2.0) can still pin a
    compiled dependency (pydantic-core) that only has wheels for the Pythons of its day."""
    out = pythons[:2]
    out += [p for p in ("3.12", "3.10", "3.8") if p in pythons and p not in out]
    return out


def era(client: PyPIClient, name: str, version: Version) -> str | None:
    """A cutoff date for dependencies: ~3 months after this release was uploaded.

    Without it uv pairs scikit-learn 0.22 with a scipy from years later, and whole
    submodules fail to import, which looks exactly like they didn't exist yet."""
    rel = next((r for r in client.releases(name) if r.version == version), None)
    if rel is None or not rel.uploaded:
        return None
    when = datetime.fromisoformat(rel.uploaded.replace("Z", "+00:00")) + timedelta(days=90)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_one(client: PyPIClient, name: str, imp: str, version: Version) -> tuple[str, dict | None]:
    key = f"{version.major}.{version.minor}"
    cached = CACHE / name / f"{key}.json"
    if cached.exists():
        return key, json.loads(cached.read_text())
    cutoff = era(client, name, version)
    last_err = "no Python to try"
    for py in tries(pythons_for(client, name, version)):
        # Dependencies from the release's own era first. Then latest dependencies, and for
        # releases from before numpy 2, latest with numpy<2.
        attempts = [(["--exclude-newer", cutoff] if cutoff else [], [])]
        attempts += [([], []), ([], ["numpy<2"])]
        for flags, extra in attempts:
            if name == "numpy" and extra:
                continue
            cmd = uv_python(py, [f"{name}=={version}", *EXTRA_DEPS.get(name, []), *extra])
            if name in ALLOW_BUILD:
                cmd = [c for c in cmd if c != "--no-build"] + ["--no-build-package", name]
            flags = [*flags, *INSTALL_FLAGS.get(name, [])]
            data, err = _run_ex([*cmd[:2], *flags, *cmd[2:], "python", str(INTROSPECT), "package", imp])
            last_err = f"py{py}: {err}"
            if data is not None:
                data["release"] = str(version)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(json.dumps(data))
                how = " (deps as of release)" if "--exclude-newer" in flags else (" +numpy<2" if extra else "")
                print(f"  {name} {version} on {py}{how}: {len(data['paths'])} names", file=sys.stderr)
                for m, err in sorted(data.get("broken", {}).items()):
                    print(f"    could not import {m}: {err}", file=sys.stderr)
                return key, data
    print(f"  {name} {version}: FAILED on every Python (last error: {last_err})", file=sys.stderr)
    return key, None


def collect_package(client: PyPIClient, name: str) -> tuple[dict[str, dict], list[str]]:
    """Snapshots by minor version, plus the minor versions that couldn't be installed here."""
    imp, oldest = PACKAGES[name]
    versions = minor_releases(client, name, oldest)
    print(f"{name}: {len(versions)} minor releases ({versions[0]} .. {versions[-1]})", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda v: collect_one(client, name, imp, v), versions))
    return {k: d for k, d in results if d is not None}, [k for k, d in results if d is None]


# ---------------------------------------------------------------- diffing


def _block(present: list[bool]) -> tuple[int, int] | None:
    """(first, last) index if the True values are one contiguous run, else None."""
    idx = [i for i, p in enumerate(present) if p]
    if not idx or idx[-1] - idx[0] + 1 != len(idx):
        return None
    return idx[0], idx[-1]


def _owning_module(path: str, modules: set[str]) -> str | None:
    parts = path.split(".")
    for i in range(len(parts), 0, -1):
        cand = ".".join(parts[:i])
        if cand in modules:
            return cand
    return None


def diff(snapshots: dict[str, dict], builtin_members: set[str] | None = None) -> dict:
    versions = sorted(snapshots, key=Version)
    snaps = [snapshots[v] for v in versions]
    path_sets = [set(s["paths"]) for s in snaps]
    mod_sets = [set(s["modules"]) for s in snaps]
    all_modules = set().union(*mod_sets)
    n = len(versions)

    # A module that imported in a non-contiguous set of releases is flaky (optional deps): ignore it.
    mod_block = {m: _block([m in ms for ms in mod_sets]) for m in all_modules}
    # So is one that was on disk but failed to import somewhere (matplotlib.pyplot with no usable
    # backend): "failed to import" must not read as "didn't exist yet".
    for s in snaps:
        for m in s.get("broken", {}):
            mod_block[m] = None

    paths: dict[str, list[int]] = {}
    for path in sorted(set().union(*path_sets)):
        present = [path in ps for ps in path_sets]
        if all(present):
            continue
        b = _block(present)
        if b is None:
            continue
        mod = _owning_module(path, all_modules)
        mb = mod_block.get(mod) if mod else None
        if mod and mb is None:
            continue
        # Redundant with the module's own rule when it appears/disappears together with its module.
        if mod and mod != path and mb == b:
            continue
        # Same for a class member that comes and goes with its class: rules match by prefix, so
        # `transformers.BertModel` already covers `transformers.BertModel.from_pretrained`.
        parts = path.split(".")
        if any(paths.get(".".join(parts[:i])) == list(b) for i in range(len(parts) - 1, 0, -1)):
            continue
        paths[path] = list(b)

    # A method added to a base class shows up on every subclass at once (hundreds of model classes
    # in transformers). Those say nothing about any one class, so drop widespread member changes.
    classes_any = set().union(*(set(s["classes"]) for s in snaps))
    spread: dict[tuple[str, tuple[int, int]], list[str]] = {}
    for path, b in paths.items():
        owner, _, member = path.rpartition(".")
        if owner in classes_any:
            spread.setdefault((member, tuple(b)), []).append(path)
    for group in spread.values():
        if len(group) >= WIDESPREAD:
            for path in group:
                del paths[path]

    kwargs: dict[str, dict[str, list[int]]] = {}
    callables = set().union(*(s["kwargs"].keys() for s in snaps))
    for c in sorted(callables):
        exists = [c in ps for ps in path_sets]
        known = [c in s["kwargs"] and s["kwargs"][c] is not None for s in snaps]
        # Only trust keyword diffs where we know the signature everywhere the callable exists.
        if any(e and not k for e, k in zip(exists, known, strict=True)):
            continue
        names = set().union(*(set(s["kwargs"][c]) for s, k in zip(snaps, known, strict=True) if k))
        for kw in sorted(names):
            present = [k and kw in snaps[i]["kwargs"][c] for i, k in enumerate(known)]
            if all(p for p, e in zip(present, exists, strict=True) if e):
                continue
            b = _block(present)
            if b is None:
                continue
            first_exists = exists.index(True)
            last_exists = n - 1 - exists[::-1].index(True)
            # Appeared/disappeared together with the callable: the path rule covers it.
            if b == (first_exists, last_exists):
                continue
            kwargs.setdefault(c, {})[kw] = list(b)

    # Member names dropped from classes that still exist: usable as unresolved `.name` rules.
    # If the class itself moved or went private, its members only *look* removed, so skip those.
    owners = []  # per release: member name -> class paths that have it
    class_sets = []
    for s in snaps:
        classes = set(s["classes"])
        class_sets.append(classes)
        m: dict[str, set[str]] = {}
        for p in s["paths"]:
            cls, _, name = p.rpartition(".")
            if cls in classes:
                m.setdefault(name, set()).add(cls)
        owners.append(m)
    # Names the newest release still uses anywhere: `.n_components_` dropped from one class
    # is still a fitted attribute on dozens of others, so its removal proves nothing.
    still_used = {p.rsplit(".", 1)[-1] for p in snaps[-1]["paths"]}
    attrs: dict[str, list[int]] = {}
    for name in sorted(set().union(*owners)):
        if len(name) < MIN_ATTR_LEN or (builtin_members and name in builtin_members):
            continue
        # Trailing underscore = fitted/instance attribute (sklearn convention). dir(cls) can't
        # see those on other classes, so a removal from one class looks global when it isn't.
        if name.endswith("_") or name in still_used:
            continue
        # `.state`, `.delta`, `.column`: plain words show up on unrelated objects. Keep only
        # names distinctive enough to point at this library (snake_case, camelCase or long).
        if "_" not in name and name.islower() and len(name) < 9:
            continue
        b = _block([name in o for o in owners])
        if b is None or b[0] != 0 or b[1] == n - 1:
            continue  # only "removed" signals
        last_owners = owners[b[1]][name]
        if not any(c in class_sets[b[1] + 1] for c in last_owners):
            continue
        attrs[name] = list(b)

    return {"versions": versions, "paths": paths, "kwargs": kwargs, "attrs": attrs}


def common_names(stdlib: dict[str, dict]) -> set[str]:
    """Every name the stdlib uses anywhere (functions, classes, members). An unresolved `.name`
    that also exists in the stdlib (`.exists`, `.abspath`) says nothing about a library version."""
    out = set()
    for s in stdlib.values():
        out |= {p.rsplit(".", 1)[-1] for p in s["paths"]}
    return out


def stdlib_added_methods(stdlib: dict[str, dict]) -> dict[str, list[int]]:
    """Methods added to builtin types (str.removeprefix) whose name no stdlib class had before."""
    versions = sorted(stdlib, key=Version)
    member_sets = []
    for v in versions:
        s = stdlib[v]
        classes = set(s["classes"])
        member_sets.append({p.rsplit(".", 1)[1] for p in s["paths"] if p.rsplit(".", 1)[0] in classes})
    builtin_sets = [
        {
            p.rsplit(".", 1)[1]
            for p in stdlib[v]["paths"]
            if p.startswith("builtins.") and p.count(".") == 2 and p.split(".")[1] in BUILTIN_TYPES
        }
        for v in versions
    ]
    out = {}
    for name in sorted(set().union(*builtin_sets)):
        if name.startswith("_"):
            continue
        present = [name in ms for ms in member_sets]
        b = _block(present)
        if b and b[0] > 0 and b[1] == len(versions) - 1 and name not in GENERIC_METHODS:
            out[name] = [b[0], b[1]]
    return out


def write(target: str, kind: str, data: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    out = {"target": target, "kind": kind, **data}
    path = DATA / f"{target.lower()}.json"
    path.write_text(json.dumps(out, indent=0, sort_keys=True))
    counts = {k: len(v) for k, v in data.items() if isinstance(v, dict)}
    print(f"wrote {path.relative_to(ROOT)}: {counts}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+", help='"stdlib", package names from PACKAGES, or "all"')
    ns = ap.parse_args()
    targets = ["stdlib", *PACKAGES] if ns.targets == ["all"] else ns.targets
    client = PyPIClient()

    stdlib = collect_stdlib()
    builtins_members = common_names(stdlib)
    for t in targets:
        if t == "stdlib":
            data = diff(stdlib)
            data["attrs"] = {}  # stdlib "removed member" signals are too generic
            data["methods_added"] = stdlib_added_methods(stdlib)
            write("python", "python", data)
        else:
            snapshots, failed = collect_package(client, t)
            data = diff(snapshots, builtins_members)
            data["import"] = PACKAGES[t][0]
            if t in NO_ATTR_RULES:
                data["attrs"] = {}
            # Releases between sampled ones that didn't install (no wheels for this machine).
            # The loader uses them to keep bounds safe and messages honest around the gap.
            first, last = Version(data["versions"][0]), Version(data["versions"][-1])
            data["unsampled"] = sorted((v for v in failed if first < Version(v) < last), key=Version)
            write(t, "package", data)


if __name__ == "__main__":
    main()
