"""Dump the public API of a package (or the stdlib) as JSON.

Runs inside the environment being measured, on any Python from 3.8 up, so it
avoids newer syntax. Usage:

    python introspect.py stdlib            # every stdlib module this interpreter has
    python introspect.py package numpy     # numpy plus its public submodules (depth 1)

Output (stdout, one JSON object):
    {"python": "3.12.4", "paths": [...], "modules": [...], "classes": [...],
     "kwargs": {path: [names] or null}}

``paths`` lists module attributes ("numpy.trapezoid") and class members
("pandas.DataFrame.iteritems"). ``kwargs`` maps callables to the keyword
names they accept; null means the callable takes **kwargs (so a missing
name proves nothing).
"""

import contextlib
import importlib
import inspect
import io
import json
import pkgutil
import sys
import warnings

STDLIB_SKIP = {
    "antigravity",
    "this",
    "idlelib",
    "turtle",
    "turtledemo",
    "tkinter",
    "test",
    "lib2to3",
    "pydoc_data",
    "ensurepip",
    "venv",
    "__phello__",
    "__hello__",
    "_pydev_bundle",
    "msilib",
    "winreg",
    "winsound",
    "msvcrt",
    "_winapi",
    "nt",
    "ntpath",
    "nturl2path",
    "_msi",
    "_overlapped",
    "curses",
    "readline",
    "dbm",
    "sqlite3",
    "ssl",
    "ctypes",
    "multiprocessing",
    "concurrent",
    "xxsubtype",
    "xxlimited",
    "xxlimited_35",
}
BUILTIN_TYPES = [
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
    "slice",
    "object",
    "type",
]
SUBMODULE_SKIP = {"tests", "test", "testing", "conftest", "setup", "version", "compat", "core"}


def public(name):
    return not name.startswith("_")


def kwargs_of(obj):
    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError):
        return None, False
    names = []
    for p in sig.parameters.values():
        if p.kind == p.VAR_KEYWORD:
            return None, True
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and public(p.name) and p.name != "self":
            names.append(p.name)
    return names, True


def module_names(mod):
    # Everything accessible, not just __all__: a release that adds __all__ shouldn't look like it removed names.
    names = set(n for n in dir(mod) if public(n))
    names |= set(n for n in (getattr(mod, "__all__", None) or []) if public(n))
    names = sorted(names)
    out = []
    for n in names:
        try:
            v = getattr(mod, n)
        except Exception:
            continue
        # Skip re-exported modules (``os.sys``).
        if inspect.ismodule(v):
            continue
        # Another package's object (``scipy.interp`` was numpy's) still counts as present, so a
        # function scipy later defines itself doesn't look newly added. We just don't walk it.
        owner = getattr(v, "__module__", None)
        foreign = bool((inspect.isclass(v) or inspect.isfunction(v)) and owner and not _same_root(owner, mod.__name__))
        out.append((n, v, foreign))
    return out


def _same_root(owner, modname):
    root = modname.split(".")[0]
    return owner.split(".")[0].lstrip("_") == root.lstrip("_") or owner in ("builtins",)


def walk(mod, prefix, paths, kwargs, own_root, modules, classes):
    paths.add(prefix)
    modules.add(prefix)
    for name, value, foreign in module_names(mod):
        path = prefix + "." + name
        paths.add(path)
        if foreign:
            continue
        if callable(value):
            ks, ok = kwargs_of(value)
            if ok:
                kwargs[path] = ks
        if inspect.isclass(value) and (getattr(value, "__module__", "") or "").split(".")[0].lstrip("_") == own_root:
            classes.add(path)
            # dir(), not vars(): a method moved to a base class must not look removed.
            for member in _members(value):
                if public(member):
                    paths.add(path + "." + member)


def _members(cls):
    try:
        return [m for m in dir(cls) if public(m)]
    except Exception:
        return []


def import_quiet(name):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return importlib.import_module(name)


def stdlib():
    paths, kwargs, modules, classes = set(), {}, set(), set()
    names = getattr(sys, "stdlib_module_names", None)
    if names is None:  # 3.8/3.9: fall back to a list from the newest Python, passed on stdin
        names = json.loads(sys.stdin.read())
    for name in sorted(names):
        if not public(name) or name in STDLIB_SKIP:
            continue
        try:
            mod = import_quiet(name)
        except Exception:
            continue
        walk(mod, name, paths, kwargs, name.lstrip("_"), modules, classes)
    import builtins

    for name in dir(builtins):
        if public(name):
            paths.add("builtins." + name)
            obj = getattr(builtins, name)
            if callable(obj):
                ks, ok = kwargs_of(obj)
                if ok:
                    kwargs["builtins." + name] = ks
    modules.add("builtins")
    for t in BUILTIN_TYPES:
        classes.add("builtins." + t)
        for member in _members(getattr(builtins, t)):
            if public(member):
                paths.add("builtins." + t + "." + member)
    return paths, kwargs, modules, classes


def package(top):
    paths, kwargs, modules, classes = set(), {}, set(), set()
    broken = {}  # submodules that exist on disk but failed to import: name -> error
    mod = import_quiet(top)
    walk(mod, top, paths, kwargs, top, modules, classes)
    for info in pkgutil.iter_modules(getattr(mod, "__path__", []) or []):
        if not public(info.name) or info.name in SUBMODULE_SKIP:
            continue
        name = top + "." + info.name
        try:
            sub = import_quiet(name)
        except BaseException as e:  # SystemExit from some backends, too
            broken[name] = (type(e).__name__ + ": " + str(e))[:200]
            continue
        walk(sub, name, paths, kwargs, top, modules, classes)
    return paths, kwargs, modules, classes, broken


def main():
    kind = sys.argv[1]
    if kind == "stdlib":
        paths, kwargs, modules, classes = stdlib()
        broken = {}
    else:
        paths, kwargs, modules, classes, broken = package(sys.argv[2])
    print(
        json.dumps(
            {
                "python": sys.version.split()[0],
                "paths": sorted(paths),
                "modules": sorted(modules),
                "classes": sorted(classes),
                "kwargs": kwargs,
                "broken": broken,
            }
        )
    )


if __name__ == "__main__":
    main()
