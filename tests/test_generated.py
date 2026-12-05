import textwrap

from depsense.analyzer import analyze_source
from depsense.generated import _rules_from, all_rules, builtin_names
from depsense.knowledge import RULES
from depsense.resolve import resolve


def py(code):
    return resolve(analyze_source(textwrap.dedent(code))).python.specifier


def test_generated_rules_load_and_extend_curated():
    rules = all_rules()
    assert len(rules) > len(RULES) + 500
    assert {"ExceptionGroup", "anext", "aiter"} <= builtin_names()


def test_generated_stdlib_rules():
    assert py("import sys\nsys.stdlib_module_names\n") == ">=3.10"
    assert py("from dataclasses import dataclass\n@dataclass(kw_only=True)\nclass A: ...\n") == ">=3.10"
    assert py("import imp\n") == "<3.12"
    assert py("import asyncio\nasyncio.TaskGroup\n") == ">=3.11"


def test_builtins_are_resolved():
    assert py("async def f(it):\n    return await anext(it)\n") == ">=3.10"
    assert py("for a, b in zip([1], [2], strict=True):\n    pass\n") == ">=3.10"
    assert py("try:\n    pass\nexcept ExceptionGroup:\n    pass\n") == ">=3.11"


def test_shadowed_builtins_are_ignored():
    code = """
    def anext(it):
        return next(it)

    anext(iter([1]))
    """
    assert py(code) == ""
    assert py("from mylib import anext\nanext(x)\n") == ""


def test_curated_rule_wins_over_generated_duplicate():
    reasons = [r.reason for r in all_rules() if r.match == "itertools.batched" and r.kind == "path"]
    assert reasons == ["`itertools.batched` was added in Python 3.12"]


def test_unsampled_releases_keep_bounds_safe():
    # 2.0 .. 2.7 didn't install when the data was generated.
    d = {
        "target": "pkg",
        "kind": "package",
        "versions": ["1.9", "1.10", "2.8", "2.9"],
        "unsampled": ["2.0", "2.7"],
        "paths": {"pkg.new_api": [2, 3], "pkg.old_api": [0, 1], "pkg.later": [3, 3]},
    }
    rules = {r.match: r for r in _rules_from(d)}
    assert rules["pkg.new_api"].spec == ">=2.8"
    assert "not checked" in rules["pkg.new_api"].reason and "added in" not in rules["pkg.new_api"].reason
    # Might already be gone in 2.0, so cap below the first unchecked release.
    assert rules["pkg.old_api"].spec == "<2.0"
    assert rules["pkg.later"].spec == ">=2.9"
    assert rules["pkg.later"].reason.endswith("was added in pkg 2.9")
