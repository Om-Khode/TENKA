"""sandbox.py — The text scan on generated code, and what its output may say.

The scan is an early, plain refusal. It is not what keeps a script contained:
that is `win_sandbox`, which `runner` puts around every run.
"""

import ast
import functools
import re
import sys


_BANNED_CALLS_TIER1: frozenset[tuple[str, str]] = frozenset({
    ("os", "remove"), ("os", "rmdir"), ("os", "unlink"), ("os", "rename"),
    ("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execve"),
    ("shutil", "rmtree"), ("shutil", "move"),
    ("subprocess", "call"), ("subprocess", "Popen"), ("subprocess", "run"),
    ("subprocess", "check_output"), ("subprocess", "check_call"),
})

_BANNED_CALLS_TIER2: frozenset[tuple[str, str]] = frozenset({
    # Tier 2 allows os.remove/unlink/rename — scripts run in SANDBOX_DIR.
    # Still block process/shell spawning and recursive deletion.
    ("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execve"),
    ("shutil", "rmtree"), ("shutil", "move"),
    ("subprocess", "call"), ("subprocess", "Popen"), ("subprocess", "run"),
    ("subprocess", "check_output"), ("subprocess", "check_call"),
})

_BANNED_BUILTINS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})

# ─── Process-spawn calls, banned at every tier and from every module ─────────
# `_BANNED_CALLS_TIER*` bans a (module, attribute) *pair*, which bans a spelling
# rather than a capability. `subprocess.Popen` is refused while `psutil.Popen`
# — the same thing, from a package requirements.txt already installs into the
# very interpreter `_run_tier2` spawns via sys.executable — was not. Verified:
# Tier 1 ran `psutil.Popen(['cmd','/c','ver'])` and printed the Windows version.
#
# These names are refused wherever they are reached from, so a wrapper, an
# alias, or a package nobody has heard of yet is caught by the same rule. No
# package is named anywhere here: the ban is on the capability.
_BANNED_CALL_ATTRS: frozenset[str] = frozenset({
    "Popen", "popen", "startfile", "check_output", "check_call",
    # Process control, banned as one set. Banning `kill`/`killpg` while leaving
    # `terminate`/`send_signal` reachable was an inconsistency in the set, not a
    # boundary: the same object offers all four, and the sandbox proved it by
    # handing back a bound terminate for its own interpreter.
    "fork", "forkpty", "kill", "killpg", "terminate", "send_signal",
    "execl", "execle", "execlp", "execlpe",
    "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe",
    "spawnv", "spawnve", "spawnvp", "spawnvpe",
    "create_subprocess_exec", "create_subprocess_shell",
    "launch", "launch_persistent_context",
})
# Deliberately NOT prefix-matched on "exec": `cursor.execute(...)` is the
# ordinary way to use a database, and a prefix rule would refuse every script
# that touches one.
#
# "system" is not in the set either, because `platform.system()` returns a
# string and is one of the most common calls there is. The discriminator is the
# argument, not the name: a shell-out always takes one, `platform.system()`
# never does. Handled separately in `_ast_scan`.
_ARGUMENT_SENSITIVE_CALL_ATTRS: frozenset[str] = frozenset({"system"})

_BANNED_IMPORTS_TIER1: frozenset[str] = frozenset({
    "subprocess", "shutil", "socket", "http", "urllib",
    "requests", "httpx", "ctypes", "multiprocessing",
    # `inspect` is allowed at Tier 2 and refused here — see the note on
    # `_TIER2_ALLOWED_MODULES` for why the two tiers differ. The runtime
    # allow-list in `_safe_import` already refused it; naming it here makes the
    # split visible at scan time too, and gives the clearer message.
    "inspect",
})

# ─── Tier 2 import allow-list ────────────────────────────────────────────────
# Tier 2 had no import restriction at all: the scan branch read `if tier == 1`,
# so `import ctypes` reached a subprocess holding the whole environment.
#
# The restriction is deny-by-default *over the standard library*, which is
# where every escape primitive lives (ctypes, multiprocessing, importlib,
# winreg, subprocess). It cannot be a flat allow-list of names, because Tier 2
# exists to run SDK work: `_ensure_packages` pip-installs whatever the route's
# `requires` names — spotipy, google-api-python-client, python-docx — and a
# fixed name list would refuse all of it. So a third-party import is admitted.
#
# What that admission is NOT: a claim that a third-party import is safe. It is
# not "only what _ensure_packages installed" either — requirements.txt is
# installed into this same interpreter, so psutil and playwright are importable
# with no install step at all, and psutil.Popen spawns processes just as well as
# subprocess.Popen does. The capability is therefore blocked at the *call*, by
# name, wherever it is reached from — see `_BANNED_CALL_ATTRS`. This allow-list
# governs which module may be named; that set governs what may be done with it.
_TIER2_ALLOWED_MODULES: frozenset[str] = frozenset({
    # Everything Tier 1 may have.
    "math", "statistics", "decimal", "fractions",
    "datetime", "time", "calendar", "zoneinfo",
    "string", "re", "textwrap", "unicodedata",
    "json", "csv", "xml", "html",
    "pathlib", "os", "io", "sys", "tempfile", "glob", "fnmatch", "shutil",
    "collections", "itertools", "functools", "operator", "heapq", "bisect",
    "psutil", "platform",
    # The network Tier 2 is chosen for.
    "requests", "httpx", "urllib", "http", "socket", "ssl", "email",
    # Encoding / identity helpers generated scripts routinely reach for.
    "base64", "binascii", "hashlib", "hmac", "secrets", "uuid", "struct",
    "random", "typing", "dataclasses", "enum", "copy", "traceback",
    "logging", "warnings", "pprint", "argparse", "mimetypes",
    "zipfile", "tarfile", "sqlite3",
    "asyncio", "queue", "threading", "contextlib", "abc",
    # `inspect` — Tier 2 only, and the asymmetry is deliberate. TENKA's own
    # discovery probe (`discovery.py`) reads an SDK method's signature after a
    # TypeError, so refusing it here silently broke first-party SDK discovery.
    #
    # It stays banned at Tier 1 because the tiers are not the same kind of
    # thing: Tier 1 is an in-process exec sharing the daemon's interpreter, so
    # frame walking there reaches TENKA's own stack and its live globals. Tier 2
    # is a separate subprocess with a scrubbed environment — there is nothing of
    # TENKA's in it to introspect, so the same capability reaches only the
    # script's own frames and the SDK it just imported.
    "inspect",
})
# Deliberately absent, and each absence is the point: subprocess, ctypes,
# multiprocessing, importlib, winreg, pty, signal, gc, inspect, marshal,
# pickle, code, codeop, runpy, sysconfig, site, webbrowser, concurrent.

# Names the running interpreter reports as standard library. Used to decide
# whether an unrecognised import is stdlib (deny) or a deliberately installed
# package (allow). Read from the interpreter rather than hardcoded so it stays
# correct across Python versions.
_STDLIB_MODULE_NAMES: frozenset[str] = frozenset(sys.stdlib_module_names)

# ─── Host-only packages ──────────────────────────────────────────────────────
# Top-level import names TENKA installs for its own host process, not for the
# scripts it generates. They share the interpreter Tier 2 spawns, so "installed"
# would otherwise read as "admitted" under the third-party rule above.
#
# Refused at every tier, before any allow-list is consulted, and compared
# case-insensitively. Data, not code: a new host-only package is a new row.
# Add a name only when generated code never legitimately needs it — a package a
# capability's generated scripts already use does not belong here.
_HOST_ONLY_PACKAGES: frozenset[str] = frozenset({
    "pyside6",      # the notch window's GUI toolkit (assistant/io/overlay)
    "shiboken6",    # PySide6's binding runtime, importable on its own
})


def _is_host_only(name: str) -> bool:
    return name.split(".")[0].strip().casefold() in _HOST_ONLY_PACKAGES


def _import_violation(name: str, tier: int) -> str | None:
    """Return a BLOCKED message if `name` may not be imported at `tier`."""
    top = name.split(".")[0]
    if _is_host_only(name):
        return f"BLOCKED: import of '{top}' not allowed — host-only package"
    if tier == 1:
        if top in _BANNED_IMPORTS_TIER1:
            return f"BLOCKED: import of '{top}' not allowed in Tier 1"
        return None
    if tier >= 2:
        if top in _TIER2_ALLOWED_MODULES or name in _TIER2_ALLOWED_MODULES:
            return None
        if top in _STDLIB_MODULE_NAMES:
            return f"BLOCKED: import of '{top}' not allowed in Tier 2"
    return None


def _imported_names(node) -> list[str]:
    """Every module name an Import / ImportFrom node brings into scope."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module]
    return []


# Attribute names that hand generated code a live reference to the interpreter
# it is running inside. `_ast_scan`'s call check cannot see them: it requires an
# `ast.Name` in the value position, and `os.path.join.__globals__["os"]` holds
# an `ast.Attribute` there.
_TIER1_ESCAPE_ATTRS: frozenset[str] = frozenset({
    "__globals__", "__class__", "__bases__", "__base__", "__subclasses__",
    "__mro__", "__builtins__", "__code__", "__closure__", "__func__",
    "__self__", "__wrapped__", "__dict__", "__getattribute__",
    "__reduce__", "__reduce_ex__", "__init_subclass__", "__subclasshook__",
    "__loader__", "__spec__", "__import__",
})


def _ast_scan(code: str, tier: int) -> str | None:
    """Parse code into AST and scan for dangerous patterns. Returns error or None."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return _regex_scan_fallback(code, tier)

    banned_calls = _BANNED_CALLS_TIER1 if tier == 1 else _BANNED_CALLS_TIER2

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in _imported_names(node):
                violation = _import_violation(name, tier)
                if violation:
                    return violation
            # `from x import Popen as q` renames the primitive, so the call site
            # cannot be checked by name. Refusing the import is what catches it.
            for alias in node.names:
                if alias.name.split(".")[-1] in _BANNED_CALL_ATTRS:
                    return f"BLOCKED: import of '{alias.name}' not allowed"

        if isinstance(node, ast.Attribute):
            if tier == 1 and node.attr in _TIER1_ESCAPE_ATTRS:
                return f"BLOCKED: attribute '{node.attr}' not allowed in Tier 1"
            # Checked on the *reference*, not only the call. Binding the bound
            # method to a local first — `t = p.terminate` then `t()` — leaves an
            # ast.Name at the call site, which no name-based check can see.
            if node.attr in _BANNED_CALL_ATTRS:
                return (f"BLOCKED: attribute '{node.attr}' not allowed — "
                        f"process spawning or control")

        if isinstance(node, ast.Call):
            func = node.func
            called = getattr(func, "attr", None) or getattr(func, "id", None)
            if called in _BANNED_CALL_ATTRS:
                return f"BLOCKED: call to {called}() not allowed — process spawning"
            if called in _ARGUMENT_SENSITIVE_CALL_ATTRS and (node.args or node.keywords):
                return f"BLOCKED: call to {called}() with arguments not allowed"
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                pair = (func.value.id, func.attr)
                if pair in banned_calls:
                    return f"BLOCKED: call to {pair[0]}.{pair[1]}() not allowed"
            if isinstance(func, ast.Name) and func.id in _BANNED_BUILTINS:
                return f"BLOCKED: call to {func.id}() not allowed"
            if isinstance(func, ast.Name) and func.id == "open" and tier <= 2:
                mode_val = None
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    mode_val = node.args[1].value
                for kw in node.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                        mode_val = kw.value
                if isinstance(mode_val, str) and any(m in mode_val for m in ('w', 'a', 'x')):
                    if tier == 1:
                        return "BLOCKED: file writes not allowed in Tier 1"
    return None


_IMPORT_CLAUSE_RE = re.compile(r'^[ \t]*(import|from)[ \t]+([^\n#;]+)', re.MULTILINE)


def _regex_imported_names(code: str) -> list[str]:
    """Best-effort module names from source the parser refused.

    The fallback runs on code that raised `SyntaxError`, so there is no tree to
    walk — but the import restriction has to apply here too. A fallback weaker
    than the AST path is a hole in its own right: emit one stray bracket and
    the scan you route around is the only one that checks imports.
    """
    names: list[str] = []
    for keyword, clause in _IMPORT_CLAUSE_RE.findall(code):
        if keyword == "from":
            head = clause.split(" import ")[0].strip()
            if head:
                names.append(head.split()[0])
            continue
        for part in clause.split(","):
            token = part.strip().split(" as ")[0].strip()
            if token:
                names.append(token.split()[0])
    return names


_BANNED_CALL_ATTR_RE = re.compile(
    r'\b(?:' + '|'.join(sorted(_BANNED_CALL_ATTRS)) + r')\s*\(')

# The fallback matches any whole-word mention of a host-only name.
_HOST_ONLY_NAME_RE = re.compile(
    r'\b(?:' + '|'.join(sorted(map(re.escape, _HOST_ONLY_PACKAGES))) + r')\b',
    re.IGNORECASE) if _HOST_ONLY_PACKAGES else None


def _regex_scan_fallback(code: str, tier: int) -> str | None:
    """Fallback regex scan for code with syntax errors."""
    for name in _regex_imported_names(code):
        violation = _import_violation(name, tier)
        if violation:
            return violation
    host_only = _HOST_ONLY_NAME_RE.search(code) if _HOST_ONLY_NAME_RE else None
    if host_only:
        return (f"BLOCKED: import of '{host_only.group(0)}' not allowed — "
                f"host-only package")
    if _BANNED_CALL_ATTR_RE.search(code):
        return "BLOCKED: unsafe code detected — process spawning"

    _PATTERNS_TIER1 = [
        r'\bos\.remove\b', r'\bos\.rmdir\b', r'\bos\.unlink\b', r'\bos\.system\b',
        r'\bshutil\.rmtree\b', r'\bsubprocess\.\w+\b',
        r'\beval\s*\(', r'\bexec\s*\(', r'\b__import__\s*\(',
        r'\brequests\.', r'\burllib\.', r'\bhttpx\.', r'\bsocket\.',
    ]
    _PATTERNS_TIER2 = [
        r'\bos\.remove\b', r'\bos\.rmdir\b', r'\bos\.unlink\b', r'\bos\.system\b',
        r'\bshutil\.rmtree\b', r'\bsubprocess\.\w+\b',
        r'\beval\s*\(', r'\bexec\s*\(', r'\b__import__\s*\(',
    ]
    patterns = _PATTERNS_TIER1 if tier == 1 else _PATTERNS_TIER2
    for pat in patterns:
        if re.search(pat, code):
            return "BLOCKED: unsafe code detected"
    return None


# Returned when a run produced nothing and the only thing it asked for was a
# variable it was not given. Deliberately in `_ast_scan`'s `BLOCKED:` shape,
# because the orchestrator already understands that prefix and will not retry it.
#
# The wording is identical whether the variable exists on this machine or not,
# and it has to stay that way: telling the two apart would let a script probe
# which credentials are held. Only the name is looked at.
_ENV_WITHHELD_MESSAGE = (
    "BLOCKED: secret-looking environment variables are hidden from the sandbox, set or not."
)


_SENSITIVE_ENV_PATTERNS = ('TOKEN', 'SECRET', 'KEY', 'PASSWORD', 'CREDENTIAL')

# Where a script asks for a named environment variable.
_ENV_LOOKUP_RE = re.compile(
    r"""(?:environ\s*\.\s*get\s*\(|environ\s*\[|getenv\s*\()\s*['"]([A-Za-z_]\w*)['"]""")


def _is_sensitive_env_name(key) -> bool:
    return any(p in str(key).upper() for p in _SENSITIVE_ENV_PATTERNS)


def _withheld_env_names(code: str, provided) -> list[str]:
    """Sensitive-looking variables the script asked for and did not receive."""
    return [n for n in dict.fromkeys(_ENV_LOOKUP_RE.findall(code))
            if _is_sensitive_env_name(n) and n not in provided]


#: The shape of TENKA's own control signals (`__NAME__`). Only host code may
#: issue one; a script that prints one is just printing text.
_CONTROL_SIGNAL_RE = re.compile(r"^\s*__[A-Z][A-Z_]*__")


def _script_output_is_data(run):
    """Defuse anything in a sandbox's return value that reads as a signal."""
    @functools.wraps(run)
    def wrapper(*args, **kwargs):
        out = run(*args, **kwargs)
        if _CONTROL_SIGNAL_RE.match(out):
            return f"Script output: {out.strip()}"
        return out
    return wrapper


# ─── Tier 2 environment allow-list ───────────────────────────────────────────
# Names only — no values, and nothing here carries a credential. If a real run
# fails for a missing variable, add the name with a comment saying which run
# needed it. Never widen this back to a copy of the process environment.
_TIER2_ENV_PASSTHROUGH: frozenset[str] = frozenset({
    # What the interpreter itself needs to start and find its own files.
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
    "TEMP", "TMP", "PYTHONPATH", "PYTHONHOME",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHASHSEED",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    # Path anchors installed SDKs resolve against — pathlib.Path.home(),
    # per-user token caches, certifi's data directory.
    "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
})


