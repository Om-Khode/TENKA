# tests/test_status_call_sites.py
"""Static check: every handler given overlay status surface MUST call
status.set(StatusPhase.IDLE) inside a finally block, AND
status.set(StatusPhase.THINKING) at entry."""
import ast
from pathlib import Path

# `handle_planner` only writes a plan now; running it (and its THINKING /
# IDLE-in-finally) moved to main.py's planner branch around `plan_runner.run`.
HANDLERS = [
    ("assistant/actions/da_handlers.py",
     ["handle_computer_task", "handle_find_and_click",
      "handle_code_executor", "handle_browser_action", "handle_app_action"]),
    ("assistant/actions/manifest_dispatch.py", ["handle_manifest_dispatch"]),
]


def _function_calls_status_set(fn: ast.FunctionDef, phase_name: str) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "set":
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "status":
                    for arg in node.args:
                        if isinstance(arg, ast.Attribute) and arg.attr == phase_name:
                            return True
    return False


def _function_has_idle_in_finally(fn: ast.FunctionDef) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Try):
            for f_node in node.finalbody:
                for sub in ast.walk(f_node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) \
                       and sub.func.attr == "set":
                        for arg in sub.args:
                            if isinstance(arg, ast.Attribute) and arg.attr == "IDLE":
                                return True
    return False


def test_all_handlers_call_status_thinking_at_entry_and_idle_in_finally():
    failures = []
    for path, names in HANDLERS:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                if not _function_calls_status_set(node, "THINKING"):
                    failures.append(f"{path}::{node.name} missing status.set(StatusPhase.THINKING)")
                if not _function_has_idle_in_finally(node):
                    failures.append(f"{path}::{node.name} missing status.set(StatusPhase.IDLE) in finally")
    assert not failures, "\n".join(failures)


def test_esc_announces_stopped_for_the_notch_to_flash():
    """Parity with the old pill: the abort (ESC, or the notch's Stop) sets
    STOPPED, which the notch flashes instead of a Done."""
    tree = ast.parse(Path("assistant/main.py").read_text(encoding="utf-8"))
    found = False
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "on_abort"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "abort"):
            for arg in node.args:
                found |= _function_calls_status_set(arg, "STOPPED")
    assert found, "no abort subscriber sets StatusPhase.STOPPED"


def _sets_phase(node: ast.AST, phase_name: str) -> bool:
    """`node` contains `<anything>.set(<anything>.<phase_name>, ...)`."""
    for sub in ast.walk(node):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "set"
                and any(isinstance(a, ast.Attribute) and a.attr == phase_name
                        for a in sub.args)):
            return True
    return False


def test_a_plan_run_announces_thinking_then_idle_in_finally():
    """`handle_planner` only writes a plan; main.py runs it. The status pair
    it used to own lives around `plan_runner.run`: THINKING just before the
    `try`, IDLE in its `finally`, so the notch never sticks on Thinking."""
    tree = ast.parse(Path("assistant/main.py").read_text(encoding="utf-8"))

    def calls_run(node):
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "run" and isinstance(n.func.value, ast.Name)
                   and n.func.value.id == "_plan_runner" for n in ast.walk(node))

    def innermost(t):
        """No other `try` inside `t` wraps the call: the turn's outer `try`
        is not the one this is about."""
        return not any(isinstance(n, ast.Try) and n is not t
                       and any(calls_run(b) for b in n.body) for n in ast.walk(t))

    sites = []
    for parent in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(parent, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block):
                if not isinstance(stmt, ast.Try):
                    continue
                if any(calls_run(b) for b in stmt.body) and innermost(stmt):
                    sites.append((i > 0 and _sets_phase(block[i - 1], "THINKING"),
                                  any(_sets_phase(f, "IDLE") for f in stmt.finalbody)))
    assert sites, "no `try` around plan_runner.run found"
    assert all(thinking and idle for thinking, idle in sites), sites
