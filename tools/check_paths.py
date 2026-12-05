"""Inside a target environment: report which dotted API paths don't exist.

Reads {"script": ["pkg.mod.attr", ...], ...} as JSON on stdin and prints
{"script": ["missing.path", ...], ...}. Only imports modules and looks up
attributes; it never runs the scripts themselves. Works on Python 3.8+.
"""

import contextlib
import importlib
import io
import json
import sys
import warnings


def exists(path, cache):
    if path in cache:
        return cache[path]
    parts = path.split(".")
    obj = None
    i = len(parts)
    while i > 0:  # longest importable module prefix
        name = ".".join(parts[:i])
        try:
            with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()):
                warnings.simplefilter("ignore")
                obj = importlib.import_module(name)
            break
        except Exception:
            i -= 1
    if obj is None:
        cache[path] = False
        return False
    ok = True
    for attr in parts[i:]:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                obj = getattr(obj, attr)
        except Exception:
            ok = False
            break
    cache[path] = ok
    return ok


def main():
    todo = json.loads(sys.stdin.read())
    cache = {}
    out = {script: [p for p in paths if not exists(p, cache)] for script, paths in todo.items()}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
