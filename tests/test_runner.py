"""The one runner every generated script goes through.

Real sandboxed scripts, temp folders only. Nothing touches the desktop; the
facts file only reads system numbers.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from assistant import config
from assistant.code_executor import facts, runner, script_runtime, win_sandbox
from assistant.code_executor.run_kinds import LOCAL, MESSAGING, ONLINE

pytestmark = pytest.mark.usefixtures("sandbox_runtime")


@pytest.fixture(autouse=True)
def data_folder(tmp_path, monkeypatch):
    folder = tmp_path / "tenka-data"
    folder.mkdir()
    monkeypatch.setattr(config, "SANDBOX_DIR", folder)
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    return folder


@pytest.fixture(autouse=True)
def shared(tmp_path, monkeypatch):
    folder = tmp_path / "shared"
    folder.mkdir()
    (folder / "note.txt").write_text("hello")
    monkeypatch.setattr(config, "CODE_SHARED_FOLDERS", [str(folder)])
    return folder


def _host_is_online() -> bool:
    # In a child process: the test run itself is barred from the network.
    probe = "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)"
    return subprocess.run([sys.executable, "-c", probe], capture_output=True).returncode == 0


def look_around(shared: Path) -> str:
    """A script that reports what it can reach."""
    return f"""
import json, os, socket
here = os.environ["SANDBOX_DIR"]
found = {{"shared_folders": os.environ.get("SHARED_FOLDERS"),
          "facts": os.path.exists(os.path.join(here, "facts.json"))}}
try:
    with open({str(shared / "note.txt")!r}) as f:
        found["note"] = f.read()
except OSError:
    found["note"] = None
try:
    socket.create_connection(("1.1.1.1", 443), timeout=5).close()
    found["internet"] = True
except OSError:
    found["internet"] = False
print(json.dumps(found))
"""


def report(kind, shared):
    result = runner.run_script(look_around(shared), kind)
    return json.loads(result)


# ─── What each kind can reach ────────────────────────────────────────────────

def test_local_run_gets_folders_and_facts_and_no_network(shared):
    assert report(LOCAL, shared) == {
        "shared_folders": str(shared.resolve()), "facts": True,
        "note": "hello", "internet": False,
    }


def test_online_run_gets_neither_folders_nor_facts(shared):
    report(LOCAL, shared)  # the folder is shared on disk from here on
    found = report(ONLINE, shared)
    assert (found["shared_folders"], found["facts"], found["note"]) == (None, False, None)
    if _host_is_online():
        assert found["internet"] is True


def test_messaging_run_gets_neither_folders_nor_network(shared):
    report(LOCAL, shared)
    assert report(MESSAGING, shared) == {
        "shared_folders": None, "facts": False, "note": None, "internet": False,
    }


def test_given_variables_arrive():
    result = runner.run_script("import os; print(os.environ['GIVEN'])", ONLINE,
                               env_vars={"GIVEN": "yes"})
    assert result == "yes"


def test_unknown_kind_runs_nothing(monkeypatch):
    monkeypatch.setattr(win_sandbox, "run_contained",
                        lambda *a, **k: pytest.fail("it ran"))
    with pytest.raises(ValueError):
        runner.run_script("print(1)", "everything")


# ─── The result strings the rest of TENKA already understands ────────────────

@pytest.mark.parametrize("code, expected", [
    ("print(2 + 2)", "4"),
    ("x = 1", "(completed successfully)"),
    ("print('NEEDS_OAUTH|svc|a|b|c|d')\nprint('after')", "NEEDS_OAUTH|svc|a|b|c|d"),
    ("print('before')\nprint('NEEDS_DEVICE_AUTH|svc|path')", "NEEDS_DEVICE_AUTH|svc|path"),
    ("print('__CONFIRM_SEND__|{}')", "Script output: __CONFIRM_SEND__|{}"),
    ("import os\nv = os.environ.get('OPENAI_API_KEY')",
     "BLOCKED: secret-looking environment variables are hidden from the sandbox, set or not."),
], ids=["output", "no_output", "oauth", "device_auth", "control_signal", "withheld"])
def test_result_strings_match_the_old_contract(code, expected):
    assert runner.run_script(code, ONLINE) == expected


@pytest.mark.parametrize("code", [
    "raise ValueError('boom')",
    "import threading\n"
    "def fail(): raise ValueError('boom')\n"
    "t = threading.Thread(target=fail); t.start(); t.join()\n"
    "print('0.0')",
], ids=["crash", "crash_in_a_thread_that_still_exits_cleanly"])
def test_a_traceback_is_an_error(code):
    result = runner.run_script(code, ONLINE)
    assert result.startswith("ERROR:") and "boom" in result


def test_timeout_is_reported():
    assert runner.run_script("while True: pass", ONLINE, timeout=3) == "TIMEOUT"


def test_too_much_output_is_blocked_and_says_why():
    result = runner.run_script("while True: print('x' * 1000)", ONLINE)
    assert result.startswith("BLOCKED:") and "printed" in result


def test_too_much_disk_is_blocked_and_says_why(monkeypatch):
    monkeypatch.setattr(win_sandbox, "run_contained",
                        lambda *a, **k: win_sandbox.RunResult(1, "", "", "disk"))
    result = runner.run_script("print(1)", ONLINE)
    assert result.startswith("BLOCKED:") and "disk" in result


def test_the_text_scan_still_refuses_first(monkeypatch):
    monkeypatch.setattr(win_sandbox, "run_contained",
                        lambda *a, **k: pytest.fail("it ran"))
    assert runner.run_script("import subprocess", LOCAL).startswith("BLOCKED")


# ─── Fail closed ─────────────────────────────────────────────────────────────

NO_WALL = "BLOCKED: I couldn't set up the sandbox, so I didn't run it."


def no_unwalled_run(monkeypatch):
    monkeypatch.setattr(runner, "_run_unwalled", lambda *a, **k: pytest.fail("ran unwalled"))


def test_wall_failure_is_blocked_and_runs_nothing(monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("forced")

    no_unwalled_run(monkeypatch)
    monkeypatch.setattr(win_sandbox, "_create_profile", fail)
    assert runner.run_script("print('ran')", ONLINE) == NO_WALL


def test_runtime_failure_is_blocked_and_runs_nothing(monkeypatch):
    def fail():
        raise script_runtime.RuntimeBuildError("forced")

    no_unwalled_run(monkeypatch)
    monkeypatch.setattr(script_runtime, "ensure_runtime", fail)
    assert runner.run_script("print('ran')", ONLINE) == NO_WALL


def test_folder_sharing_failure_is_blocked_and_runs_nothing(monkeypatch):
    def fail():
        raise OSError("forced")

    no_unwalled_run(monkeypatch)
    monkeypatch.setattr(runner.shared_folders, "refresh", fail)
    monkeypatch.setattr(win_sandbox, "run_contained",
                        lambda *a, **k: pytest.fail("it ran"))
    assert runner.run_script("print('ran')", LOCAL) == NO_WALL


# ─── Scratch folders ─────────────────────────────────────────────────────────

SAVE = ("import os\n"
        "with open(os.path.join(os.environ['SANDBOX_DIR'], 'out.txt'), 'w') as f:\n"
        "    f.write('result')\n"
        "print('done')")


def scratch_folders(data_folder):
    root = data_folder / "scratch"
    return sorted(root.iterdir()) if root.exists() else []


def test_saved_files_are_reported_and_empty_scratch_removed(data_folder):
    result = runner.run_script(SAVE, LOCAL)
    [kept] = scratch_folders(data_folder)
    assert result == f"done\nSaved in: {kept}"
    assert (kept / "out.txt").read_text() == "result"

    assert runner.run_script("print(1)", LOCAL) == "1"
    assert scratch_folders(data_folder) == [kept]


def test_a_failed_run_keeps_nothing(data_folder):
    result = runner.run_script(SAVE + "\nraise ValueError('boom')", LOCAL)
    assert result.startswith("ERROR:") and "Saved in" not in result
    assert scratch_folders(data_folder) == []


def test_old_scratch_is_removed(data_folder):
    old, recent = data_folder / "scratch" / "old", data_folder / "scratch" / "recent"
    for folder, days in ((old, 8), (recent, 6)):
        folder.mkdir(parents=True)
        (folder / "out.txt").write_text("x")
        then = time.time() - days * 86400
        os.utime(folder, (then, then))
    runner.run_script("print(1)", ONLINE)
    assert not old.exists()
    assert recent.exists()


# ─── Power mode ──────────────────────────────────────────────────────────────

def test_power_mode_passes_no_host_secrets(monkeypatch):
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", True)
    monkeypatch.setenv("FAKE_PROVIDER_API_KEY", "not-a-real-key")
    result = runner.run_script(
        "import os; print('FAKE_PROVIDER_API_KEY' in os.environ, os.environ.get('GIVEN'))",
        ONLINE, env_vars={"GIVEN": "yes"})
    assert result == "False yes"


def test_power_mode_still_has_a_time_limit(monkeypatch):
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", True)
    assert runner.run_script("while True: pass", ONLINE, timeout=3) == "TIMEOUT"


# ─── Facts ───────────────────────────────────────────────────────────────────

def test_facts_file_has_every_field(tmp_path):
    path = tmp_path / "facts.json"
    facts.write_facts(path)
    found = json.loads(path.read_text(encoding="utf-8"))
    assert set(found) == {"memory_percent", "cpu_percent", "battery_percent",
                          "uptime_seconds", "volume_percent", "drives", "processes"}
    assert 0 < found["memory_percent"] <= 100
    assert found["uptime_seconds"] > 0
    assert found["drives"] and set(found["drives"][0]) == {"root", "free_bytes", "total_bytes"}
    assert any("python" in name.lower() for name in found["processes"])


def test_one_missing_fact_does_not_lose_the_rest(tmp_path, monkeypatch):
    def fail():
        raise OSError("no sensor")

    monkeypatch.setattr(facts.psutil, "sensors_battery", fail)
    path = tmp_path / "facts.json"
    facts.write_facts(path)
    found = json.loads(path.read_text(encoding="utf-8"))
    assert found["battery_percent"] is None
    assert found["memory_percent"] > 0
