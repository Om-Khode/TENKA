"""Host-only packages are refused by the code sandbox's import check.

Rule: a package TENKA installs only for its own host process is not importable
by generated code, at any tier, in any import form, on either scan path.

Every test here calls the scanning functions only. Nothing is executed.
"""

import pytest

from assistant.code_executor import sandbox
from assistant.code_executor.sandbox import (
    _ast_scan,
    _import_violation,
    _regex_scan_fallback,
)


# Named literally rather than read from `_HOST_ONLY_PACKAGES`, so removing an
# entry from the set turns its cases red instead of silently dropping them.
HOST_ONLY = ["PySide6", "shiboken6"]

REFUSAL = "host-only package"

# Code that fails `ast.parse`, so `_ast_scan` takes the regex fallback.
BROKEN = "\nprint((\n"


def _forms(pkg: str) -> list[str]:
    return [
        f"import {pkg}",
        f"import {pkg} as q",
        f"import {pkg}.sub",
        f"import {pkg}.sub as q",
        f"import os, {pkg}",
        f"from {pkg} import thing",
        f"from {pkg}.sub import thing",
        f"from {pkg}.sub import thing as q",
        f"import {pkg.lower()}",
        f"import {pkg.upper()}",
    ]


CASES = [(pkg, code) for pkg in HOST_ONLY for code in _forms(pkg)]


# ─── The AST path ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tier", [1, 2, 3])
@pytest.mark.parametrize("pkg,code", CASES)
def test_the_ast_scan_refuses_a_host_only_package(pkg, code, tier):
    out = _ast_scan(code + "\n", tier=tier)
    assert out is not None and REFUSAL in out, (code, tier, out)


@pytest.mark.parametrize("pkg", HOST_ONLY)
def test_an_import_nested_in_a_function_is_refused(pkg):
    code = f"def f():\n    import {pkg}\n    return {pkg}\nf()\n"
    out = _ast_scan(code, tier=2)
    assert out is not None and REFUSAL in out, out


@pytest.mark.parametrize("pkg", HOST_ONLY)
def test_an_import_guarded_by_try_is_refused(pkg):
    code = f"try:\n    import {pkg}\nexcept ImportError:\n    pass\n"
    out = _ast_scan(code, tier=2)
    assert out is not None and REFUSAL in out, out


@pytest.mark.parametrize("pkg", HOST_ONLY)
def test_the_import_check_itself_refuses_a_host_only_package(pkg):
    for tier in (1, 2, 3):
        out = _import_violation(f"{pkg}.sub", tier)
        assert out is not None and REFUSAL in out, (tier, out)


# ─── The regex fallback ──────────────────────────────────────────────────────

@pytest.mark.parametrize("tier", [1, 2])
@pytest.mark.parametrize("pkg,code", CASES)
def test_the_regex_fallback_refuses_a_host_only_package(pkg, code, tier):
    source = code + BROKEN
    out = _ast_scan(source, tier=tier)
    assert out is not None and REFUSAL in out, (code, tier, out)


@pytest.mark.parametrize("pkg", HOST_ONLY)
def test_the_regex_fallback_refuses_an_import_after_a_semicolon(pkg):
    source = f"x = 1; import {pkg}" + BROKEN
    out = _regex_scan_fallback(source, tier=2)
    assert out is not None and REFUSAL in out, out


def test_the_fallback_is_actually_taken_for_the_broken_source():
    """Guard against a walk over nothing: if BROKEN ever parsed, every fallback
    case above would be measuring the AST path instead."""
    with pytest.raises(SyntaxError):
        compile("import json" + BROKEN, "<t>", "exec")


# ─── Dynamic forms the sandbox already refuses outright ──────────────────────
# These are pinned, not caused, by the host-only list: `__import__` and
# `importlib` are refused for every module. They stay here so a later change to
# those rules cannot reopen the host-only packages unnoticed.

@pytest.mark.parametrize("pkg", HOST_ONLY)
def test_a_dynamic_import_of_a_host_only_package_is_refused(pkg):
    for code in (f"__import__('{pkg}')\n",
                 f"import importlib\nimportlib.import_module('{pkg}')\n"):
        assert _ast_scan(code, tier=2) is not None, code


# ─── Controls: nothing else became stricter ──────────────────────────────────

def test_the_host_only_list_is_not_empty():
    assert sandbox._HOST_ONLY_PACKAGES, "walked nothing"


@pytest.mark.parametrize("module", sorted(sandbox._TIER2_ALLOWED_MODULES))
def test_every_tier2_allowed_module_is_still_admitted(module):
    assert _ast_scan(f"import {module}\n", tier=2) is None, module


@pytest.mark.parametrize("code", [
    "import spotipy",
    "from googleapiclient.discovery import build",
    "import docx",
    "import psutil",
    "import requests",
    "import pyside6_helpers",
    "import shiboken6x",
    "from mypkg.pyside6 import thing",
    "x = 'PySide6'",
])
def test_unrelated_third_party_imports_are_still_admitted(code):
    assert _ast_scan(code + "\n", tier=2) is None, code


def test_the_regex_fallback_still_admits_an_unrelated_package():
    assert _regex_scan_fallback("import spotipy" + BROKEN, tier=2) is None


def test_tier1_scan_is_otherwise_unchanged():
    assert _ast_scan("import math\nimport json\n", tier=1) is None
    out = _ast_scan("import socket\n", tier=1)
    assert out is not None and "Tier 1" in out, out
