# tests/test_overlay_manager.py
"""The overlay manager's lifecycle and two-way pipe, against a fake child.

Run with:  py -3.11 -m pytest tests/test_overlay_manager.py -v

`subprocess.Popen` is replaced by `FakeProc`, whose stdin can be made to stop
reading and whose stdout is fed by the test, so every case is deterministic
and nothing is spawned. `tests/test_overlay_ipc_e2e.py` repeats the important
ones against real child processes. Each manager gets its own `UiBus`, patched
in where `overlay_manager` looks it up.
"""
import json
import logging
import queue
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import assistant.overlay_manager as om
from assistant.io.overlay.ipc import encode
from assistant.io.status_broadcaster import StatusPhase
from assistant.io.ui_bus import UiBus
from assistant.overlay_manager import OverlayManager

MARKER = "MARKER-51c2-hunter2"
WAIT = 3.0


# ─── A fake child ────────────────────────────────────────────────────────────

class FakeStdin:
    def __init__(self, proc):
        self.proc = proc
        self.lines: list[str] = []
        self.reading = threading.Event()
        self.reading.set()
        self.stuck = threading.Event()  # set: a write that even a kill cannot end
        self.stuck.set()
        self.closed = False

    def write(self, s):
        self.stuck.wait()
        self.reading.wait()           # a child that stops reading blocks us
        if self.closed or self.proc.returncode is not None:
            raise BrokenPipeError()
        self.lines.append(s)
        if json.loads(s).get("cmd") == "quit" and self.proc.obeys_quit:
            self.proc._exit(0)

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self.reading.set()

    def events(self):
        return [json.loads(line) for line in list(self.lines)]


class FakeStdout:
    """Lines the test puts, read with `readline(limit)` like a text pipe."""
    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.buf = ""
        self.eof = False

    def readline(self, limit=-1):
        while "\n" not in self.buf and not self.eof:
            if 0 <= limit <= len(self.buf):
                break
            item = self.q.get()
            if item is None:
                self.eof = True
            else:
                self.buf += item
        n = self.buf.find("\n") + 1 or len(self.buf)
        if 0 <= limit < n:
            n = limit
        line, self.buf = self.buf[:n], self.buf[n:]
        return line

    def close(self):
        self.q.put(None)


class FakeProc:
    _next_pid = 1000

    def __init__(self, obeys_quit=True, obeys_terminate=True):
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.returncode = None
        self.obeys_quit = obeys_quit
        self.obeys_terminate = obeys_terminate
        self.calls: list[str] = []
        self.stdin = FakeStdin(self)
        self.stdout = FakeStdout()
        self._exited = threading.Event()

    def say(self, event):
        self.stdout.q.put(encode(event))

    def say_raw(self, line):
        self.stdout.q.put(line)

    def _exit(self, code):
        if self.returncode is None:
            self.returncode = code
            self._exited.set()
            self.stdout.q.put(None)   # EOF
            self.stdin.reading.set()

    def crash(self):
        self._exit(1)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.calls.append("wait")
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")
        if self.obeys_terminate:
            self._exit(-15)

    def kill(self):
        self.calls.append("kill")
        self._exit(-9)


def until(predicate, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def env():
    """A manager wired to a fresh bus and a fresh status broadcaster, with
    `Popen` yielding FakeProcs (kept in `procs`)."""
    from assistant.io.status_broadcaster import StatusBroadcaster
    bus = UiBus()
    status = StatusBroadcaster()
    procs: list[FakeProc] = []
    factory = {"make": lambda: FakeProc()}

    def popen(*args, **kwargs):
        p = factory["make"]()
        procs.append(p)
        return p

    with patch.object(om, "ui_bus", bus), patch.object(om, "status", status), \
         patch.object(om, "_pref_enabled", return_value=True), \
         patch.object(om.subprocess, "Popen", side_effect=popen) as popen_mock, \
         patch.object(om, "_STOP_GRACE_SECS", 0.3), \
         patch.object(om.atexit, "register"):
        managers: list[OverlayManager] = []

        def make(**kw):
            kw.setdefault("sweep_interval", 3600)
            m = OverlayManager(**kw)
            managers.append(m)
            return m
        yield {"bus": bus, "status": status, "procs": procs, "make": make,
               "popen": popen_mock, "factory": factory}
        for p in procs:
            p.stdin.stuck.set()
            p.stdin.reading.set()   # a test that failed mid-block must not hang teardown
        for m in managers:
            m.stop()


def _bounded(fn, *args, timeout=1.0):
    """`fn(*args)`, failing (not hanging) if it blocks."""
    t = threading.Thread(target=fn, args=args, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "blocked on a child that does not read"


def _send(m, event, timeout=1.0):
    _bounded(m.send, event, timeout=timeout)


def _ready(m, proc):
    proc.say({"type": "ready"})
    assert until(lambda: m._ready), "the manager never saw ready"


# ─── Lifecycle (kept from v2) ────────────────────────────────────────────────

def test_start_spawns_subprocess_and_wires_both_buses(env):
    m = env["make"]()
    m.start()
    assert env["popen"].call_count == 1
    kwargs = env["popen"].call_args.kwargs
    assert kwargs["stdout"] is subprocess.PIPE, "the child's stdout is the return pipe"
    assert kwargs["stderr"] is None, "the child's stderr is inherited"
    assert env["status"]._sink == m.send
    assert m.send in env["bus"]._subscribers


def test_start_is_idempotent(env):
    m = env["make"]()
    m.start()
    m.start()
    assert env["popen"].call_count == 1


def test_stop_sends_quit_then_waits(env):
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    m.stop()
    assert proc.stdin.events()[-1] == {"v": 3, "type": "cmd", "cmd": "quit"}
    assert proc.returncode == 0
    assert m.send not in env["bus"]._subscribers
    assert env["status"]._sink is None


def test_stop_terminates_a_child_that_ignores_quit(env):
    env["factory"]["make"] = lambda: FakeProc(obeys_quit=False)
    m = env["make"]()
    m.start()
    m.stop()
    assert env["procs"][0].returncode == -15


def test_pref_disabled_skips_spawn_and_breaks_nothing():
    bus = UiBus()
    with patch.object(om, "ui_bus", bus), \
         patch.object(om.subprocess, "Popen") as popen, \
         patch.object(om, "_pref_enabled", return_value=False):
        m = OverlayManager()
        m.start()
        assert not popen.called
        assert m.send not in bus._subscribers
        m.send({"type": "reply", "text": "x", "reply_id": "r", "final": True})
        bus.confirm("c1", "Sure?", ("yes",))
        with bus.acting():
            pass
        m.stop()
        assert m._sweeper is None


# ─── Nothing before ready; the replay after it ───────────────────────────────

def test_nothing_is_sent_before_ready(env):
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    env["bus"].reply("early", "r0")
    m.send({"type": "user_said", "text": "early"})
    time.sleep(0.1)
    assert proc.stdin.lines == []


def test_ready_replays_status_lock_and_open_cards_then_streams(env):
    bus = env["bus"]
    m = env["make"]()
    acting = bus.acting()
    acting.__enter__()
    try:
        bus.confirm("pending:q", "Delete it?", ("yes", "no"))
        bus.secret("s1", "recovery_phrase", "Save this", "a b c", ["/x"])
        bus.ask_secret("a1", "Phrase")
        bus.close_card("a1", "closed")
        m.start()
        proc = env["procs"][0]
        env["status"].set(StatusPhase.CLICKING, detail="Send")  # before ready
        _ready(m, proc)
        assert until(lambda: len(proc.stdin.lines) >= 4)
        replay = proc.stdin.events()
        assert [e["type"] for e in replay] == ["status", "lock", "confirm", "secret"]
        assert replay[0]["phase"] == "CLICKING"
        assert replay[1]["locked"] is True
        assert replay[2]["card_id"] == "pending:q"
        assert all(e["v"] == 3 for e in replay)
        bus.reply("live", "r1")
        assert until(lambda: proc.stdin.events()[-1].get("text") == "live")
    finally:
        acting.__exit__(None, None, None)
    assert until(lambda: proc.stdin.events()[-1] == {"v": 3, "type": "lock",
                                                     "locked": False})


def test_respawn_then_ready_replays_the_current_state(env):
    bus = env["bus"]
    m = env["make"]()
    m.start()
    first = env["procs"][0]
    _ready(m, first)
    bus.confirm("pending:q", "Delete it?", ("yes", "no"))
    bus.secret("s1", "studio_token", "Token", "tok", [])
    assert until(lambda: len(first.stdin.lines) >= 3)

    first.crash()
    assert until(lambda: len(env["procs"]) == 2), "no respawn after the child died"
    second = env["procs"][1]
    acting = bus.acting()
    acting.__enter__()   # the lock changes while the notch is down
    try:
        _ready(m, second)
        assert until(lambda: len(second.stdin.lines) >= 3)
        kinds = [(e["type"], e.get("card_id"), e.get("locked"))
                 for e in second.stdin.events()]
        assert kinds[:3] == [("lock", None, True), ("confirm", "pending:q", None),
                             ("secret", "s1", None)]
    finally:
        acting.__exit__(None, None, None)


def test_a_repeated_ready_replays_nothing_and_reaches_no_handler(env):
    got = []
    bus = env["bus"]
    m = env["make"]()
    m.set_handler(got.append)
    m.start()
    proc = env["procs"][0]
    assert not m.is_ready()
    bus.confirm("pending:q", "Delete it?", ("yes", "no"))
    _ready(m, proc)
    assert m.is_ready()
    replayed = lambda: [e for e in proc.stdin.events() if e["type"] == "confirm"]
    assert until(lambda: len(replayed()) == 1)
    proc.say({"type": "ready"})
    proc.say({"type": "stop"})                  # a marker after the repeat
    assert until(lambda: got and got[-1]["type"] == "stop")
    assert [e["type"] for e in got] == ["ready", "stop"]
    time.sleep(0.1)
    assert len(replayed()) == 1, "replayed twice"


def test_respawn_budget_still_holds(env):
    m = env["make"]()
    m.start()
    for i in range(5):
        proc = env["procs"][-1]
        proc.crash()
        until(lambda: len(env["procs"]) > i + 1 or m._silent_mode, timeout=1.0)
    assert until(lambda: m._silent_mode)
    assert env["popen"].call_count == 1 + om._RESPAWN_BUDGET
    count = env["popen"].call_count
    m.respawn()
    m.start()
    assert env["popen"].call_count == count
    m.send({"type": "lock", "locked": True})  # silent: a no-op, not an error


# ─── Never blocks; drops only status ─────────────────────────────────────────

def test_send_returns_promptly_when_the_child_never_reads(env):
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.reading.clear()           # the child stops reading
    done = threading.Event()

    def flood():
        for i in range(2000):
            m.send({"type": "status", "phase": "CLICKING", "detail": str(i)})
        for kind in ("lock", "secret", "confirm", "close_card"):
            m.send({"type": kind, "n": kind})
        done.set()
    threading.Thread(target=flood, daemon=True).start()
    try:
        assert done.wait(2.0), "send blocked on a child that does not read"
        kinds = [k for _, k, _ in m._queue]
        assert kinds.count("status") <= om._STATUS_HIGH_WATER
        assert kinds[-4:] == ["lock", "secret", "confirm", "close_card"]
        statuses = [json.loads(line)["detail"] for _, k, line in m._queue
                    if k == "status"]
        assert statuses[-1] == "1999", "the newest status was not kept"
    finally:
        proc.crash()    # unblock whatever is still writing, so teardown ends


def test_under_pressure_status_coalesces_to_the_newest_and_nothing_else_drops(env):
    m = env["make"](capacity=10, status_high_water=4)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.reading.clear()
    _send(m, {"type": "status", "phase": "A"})    # the writer blocks holding this
    assert until(lambda: not m._queue)
    for i in range(10):
        _send(m, {"type": "status", "phase": f"S{i}"})
    critical = [{"type": k, "i": i} for i, k in
                enumerate(["lock", "secret", "confirm", "close_card"] * 2)]
    for e in critical:
        _send(m, e)
    queued = [json.loads(line) for _, _, line in m._queue]
    others = [e for e in queued if e["type"] != "status"]
    assert [e["i"] for e in others] == list(range(8)), \
        "a critical event was dropped or reordered"
    phases = [e["phase"] for e in queued if e["type"] == "status"]
    assert len(phases) <= 4 and phases[-1] == "S9", phases
    proc.stdin.reading.set()
    assert until(lambda: [e.get("i") for e in proc.stdin.events()
                          if "i" in e] == list(range(8)))
    written = [e["phase"] for e in proc.stdin.events() if e["type"] == "status"]
    assert written[-1] == "S9", "the last status sent was not the last written"


def test_at_capacity_the_newest_status_survives_eviction(env):
    m = env["make"](capacity=6, status_high_water=6)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.reading.clear()
    _send(m, {"type": "lock", "locked": True})    # the writer blocks holding this
    assert until(lambda: not m._queue)
    for i in range(3):
        _send(m, {"type": "status", "phase": f"S{i}"})
    for i in range(3):
        _send(m, {"type": "close_card", "card_id": f"c{i}", "reason": "x"})
    _send(m, {"type": "close_card", "card_id": "c3", "reason": "x"})  # at capacity
    queued = [json.loads(line) for _, _, line in m._queue]
    assert [e.get("phase") for e in queued if e["type"] == "status"] == ["S2"]
    assert [e["card_id"] for e in queued if e["type"] == "close_card"] == \
        ["c0", "c1", "c2", "c3"]


def test_reply_pieces_drop_under_pressure_and_the_final_does_not(env):
    m = env["make"](capacity=10, status_high_water=2)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.reading.clear()
    _send(m, {"type": "lock", "locked": True})    # the writer blocks holding this
    assert until(lambda: not m._queue)
    _send(m, {"type": "user_said", "text": "a"})
    _send(m, {"type": "user_said", "text": "b"})  # at high water now
    for n in range(5):
        _send(m, {"type": "reply", "text": f"p{n}", "reply_id": "r1",
                  "final": False})
    _send(m, {"type": "reply", "text": "whole", "reply_id": "r1", "final": True})
    queued = [json.loads(line) for _, _, line in m._queue]
    assert [e["type"] for e in queued] == ["user_said", "user_said", "reply"]
    assert queued[-1]["final"] is True and queued[-1]["text"] == "whole"


def test_pieces_below_high_water_are_kept(env):
    m = env["make"](capacity=10, status_high_water=8)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    m.send({"type": "reply", "text": "p0", "reply_id": "r1", "final": False})
    assert until(lambda: any(e.get("text") == "p0" for e in proc.stdin.events()))


def test_a_child_that_stops_reading_entirely_is_restarted_and_replayed(env):
    bus = env["bus"]
    m = env["make"](capacity=4, status_high_water=2)
    m.start()
    first = env["procs"][0]
    _ready(m, first)
    first.stdin.reading.clear()
    env["factory"]["make"] = lambda: FakeProc()
    try:
        _bounded(bus.confirm, "pending:q", "Sure?", ("yes",))  # the writer blocks on this
        _bounded(bus.reply, "said while stalled", "r9")
        for i in range(8):
            _bounded(bus.secret, f"s{i}", "studio_token", "Token", "tok", [])
    except AssertionError:
        first.crash()   # release the blocked caller so teardown can finish
        raise
    assert until(lambda: len(env["procs"]) == 2), "a wedged child was not replaced"
    second = env["procs"][1]
    _ready(m, second)
    assert until(lambda: len(second.stdin.lines) >= 11)
    got = second.stdin.events()
    cards = [e.get("card_id") for e in got]
    assert cards[1:10] == ["pending:q"] + [f"s{i}" for i in range(8)], \
        "the replay did not restore what was lost with the queue"
    assert got[10].get("text") == "said while stalled", \
        "words queued when the child stalled were lost"
    assert m._respawn_attempts == [], "a stall spent the crash budget"
    assert len(m._wedge_attempts) == 1


# ─── From the child ──────────────────────────────────────────────────────────

def test_the_handler_gets_from_overlay_messages_only(env, caplog):
    got = []
    m = env["make"]()
    m.set_handler(got.append)
    m.start()
    proc = env["procs"][0]
    caplog.set_level(logging.DEBUG, logger="overlay_manager")
    _ready(m, proc)
    proc.say({"type": "chat", "text": MARKER})
    proc.say({"type": "secret_input", "card_id": "a1", "text": MARKER})
    proc.say({"type": "reply", "text": MARKER, "reply_id": "r", "final": True})
    proc.say_raw(MARKER + "\n")
    proc.say_raw(json.dumps({"v": 2, "type": "chat", "text": MARKER}) + "\n")
    proc.say({"type": "stop"})
    assert until(lambda: got and got[-1]["type"] == "stop")
    assert [e["type"] for e in got] == ["ready", "chat", "secret_input", "stop"]
    assert got[1]["text"] == MARKER
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "bad line" in logged and "only goes the other way" in logged
    assert MARKER not in logged and "hunter2" not in logged


def test_a_handler_that_raises_does_not_stop_the_reader(env, caplog):
    got = []

    def handler(event):
        if event["type"] == "chat":
            raise RuntimeError(MARKER)
        got.append(event)
    m = env["make"]()
    m.set_handler(handler)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.say({"type": "chat", "text": "boom"})
    proc.say({"type": "mic", "on": True})
    assert until(lambda: got and got[-1]["type"] == "mic")
    assert MARKER not in "\n".join(r.getMessage() for r in caplog.records)


def test_no_body_is_logged_when_encoding_fails(env, caplog):
    m = env["make"]()
    m.start()
    _ready(m, env["procs"][0])
    m.send({"type": "reply", "text": MARKER, "bad": object()})
    assert MARKER not in "\n".join(r.getMessage() for r in caplog.records)


# ─── Expired confirmation cards ──────────────────────────────────────────────

def _armed_card(bus, name, timeout):
    """A local-owned question with an open card, on `bus`."""
    from assistant.core.principal import LOCAL_PRINCIPAL, current_principal
    from assistant.pending import PendingRegistry, PendingState
    reg = PendingRegistry()
    with patch("assistant.pending._ui_bus", bus):
        state = reg.register(PendingState(name, timeout=timeout,
                                          answers=("yes", "no")))
        token = current_principal.set(LOCAL_PRINCIPAL)
        try:
            state.set({"op": "x"})
            bus.reply("Delete it?", "r1")
        finally:
            current_principal.reset(token)
    assert bus.is_open(state.card_id)
    return reg, state


def test_close_expired_cards_closes_a_lapsed_question_without_reading_it():
    bus = UiBus()
    got = []
    bus.subscribe(got.append)
    reg, state = _armed_card(bus, "t_expiry", timeout=0.05)
    with patch("assistant.pending._ui_bus", bus):
        assert reg.close_expired_cards() == 0, "closed before it expired"
        time.sleep(0.1)
        assert reg.close_expired_cards() == 1
        assert reg.close_expired_cards() == 0
    assert got[-1] == {"type": "close_card", "card_id": "pending:t_expiry:1",
                       "reason": "expired"}
    assert not bus.is_open(state.card_id)
    assert state._payload is not None, "the sweep must not clear the state itself"


def test_close_expired_cards_leaves_a_live_question_alone():
    bus = UiBus()
    reg, state = _armed_card(bus, "t_live", timeout=60)
    with patch("assistant.pending._ui_bus", bus):
        assert reg.close_expired_cards() == 0
    assert bus.is_open(state.card_id)


def test_the_sweeper_closes_an_expired_card_on_the_notch(env):
    bus = env["bus"]
    reg, state = _armed_card(bus, "t_sweep", timeout=0.2)
    with patch("assistant.pending._ui_bus", bus), \
         patch("assistant.pending.pending_registry", reg):
        m = env["make"](sweep_interval=0.05)
        m.start()
        proc = env["procs"][0]
        _ready(m, proc)
        assert until(lambda: any(e["type"] == "confirm"
                                 for e in proc.stdin.events()))
        assert until(lambda: proc.stdin.events()[-1] == {
            "v": 3, "type": "close_card", "card_id": "pending:t_sweep:1",
            "reason": "expired"}), "the expired card stayed open"
    assert state._payload is not None, "nothing read the state"


def test_close_card_if_asks_due_under_the_bus_lock():
    bus = UiBus()
    bus.confirm("c1", "Sure?", ("yes",))
    seen = []

    def probe():
        got = bus._lock.acquire(timeout=0.05)
        seen.append(got)
        if got:
            bus._lock.release()

    def due():
        # Held by this thread, the bus lock cannot be taken by another.
        t = threading.Thread(target=probe)
        t.start()
        t.join()
        return True
    assert bus.close_card_if("c1", "expired", due) is True
    assert seen == [False], "due() ran outside the bus lock"
    assert bus.close_card_if("c1", "expired", lambda: True) is False


# ─── Review fixes: early words, budgets, line bound, pipe close ──────────────

def test_words_published_before_ready_follow_the_replay(env):
    bus = env["bus"]
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    from assistant.core.principal import LOCAL_PRINCIPAL, current_principal
    token = current_principal.set(LOCAL_PRINCIPAL)
    try:
        bus.user_said("hello")
        bus.reply("piece", "r1", final=False)       # dropped: the final follows
        bus.reply("hi there", "r1")
        bus.notice("done", "Finished", "body")
        bus.secret("s1", "recovery_phrase", "Save", "a b c", [])
        m.send({"type": "secret", "card_id": "s2", "kind": "k", "title": "t",
                "body": MARKER, "forbidden_dirs": []})
    finally:
        current_principal.reset(token)
    assert all(MARKER not in line for line in m._early), "a secret was buffered"
    _ready(m, proc)
    assert until(lambda: len(proc.stdin.lines) >= 5)
    got = [(e["type"], e.get("text") or e.get("card_id") or e.get("title"))
           for e in proc.stdin.events()]
    assert got == [("lock", None), ("secret", "s1"), ("user_said", "hello"),
                   ("reply", "hi there"), ("notice", "Finished")], got


def test_the_early_buffer_is_bounded_and_keeps_the_newest(env):
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    for i in range(om._EARLY_MAX * 3):
        m.send({"type": "reply", "text": f"t{i}", "reply_id": f"r{i}",
                "final": True})
    assert len(m._early) == om._EARLY_MAX
    _ready(m, proc)
    assert until(lambda: len(proc.stdin.lines) >= 1 + om._EARLY_MAX)
    texts = [e["text"] for e in proc.stdin.events() if e["type"] == "reply"]
    assert texts == [f"t{i}" for i in range(om._EARLY_MAX * 2, om._EARLY_MAX * 3)]


def test_nothing_is_buffered_with_the_overlay_off():
    bus = UiBus()
    with patch.object(om, "ui_bus", bus), \
         patch.object(om.subprocess, "Popen"), \
         patch.object(om, "_pref_enabled", return_value=False):
        m = OverlayManager()
        m.start()
        m.send({"type": "reply", "text": "x", "reply_id": "r", "final": True})
        assert len(m._early) == 0


def test_stall_restarts_have_their_own_budget_and_end(env):
    m = env["make"](capacity=2, status_high_water=2)
    m.start()
    for n in range(om._RESPAWN_BUDGET + 2):
        proc = env["procs"][-1]
        if m._silent_mode:
            break
        _ready(m, proc)
        proc.stdin.reading.clear()
        before = len(env["procs"])
        for i in range(4):
            _send(m, {"type": "lock", "locked": bool(i % 2)})
        until(lambda: len(env["procs"]) > before or m._silent_mode)
    assert until(lambda: m._silent_mode), "stall restarts never stopped"
    assert env["popen"].call_count == 1 + om._RESPAWN_BUDGET
    assert m._respawn_attempts == [], "stalls spent the crash budget"


def test_a_stall_leaves_the_crash_budget_whole(env):
    m = env["make"](capacity=2, status_high_water=2)
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.reading.clear()
    for i in range(4):
        _send(m, {"type": "lock", "locked": bool(i % 2)})
    assert until(lambda: len(env["procs"]) == 2)
    for i in range(om._RESPAWN_BUDGET):
        env["procs"][-1].crash()
        assert until(lambda: len(env["procs"]) == 3 + i), "crash budget short"
    assert not m._silent_mode


def test_an_overlong_line_from_the_child_is_discarded(env, caplog):
    got = []
    with patch.object(om, "_MAX_LINE", 200):
        m = env["make"]()
        m.set_handler(got.append)
        m.start()
        proc = env["procs"][0]
        _ready(m, proc)
        big = encode({"type": "chat", "text": MARKER * 50})
        for k in range(0, len(big), 64):          # arrives in pieces
            proc.say_raw(big[k:k + 64])
        proc.say({"type": "chat", "text": "short"})
        assert until(lambda: got and got[-1].get("text") == "short")
    assert [e["type"] for e in got] == ["ready", "chat"]
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "overlong" in logged and MARKER not in logged


def test_stop_waits_after_kill(env):
    env["factory"]["make"] = lambda: FakeProc(obeys_quit=False,
                                              obeys_terminate=False)
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    m.stop()
    assert "kill" in proc.calls
    assert proc.calls[proc.calls.index("kill") + 1:] == ["wait"], proc.calls


def test_a_pipe_is_not_closed_under_a_thread_still_using_it(env):
    m = env["make"]()
    m.start()
    proc = env["procs"][0]
    _ready(m, proc)
    proc.stdin.stuck.clear()            # the next write never returns
    _send(m, {"type": "lock", "locked": True})
    time.sleep(0.1)
    t0 = time.monotonic()
    _bounded(m.stop, timeout=6.0)
    assert time.monotonic() - t0 < 6.0
    assert proc.stdin.closed is False, "closed a pipe a writer was still inside"
    proc.stdin.stuck.set()


# ─── Told when a child is gone ───────────────────────────────────────────────

def test_on_gone_is_called_when_the_child_dies_and_is_replaced(env):
    gone = []
    m = env["make"]()
    m.set_on_gone(lambda: gone.append(1))
    m.start()
    _ready(m, env["procs"][0])
    env["procs"][0].crash()
    assert until(lambda: len(env["procs"]) == 2), "no respawn"
    assert until(lambda: len(gone) >= 1), "a dead child was not reported"


def test_on_gone_is_called_when_the_child_is_stopped(env):
    gone = []
    m = env["make"]()
    m.set_on_gone(lambda: gone.append(1))
    m.start()
    _ready(m, env["procs"][0])
    m.stop()
    assert gone, "a stopped child was not reported"


def test_on_gone_is_called_when_the_manager_goes_silent(env):
    gone = []
    m = env["make"]()
    m.set_on_gone(lambda: gone.append(1))
    m.start()
    for i in range(om._RESPAWN_BUDGET + 2):
        env["procs"][-1].crash()
        until(lambda: len(env["procs"]) > i + 1 or m._silent_mode, timeout=1.0)
    assert until(lambda: m._silent_mode)
    assert until(lambda: len(gone) == len(env["procs"])), (
        f"{len(env['procs'])} children ended, {len(gone)} reported gone")


def test_an_on_gone_that_raises_breaks_nothing(env, caplog):
    def boom():
        raise RuntimeError(MARKER)
    m = env["make"]()
    m.set_on_gone(boom)
    m.start()
    env["procs"][0].crash()
    assert until(lambda: len(env["procs"]) == 2), "a raising on_gone stopped the respawn"
    assert MARKER not in caplog.text


# ─── A notch that cannot start here ──────────────────────────────────────────

def test_a_child_that_cannot_start_is_not_respawned_and_tenka_carries_on(env, caplog):
    """Qt missing or the window would not load: the child exits with
    `EXIT_UNAVAILABLE`. Another child would fail the same way, so none is
    started -- no crash loop -- and sending stays a harmless no-op."""
    from assistant.io.overlay.ipc import EXIT_UNAVAILABLE
    gone = []
    m = env["make"]()
    m.set_on_gone(lambda: gone.append(1))
    m.start()
    with caplog.at_level(logging.ERROR, logger="overlay_manager"):
        env["procs"][0]._exit(EXIT_UNAVAILABLE)
        assert until(lambda: m._silent_mode), "the manager kept trying"
    time.sleep(0.2)
    assert len(env["procs"]) == 1, "a child that cannot start was started again"
    assert "unavailable" in caplog.text and "keeps running" in caplog.text
    assert gone == [1]
    m.start()
    m.send({"type": "reply", "text": "x", "reply_id": "r", "final": True})
    assert len(env["procs"]) == 1


def test_an_ordinary_crash_is_still_respawned(env):
    m = env["make"]()
    m.start()
    env["procs"][0]._exit(1)
    assert until(lambda: len(env["procs"]) == 2)
    assert not m._silent_mode


def test_the_console_is_told_the_notch_is_up_only_when_it_says_ready(env, caplog):
    """The startup text cannot know whether the notch will start, so the
    manager says so itself, once, when the first child is drawing."""
    m = env["make"]()
    with caplog.at_level(logging.INFO, logger="overlay_manager"):
        m.start()
        time.sleep(0.1)
        assert "notch is ready" not in caplog.text, "claimed before ready"
        _ready(m, env["procs"][0])
        assert "notch is ready" in caplog.text
        env["procs"][0].crash()
        assert until(lambda: len(env["procs"]) == 2)
        _ready(m, env["procs"][1])
    assert caplog.text.count("notch is ready") == 1, "said once, not per respawn"


# ─── Whether a private card can be seen ──────────────────────────────────────
#
# A caller asks the person about a private card only if one is on a screen
# (`UiBus.can_show_private`). The manager is what knows: a child up and ready.

def test_a_private_card_shows_only_while_a_child_is_up_and_ready(env):
    bus = env["bus"]
    m = env["make"]()
    assert bus.can_show_private() is False, "nothing started, yet a card shows"
    m.start()
    assert bus.can_show_private() is False, "started but not ready"
    _ready(m, env["procs"][0])
    assert bus.can_show_private() is True
    m.stop()
    assert bus.can_show_private() is False, "stopped, yet a card shows"


def test_no_private_card_shows_with_the_notch_switched_off():
    bus = UiBus()
    with patch.object(om, "ui_bus", bus), \
         patch.object(om.subprocess, "Popen") as popen, \
         patch.object(om, "_pref_enabled", return_value=False):
        m = OverlayManager()
        m.start()
        assert not popen.called
        assert bus.can_show_private() is False
        m.stop()


def test_no_private_card_shows_once_the_notch_is_unavailable(env):
    from assistant.io.overlay.ipc import EXIT_UNAVAILABLE
    m = env["make"]()
    m.start()
    _ready(m, env["procs"][0])
    assert env["bus"].can_show_private() is True
    env["procs"][0]._exit(EXIT_UNAVAILABLE)
    assert until(lambda: m._silent_mode)
    assert env["bus"].can_show_private() is False


def test_no_private_card_shows_once_the_respawn_budget_is_spent(env):
    m = env["make"]()
    m.start()
    for i in range(5):
        env["procs"][-1].crash()
        until(lambda: len(env["procs"]) > i + 1 or m._silent_mode, timeout=1.0)
    assert until(lambda: m._silent_mode)
    assert env["bus"].can_show_private() is False
