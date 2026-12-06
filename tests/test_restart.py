"""Restart command: the `shutdown` intent with restart=True, the exit code it
produces, and the launcher loop that acts on it.

The pieces only work together -- the flag, the exit code in main(), the phrase
routing and the .bat's `75` -- so each is pinned separately here, plus the one
cross-file fact (the bat's literal matches the Python constant).
"""
import re
from pathlib import Path

import pytest

from assistant.core import shutdown_signal
from assistant.regex_router import pre_route

ROOT = Path(__file__).resolve().parent.parent
MAIN_SRC = (ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
BAT_SRC = (ROOT / "start_assistant.bat").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean():
    shutdown_signal._reset_for_testing()
    yield
    shutdown_signal._reset_for_testing()


# ─── The signal ───────────────────────────────────────────────

def test_plain_request_exits_zero():
    shutdown_signal.request()
    assert shutdown_signal.is_requested()
    assert not shutdown_signal.is_restart()
    assert shutdown_signal.exit_code() == 0


def test_restart_request_exits_with_restart_code():
    shutdown_signal.request(restart=True)
    assert shutdown_signal.is_restart()
    assert shutdown_signal.exit_code() == shutdown_signal.RESTART_EXIT_CODE == 75


def test_later_plain_request_does_not_cancel_a_restart():
    shutdown_signal.request(restart=True)
    shutdown_signal.request()
    assert shutdown_signal.exit_code() == 75


def test_nothing_requested_means_no_restart_and_exit_zero():
    assert not shutdown_signal.is_restart()
    assert shutdown_signal.exit_code() == 0


def test_reset_clears_the_restart_flag():
    shutdown_signal.request(restart=True)
    shutdown_signal._reset_for_testing()
    assert not shutdown_signal.is_restart()
    assert shutdown_signal.exit_code() == 0
    # is_restart() also needs _requested, so the check above alone cannot see a
    # leaked _restart: it only bites when the NEXT exit is a plain one.
    shutdown_signal.request()
    assert shutdown_signal.exit_code() == 0, "a stale restart flag survived reset"


# ─── Phrase routing ───────────────────────────────────────────

@pytest.mark.parametrize("phrase", [
    "restart", "Restart.", "restart yourself", "restart TENKA",
    "restart the assistant", "reboot yourself",
])
def test_bare_restart_phrases_route_to_shutdown_with_restart(phrase):
    r = pre_route(phrase)
    assert r is not None, f"{phrase!r} fell through to the classifier"
    assert r.intent == "shutdown"
    assert r.params.get("restart") is True


@pytest.mark.parametrize("phrase", ["shut down", "exit", "quit"])
def test_plain_shutdown_phrases_do_not_restart(phrase):
    r = pre_route(phrase)
    assert r is not None and r.intent == "shutdown"
    assert not r.params.get("restart")


@pytest.mark.parametrize("phrase", [
    "restart the computer", "restart my pc", "restart spotify",
    "restart the router", "reboot the laptop",
])
def test_restart_of_something_else_is_not_claimed(phrase):
    r = pre_route(phrase)
    assert r is None or not (r.intent == "shutdown"), (
        f"{phrase!r} must never restart TENKA: {r}")


# ─── main.py wiring ───────────────────────────────────────────

def test_main_exits_with_the_signals_code():
    """main() must exit via shutdown_signal.exit_code(), not a literal 0."""
    body = MAIN_SRC.split("def main():", 1)[1].split("if __name__", 1)[0]
    assert "os._exit(shutdown_signal.exit_code())" in body
    assert "os._exit(0)" not in body


def test_restart_is_requested_only_after_the_execute_gate():
    """A device without EXECUTE must not get a restart the gate would refuse."""
    gate = MAIN_SRC.index('if await _gate(Capability.EXECUTE, "shutdown", "shutdown")')
    req = MAIN_SRC.index("shutdown_signal.request(restart=True)")
    assert gate < req, "restart requested before the EXECUTE gate"
    # and it is the only place that asks for one
    assert MAIN_SRC.count("shutdown_signal.request(restart=True)") == 1


# ─── Launcher ─────────────────────────────────────────────────

def test_bat_relaunches_on_the_python_restart_code():
    m = re.search(r"if %errorlevel%==(\d+)\s*\(", BAT_SRC)
    assert m, "start_assistant.bat has no restart check"
    assert int(m.group(1)) == shutdown_signal.RESTART_EXIT_CODE


def test_bat_restart_check_precedes_the_generic_error_branch_and_reloads_env():
    restart = BAT_SRC.index("if %errorlevel%==")
    generic = BAT_SRC.index("if errorlevel 1")
    run_label = BAT_SRC.index(":run")
    env_load = BAT_SRC.index("if exist .env")
    assert run_label < env_load, ":run must sit before the .env load so a restart rereads it"
    assert restart < generic, "75 would be reported as an error"
    assert "goto :run" in BAT_SRC[restart:generic]
