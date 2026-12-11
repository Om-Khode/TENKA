"""Every generated script goes through the sandboxed runner, as one kind of run.

Nothing here runs a script, calls a model or searches the web.
"""

import ast
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from assistant import config
from assistant.code_executor import (
    discovery, orchestrator, prompts, router_examples, routing, templates,
)
from assistant.code_executor.run_kinds import KINDS, LOCAL, MESSAGING, ONLINE


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    router_examples.invalidate()
    yield
    router_examples.invalidate()


def route(**given):
    return {"tier": 2, "template_slug": None, "requires": [], "params": {},
            "verification_needed": False, "needs_files": False,
            "needs_internet": False, **given}


async def model(_prompt, **kwargs):
    return "print('hello world')" if kwargs.get("task_type") == "code_gen" else "done"


def run_task(routed, outputs):
    """Run a task whose scripts produce `outputs` in turn. Returns (reply, runs)."""
    runs = []
    left = list(outputs)

    def run_script(code, kind, **kwargs):
        runs.append((code, kind, kwargs.get("service")))
        return left.pop(0) if left else "all good"

    failed = {"category": "unknown", "needs_discovery": True, "diagnosis": "broke"}
    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=routed)), \
         patch.object(orchestrator, "run_script", run_script), \
         patch.object(discovery, "run_script", run_script), \
         patch.object(discovery, "_build_discovery_script", return_value="print('probe')"), \
         patch.object(orchestrator, "_classify_error", return_value=failed), \
         patch.object(orchestrator, "_plan_fix", new=AsyncMock(return_value="a plan")), \
         patch.object(orchestrator, "_execute_fix_plan",
                      new=AsyncMock(return_value="print('fixed')")), \
         patch.object(orchestrator, "_pre_gen_search", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_search_and_fetch", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_looks_truncated", return_value=False):
        reply = asyncio.run(orchestrator._execute_code_task(
            "count my files", model, _from_planner=True))
    return reply, runs


# ─── One kind per task ───────────────────────────────────────────────────────

@pytest.mark.parametrize("routed, kind", [
    (route(needs_files=True), LOCAL),
    (route(needs_internet=True), ONLINE),
    (route(tier=1), LOCAL),
], ids=["files", "internet", "former_tier_1"])
def test_every_run_in_a_task_uses_one_kind(routed, kind):
    # first run fails, discovery probes, the fixed script succeeds
    reply, runs = run_task(routed, ["ERROR: boom", "DISCOVERY: keys=[]", "42"])
    assert reply == "42"
    assert [code for code, _, _ in runs] == [
        "print('hello world')", "print('probe')", "print('fixed')"]
    assert {k for _, k, _ in runs} == {kind}


def test_refused_task_runs_nothing():
    reply, runs = run_task(route(needs_files=True, needs_internet=True), [])
    assert runs == []
    assert reply == "I can't give one script your files and the internet at once."


def test_a_refused_task_installs_nothing():
    with patch.object(orchestrator, "_ensure_packages",
                      side_effect=AssertionError("installed")):
        reply, runs = run_task(
            route(needs_files=True, needs_internet=True, requires=["requests"]), [])
    assert runs == []
    assert "files and the internet" in reply


# ─── What the router and the code writer are told ────────────────────────────

@pytest.mark.parametrize("answer, expected", [
    ('{"tier": 2}', (False, False)),
    ('{"tier": 2, "needs_files": true}', (True, False)),
    ('{"tier": 2, "needs_internet": "true", "needs_files": "false"}', (False, True)),
    ("not json at all", (False, False)),
    ("__LLM_UNAVAILABLE__", (False, False)),
])
def test_router_flags_default_to_false(answer, expected):
    routed = asyncio.run(routing._route_goal("x", AsyncMock(return_value=answer)))
    assert (routed["needs_files"], routed["needs_internet"]) == expected


@pytest.mark.parametrize("kind, says, never_says", [
    (LOCAL, ["SHARED_FOLDERS", "facts.json", "set_volume"], ["open_url", "tenka_host.messaging"]),
    (ONLINE, ["open_url"], ["SHARED_FOLDERS", "facts.json", "tenka_host.messaging"]),
    (MESSAGING, ["tenka_host.messaging"], ["SHARED_FOLDERS", "open_url", "set_volume"]),
])
def test_the_code_writer_is_told_what_this_run_can_reach(kind, says, never_says):
    prompt = prompts.code_gen_system_prompt(kind)
    assert all(text in prompt for text in says)
    assert not any(text in prompt for text in never_says)
    assert "MESSAGING_BRIDGE" not in prompt and "startfile" not in prompt


# ─── Packages ────────────────────────────────────────────────────────────────

def test_only_messaging_packages_go_into_tenkas_own_python():
    with patch.object(routing, "_install_for_tenka", return_value=(True, "")) as ours, \
         patch.object(routing.script_runtime, "ensure_packages",
                      return_value=(True, "")) as theirs:
        assert routing._ensure_packages(["neonize", "requests", "numpy"]) == (True, "")
    assert [c.args[0] for c in ours.call_args_list] == ["neonize"]
    theirs.assert_called_once_with(["requests", "numpy"])


def test_in_power_mode_scripts_share_tenkas_python(monkeypatch):
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", True)
    with patch.object(routing, "_install_for_tenka", return_value=(True, "")) as ours, \
         patch.object(routing.script_runtime, "ensure_packages") as theirs:
        assert routing._ensure_packages(["requests"]) == (True, "")
    ours.assert_called_once_with("requests")
    theirs.assert_not_called()


def test_a_package_off_the_list_installs_nothing():
    with patch.object(routing, "_install_for_tenka") as ours, \
         patch.object(routing.script_runtime, "ensure_packages") as theirs:
        ok, _ = routing._ensure_packages(["some-unknown-package"])
    assert not ok
    ours.assert_not_called()
    theirs.assert_not_called()


# ─── Nothing runs anywhere else ──────────────────────────────────────────────

# What may start a process: the runner (power mode), the wall itself, and the
# two places that install packages.
_MAY_START_PROCESSES = {"runner.py", "win_sandbox.py", "script_runtime.py", "routing.py"}


def _starts_processes(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name.split(".")[0] in ("subprocess", "multiprocessing") for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in ("subprocess", "multiprocessing"):
                return True
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in ("exec", "eval"):
                return True
    return False


def test_nothing_runs_outside_the_runner():
    folder = Path(orchestrator.__file__).parent
    files = sorted(folder.glob("*.py"))
    assert len(files) > 15, "walked almost nothing"
    found = {f.name for f in files
             if _starts_processes(ast.parse(f.read_text(encoding="utf-8-sig")))}
    assert found == _MAY_START_PROCESSES


# ─── Saved scripts ───────────────────────────────────────────────────────────

def test_template_without_kind_is_not_reused():
    folder = templates._templates_dir()
    (folder / "old_one.py").write_text("# version: 2\n# GOAL: x\nprint(1)\n", encoding="utf-8")
    (folder / "no_header.py").write_text("print(1)\n", encoding="utf-8")
    for kind in KINDS:
        assert templates._load_template("old_one", kind) == (None, "")
        assert templates._load_template("no_header", kind) == (None, "")


def test_template_of_another_kind_is_not_reused():
    templates._save_template("fetch_it", "print(1)", goal="fetch it", kind=ONLINE)
    assert templates._load_template("fetch_it", LOCAL) == (None, "")
    assert templates._load_template("fetch_it", MESSAGING) == (None, "")
    assert templates._load_template("fetch_it", ONLINE) == ("print(1)", "fetch it")


@pytest.mark.parametrize("kind, files, internet", [
    (LOCAL, True, False), (ONLINE, False, True), (MESSAGING, False, False),
])
def test_saved_template_still_feeds_router_examples(kind, files, internet):
    templates._save_template("do_thing", "print('x')", goal="do the thing",
                             params={"city": "x"}, kind=kind)
    lines = router_examples.build_dynamic_examples(templates._templates_dir()).splitlines()
    assert lines[0] == "// do the thing"
    example = json.loads(lines[1])
    assert example["template_slug"] == "do_thing"
    assert example["params"] == {"city": "x"}
    assert (example["needs_files"], example["needs_internet"]) == (files, internet)
