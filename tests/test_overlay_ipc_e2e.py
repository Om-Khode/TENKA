# tests/test_overlay_ipc_e2e.py
"""The overlay pipe against real child processes.

Run with:  py -3.11 -m pytest tests/test_overlay_ipc_e2e.py -v

Every child is either `python -m assistant.io.overlay --headless` (no Tk
window is created) or a few lines of `python -c` that echo what they read to a
file in `tmp_path`. Nothing draws, listens or types.
"""
import json
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

import assistant.overlay_manager as om
from assistant.io.overlay.ipc import encode, parse_event
from assistant.io.status_broadcaster import StatusBroadcaster
from assistant.io.ui_bus import UiBus

MARKER = "MARKER-d41e-hunter2"
HEADLESS = [sys.executable, "-m", "assistant.io.overlay", "--headless"]


def _headless():
    return subprocess.Popen(HEADLESS, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)


def _finish(proc, timeout=10):
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        pytest.fail("overlay did not exit")


# ─── The headless child ──────────────────────────────────────────────────────

def test_headless_overlay_parses_v3_says_ready_and_exits_on_eof():
    proc = _headless()
    for p in ({"type": "status", "phase": "CLICKING", "detail": "Send"},
              {"type": "status", "phase": "IDLE"},
              {"type": "lock", "locked": True},
              {"type": "cmd", "cmd": "ping"}):
        proc.stdin.write(encode(p))
    proc.stdin.flush()
    proc.stdin.close()  # EOF
    out, err = _finish(proc)
    assert proc.returncode == 0
    assert "status CLICKING" in err and "status IDLE" in err
    assert "parsed: lock" in err and "cmd ping" in err
    lines = out.splitlines()
    assert lines, "the child said nothing on stdout"
    assert parse_event(lines[0]).event == {"v": 3, "type": "ready"}
    for line in lines:
        assert parse_event(line).ok, "stdout carries protocol lines only"


def test_headless_overlay_rejects_old_versions_and_malformed_lines():
    proc = _headless()
    proc.stdin.write("not-json\n")
    proc.stdin.write(json.dumps({"v": 1, "type": "status", "phase": "IDLE"}) + "\n")
    proc.stdin.write(json.dumps({"v": 2, "type": "status", "phase": "IDLE"}) + "\n")
    proc.stdin.write(encode({"type": "cmd", "cmd": "quit"}))
    proc.stdin.flush()
    out, err = _finish(proc)
    assert proc.returncode == 0
    assert "invalid json" in err.lower()
    assert err.lower().count("version") == 2
    assert "parsed: status" not in err, "an old version was accepted"


def test_headless_overlay_never_echoes_a_body():
    proc = _headless()
    for p in ({"type": "reply", "text": MARKER, "reply_id": "r", "final": True},
              {"type": "secret", "card_id": "c", "kind": "k", "title": MARKER,
               "body": MARKER, "forbidden_dirs": []},
              {"type": "user_said", "text": MARKER},
              {"type": "chat", "text": MARKER}):
        proc.stdin.write(encode(p))
    proc.stdin.write(json.dumps({"v": 3, "type": "reply", "text": MARKER}) + "\n")
    proc.stdin.write(MARKER + "\n")
    proc.stdin.close()
    out, err = _finish(proc)
    assert "parsed: reply" in err and "parsed: secret" in err, "nothing was echoed"
    assert MARKER not in err and MARKER not in out


def test_the_child_keeps_stdout_for_protocol_lines(monkeypatch, capsys):
    """A stray print in the child must not reach the pipe."""
    import assistant.io.overlay.__main__ as child
    monkeypatch.setattr(child, "_protocol_out", None)
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    child._claim_stdout()
    print("stray " + MARKER)
    child._say({"type": "ready"})
    captured = capsys.readouterr()
    assert MARKER not in captured.out, "a print reached the protocol stream"
    assert MARKER in captured.err
    assert parse_event(captured.out).event == {"v": 3, "type": "ready"}


# ─── The manager with real children ──────────────────────────────────────────

# Says ready, then appends "<pid> <line>" for every line it reads.
ECHO_CHILD = r"""
import os, sys
sys.stdout.write('{"v": 3, "type": "ready"}\n'); sys.stdout.flush()
with open(sys.argv[1], "a", encoding="utf-8") as f:
    for line in sys.stdin:
        f.write(f"{os.getpid()} {line}"); f.flush()
        if '"quit"' in line:
            break
"""

# Says ready, then never reads its stdin.
DEAF_CHILD = r"""
import sys, time
sys.stdout.write('{"v": 3, "type": "ready"}\n'); sys.stdout.flush()
time.sleep(60)
"""


@pytest.fixture
def wired():
    bus = UiBus()
    with patch.object(om, "ui_bus", bus), \
         patch.object(om, "status", StatusBroadcaster()), \
         patch.object(om, "_pref_enabled", return_value=True), \
         patch.object(om, "_STOP_GRACE_SECS", 0.5), \
         patch.object(om.atexit, "register"):
        managers = []

        def make(cmd, **kw):
            kw.setdefault("sweep_interval", 3600)
            m = om.OverlayManager(cmd, **kw)
            managers.append(m)
            return m
        yield bus, make
        for m in managers:
            m.stop()


def _until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _received(path):
    """{pid: [events]} from the echo child's file."""
    out: dict[int, list[dict]] = {}
    if not path.exists():
        return out
    for row in path.read_text(encoding="utf-8").splitlines():
        pid, _, line = row.partition(" ")
        out.setdefault(int(pid), []).append(json.loads(line))
    return out


def test_a_killed_child_is_respawned_and_shown_the_state_again(wired, tmp_path):
    bus, make = wired
    path = tmp_path / "got.jsonl"
    m = make([sys.executable, "-c", ECHO_CHILD, str(path)])
    m.start()
    first = m._proc.pid
    assert _until(lambda: m._ready)
    bus.confirm("pending:q", "Delete it?", ("yes", "no"))
    assert _until(lambda: any(e["type"] == "confirm"
                              for e in _received(path).get(first, [])))

    m._proc.kill()
    assert _until(lambda: m._proc is not None and m._proc.pid != first), \
        "the parent did not respawn the child"
    second = m._proc.pid
    assert _until(lambda: m._ready)
    assert _until(lambda: len(_received(path).get(second, [])) >= 2)
    replay = _received(path)[second]
    assert replay[0] == {"v": 3, "type": "lock", "locked": False}
    assert replay[1]["type"] == "confirm" and replay[1]["card_id"] == "pending:q"
    bus.reply("still here", "r1")
    assert _until(lambda: _received(path)[second][-1].get("text") == "still here")


def test_send_never_blocks_on_a_real_child_that_never_reads(wired):
    bus, make = wired
    m = make([sys.executable, "-c", DEAF_CHILD])
    m.start()
    assert _until(lambda: m._ready)
    done = threading.Event()
    started = time.monotonic()

    def flood():
        big = "x" * 65536          # one of these alone fills a pipe buffer
        for _ in range(300):
            m.send({"type": "status", "phase": "CLICKING", "detail": big})
        bus.confirm("pending:q", "Sure?", ("yes",))
        with bus.acting():
            pass
        done.set()
    threading.Thread(target=flood, daemon=True).start()
    assert done.wait(5.0), "send blocked on a child that does not read"
    assert time.monotonic() - started < 5.0
    kinds = [k for _, k, _ in m._queue]
    assert kinds[-3:] == ["confirm", "lock", "lock"]
    t0 = time.monotonic()
    m.stop()
    assert time.monotonic() - t0 < 5.0, "stop hung on the deaf child"
