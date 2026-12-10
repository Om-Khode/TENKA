"""Triggers and the read/redact/ask/store pipeline. Fake reader, model, clock.

Nothing here starts a real keyboard listener, window hook or UI Automation."""
import logging

import pytest

from assistant import config
from assistant.automation import activity_watcher as aw
from assistant.automation.event_bus import EventBus
from assistant.automation.focus_reader import FocusText
from assistant.core.activity import ActivityStore

EXCERPT = "notes about zebramarker migration"
REPLY = '{"activity":"writing","topic":"migration","confidence":0.9}'


class Rig:
    def __init__(self):
        self.now = 1000.0
        self.app, self.status = "someapp", "ok"
        self.window_app = ""
        self.edited = True  # False: the field holds the same text every time
        self.reply = REPLY
        self.reads, self.asks = 0, []
        self.during_ask = lambda: None
        self.synthetic = False
        self.store = ActivityStore()
        self.watcher = aw.ActivityWatcher(
            self.store, reader=self.read, ask=self.ask,
            clock=lambda: self.now, synthetic=lambda: self.synthetic)

    def read(self, *, limit, allowed, skip_pid):
        self.skip_pid = skip_pid
        if not allowed(self.app):
            return FocusText("not_allowed", self.app, "")
        self.reads += 1
        text = EXCERPT + (f" {self.reads}" if self.edited else "")
        text = text if self.status == "ok" else ""
        return FocusText(self.status, self.app, text, self.window_app or self.app)

    def ask(self, excerpt, app, *, route):
        self.asks.append((excerpt, app, route))
        self.during_ask()
        return self.reply

    def run(self, seconds, step=0.5):
        for _ in range(int(seconds / step)):
            self.now += step
            self.watcher.tick()

    def type(self, n):
        for _ in range(n):
            self.watcher.note_key()

    def state(self):
        return self.store.get(now=self.now, expiry_secs=600)


@pytest.fixture
def rig(monkeypatch):
    for key, value in {
        "ACTIVITY_ENABLED": True, "ACTIVITY_DEFAULT_POLICY": "local",
        "ACTIVITY_APP_POLICIES": "", "ACTIVITY_MIN_CHARS": 10,
        "ACTIVITY_PAUSE_SECS": 5.0, "ACTIVITY_MIN_GAP_SECS": 60.0,
        "ACTIVITY_EXPIRY_SECS": 600.0, "ACTIVITY_EXCERPT_CHARS": 600,
        "ACTIVITY_MIN_CONFIDENCE": 0.6,
    }.items():
        monkeypatch.setattr(config, key, value)
    return Rig()


def test_no_trigger_no_read(rig):
    rig.run(600)
    assert rig.reads == 0


def test_too_little_typing_is_no_trigger(rig):
    rig.type(9)
    rig.run(60)
    assert rig.reads == 0


def test_typing_then_pause_reads_once(rig):
    rig.type(10)
    rig.run(4)
    assert rig.reads == 0, "read before the pause"
    rig.run(300)
    assert rig.reads == 1
    assert rig.state().topic == "migration"


def test_focus_change_reads_once_after_settling(rig):
    rig.watcher.note_focus_change()
    rig.watcher.tick()
    assert rig.reads == 0
    rig.run(300)
    assert rig.reads == 1


def test_triggers_inside_the_gap_are_held_and_run_once(rig):
    rig.watcher.note_focus_change()
    rig.run(10)
    rig.watcher.note_focus_change()
    rig.run(5)
    rig.type(10)
    rig.run(10)
    assert len(rig.asks) == 1, "asked again inside the gap"
    rig.run(300)
    assert len(rig.asks) == 2, "held triggers must run exactly once"


@pytest.mark.parametrize("setup", [{"status": "empty"}, {"app": "offapp"}])
def test_a_reading_that_reaches_no_model_starts_no_gap(rig, monkeypatch, setup):
    monkeypatch.setattr(config, "ACTIVITY_APP_POLICIES", "offapp:off")
    for key, value in setup.items():
        setattr(rig, key, value)
    rig.watcher.note_focus_change()
    rig.run(5)
    rig.app, rig.status = "someapp", "ok"
    rig.type(10)
    rig.run(6)
    assert len(rig.asks) == 1


def test_a_call_with_no_reply_still_starts_the_gap(rig):
    rig.reply = None
    rig.watcher.note_focus_change()
    rig.run(10)
    rig.watcher.note_focus_change()
    rig.run(20)
    assert len(rig.asks) == 1


def test_stop_forgets_a_held_trigger(rig):
    rig.watcher.note_focus_change()
    rig.run(10)
    rig.watcher.note_focus_change()
    rig.run(5)
    rig.watcher.stop()
    rig.run(300)
    assert len(rig.asks) == 1


def test_synthetic_typing_is_not_counted(rig):
    rig.synthetic = True
    rig.type(50)
    rig.synthetic = False
    rig.run(60)
    assert rig.reads == 0


def test_note_key_takes_no_key_and_keeps_none(rig):
    with pytest.raises(TypeError):
        rig.watcher.note_key("a")


def trigger(rig):
    rig.watcher.note_focus_change()
    rig.run(2)


def test_excerpt_is_not_kept_or_logged(rig, caplog):
    caplog.set_level(logging.DEBUG)
    trigger(rig)
    assert rig.asks
    assert "zebramarker" not in repr(vars(rig.watcher)) + repr(rig.state()) + caplog.text


def test_model_failure_does_not_log_the_excerpt(rig, caplog):
    caplog.set_level(logging.DEBUG)

    def boom():
        raise RuntimeError(EXCERPT)
    rig.during_ask = boom
    trigger(rig)
    assert rig.asks and rig.state() is None
    assert "zebramarker" not in caplog.text


def test_app_off_is_not_read(rig, monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_APP_POLICIES", "someapp:off")
    trigger(rig)
    assert rig.reads == 0 and rig.asks == []


def test_route_follows_the_app_that_was_read(rig, monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_APP_POLICIES", "otherapp:cloud")
    rig.app = "otherapp"
    trigger(rig)
    assert rig.asks[0][1:] == ("otherapp", "cloud")


def test_disabled_reads_nothing(rig, monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_ENABLED", False)
    trigger(rig)
    assert rig.reads == 0


def test_unreadable_control_asks_nothing(rig):
    rig.status = "protected"
    trigger(rig)
    assert rig.asks == []


# ─── TENKA's own windows and recognisable secrets ───────────────────────────

class _Element:
    """A focused element in some process. Its text is asked for only through
    `read_element`, which the reader reaches only past every refusal."""
    def __init__(self, pid):
        self.CurrentProcessId = pid
        self.CurrentIsPassword = False


def _fake_desktop(pid, read):
    """`read_focused_control` with the desktop replaced: no window is read."""
    import functools
    from assistant.automation import focus_reader

    def element_text(element, *, limit, uia):
        read.append(element.CurrentProcessId)
        return "ok", EXCERPT
    return functools.partial(
        focus_reader.read_focused_control,
        get_focused=lambda: (_Element(pid), None),
        process_name=lambda p: "someapp", foreground_name=lambda: "someapp"),         element_text


@pytest.mark.parametrize("pid,reads", [("self", 0), ("other", 1)])
def test_tenkas_own_process_is_never_read(rig, monkeypatch, pid, reads):
    import os
    from assistant.automation import focus_reader
    read = []
    reader, element_text = _fake_desktop(
        os.getpid() if pid == "self" else os.getpid() + 100_000, read)
    monkeypatch.setattr(focus_reader, "read_element", element_text)
    rig.watcher._reader = reader
    trigger(rig)
    assert len(read) == reads and len(rig.asks) == reads


def test_a_process_tenka_started_counts_as_its_own():
    import os
    import subprocess
    import sys
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        assert aw._own_process(child.pid)
    finally:
        child.kill()
        child.wait()
    assert aw._own_process(os.getpid())
    assert not aw._own_process(os.getppid()), "control: our parent is not ours"


def test_the_watcher_hands_the_reader_its_own_process_check(rig):
    trigger(rig)
    assert rig.skip_pid is aw._own_process


def test_a_secret_shaped_excerpt_is_masked_before_redaction(rig, monkeypatch):
    from assistant.io.backup import phrase_shape  # noqa: F401 -- registers
    phrase = ("legal winner thank year wave sausage worth useful legal winner "
              "thank yellow")
    seen = []
    monkeypatch.setattr(aw, "redact_secrets_strict",
                        lambda t: seen.append(t) or t)
    rig.watcher._reader = lambda **kw: FocusText("ok", "someapp", phrase, "someapp")
    trigger(rig)
    assert rig.asks == [] and "winner" not in repr(seen)


class _TextElement:
    """A focused text control holding `text`, caret at its end, read through
    the real `read_element`. No UI Automation."""
    CurrentIsPassword = False

    def __init__(self, text):
        self.text = text

    def GetCurrentPattern(self, _id):
        return self

    def QueryInterface(self, _iface):
        return self

    DocumentRange = object()

    def GetSelection(self):
        owner = self

        class _Selection:
            Length = 1

            def GetElement(self, _i):
                return owner
        return _Selection()

    def Clone(self):
        return self

    def MoveEndpointByUnit(self, *_):
        pass

    def CompareEndpoints(self, *_):
        return 0

    def GetText(self, _n):
        return self.text


def test_a_recovery_file_open_in_an_editor_reaches_the_model_without_the_key(rig):
    from assistant.automation import focus_reader
    from assistant.io.backup import phrase_shape  # noqa: F401 -- registers
    from assistant.io.overlay import secret_file
    phrase = ("legal winner thank year wave sausage worth useful legal winner "
              "thank yellow")
    file_text = secret_file.recovery_file_text(phrase).replace("\n", "\r\n")
    status, excerpt = focus_reader.read_element(
        _TextElement(file_text), limit=600, uia=focus_reader._Constants)
    assert status == "ok" and "winner" in excerpt, "control: the key was read"
    rig.watcher._reader = lambda **kw: FocusText("ok", "someapp", excerpt, "someapp")
    trigger(rig)
    assert len(rig.asks) == 1, "the rest of the file still counts as activity"
    sent = rig.asks[0][0]
    assert "winner" not in sent and "yellow" not in sent
    assert secret_file.RECOVERY_FILE_HEADER in sent


@pytest.mark.parametrize("per_line", [6, 3])
def test_a_phrase_wrapped_over_several_lines_is_masked(rig, per_line):
    from assistant.automation import focus_reader
    from assistant.io.backup import phrase_shape  # noqa: F401 -- registers
    words = ("legal winner thank year wave sausage worth useful legal winner "
             "thank yellow").split()
    wrapped = "\r\n".join(" ".join(words[i:i + per_line])
                          for i in range(0, len(words), per_line))
    status, excerpt = focus_reader.read_element(
        _TextElement(wrapped), limit=600, uia=focus_reader._Constants)
    assert status == "ok" and excerpt.count("\n") == 12 // per_line - 1
    rig.watcher._reader = lambda **kw: FocusText("ok", "someapp", excerpt, "someapp")
    trigger(rig)
    assert all("winner" not in a[0] for a in rig.asks), "the phrase reached the model"


def test_excerpt_is_redacted_before_the_model(rig, monkeypatch):
    monkeypatch.setattr(aw, "redact_secrets_strict", lambda t: "clean replacement text here")
    trigger(rig)
    assert rig.asks[0][0] == "clean replacement text here"


def test_redaction_failure_sends_nothing(rig, monkeypatch):
    def boom(_):
        raise RuntimeError("down")
    monkeypatch.setattr(aw, "redact_secrets_strict", boom)
    trigger(rig)
    assert rig.reads == 1 and rig.asks == []


@pytest.mark.parametrize("key,value", [
    ("ACTIVITY_ENABLED", False),
    ("ACTIVITY_APP_POLICIES", "someapp:off"),
])
def test_setting_changed_during_the_call_discards_the_result(rig, monkeypatch, key, value):
    rig.during_ask = lambda: monkeypatch.setattr(config, key, value)
    trigger(rig)
    assert rig.asks and rig.state() is None


@pytest.mark.parametrize("reply", [None, "nonsense"])
def test_failed_reply_neither_creates_nor_refreshes(rig, reply):
    rig.reply = reply
    trigger(rig)
    assert rig.state() is None
    rig.run(60)
    rig.reply = REPLY
    trigger(rig)
    seen = rig.state().observed_at
    rig.run(60)
    rig.reply = reply
    trigger(rig)
    assert rig.state().observed_at == seen


# ─── Event bus listeners ─────────────────────────────────────────────────────

def test_bus_listeners_receive_events_and_may_raise(monkeypatch):
    # Settling would hold the focus event on a timer; this is about delivery.
    monkeypatch.setattr(config, "EVENT_MONITOR_FOCUS_SETTLE_SECS", 0, raising=False)
    bus, seen = EventBus(), []

    def bad(_):
        raise RuntimeError("listener")
    bus.add_event_listener(bad)
    bus.add_event_listener(seen.append)
    matched = []
    bus._active_monitors = [{"id": 1, "event_type": "window_focus"}]
    bus._eval_condition = lambda m, e: matched.append(1) and False
    bus._dispatch_event({"event_type": "window_focus"})
    assert seen and matched
    bus.remove_event_listener(seen.append)
    bus._dispatch_event({"event_type": "window_focus"})
    assert len(seen) == 1


def test_start_wires_both_triggers_and_stop_unwires(rig):
    bus, built = EventBus(), []

    class Listener:
        def __init__(self, on_press):
            self.on_press, self.running = on_press, False
            built.append(self)

        def start(self):
            self.running = True

        def stop(self):
            self.running = False

    rig.watcher.start(bus=bus, listener_factory=Listener)
    try:
        for _ in range(10):
            built[0].on_press("q")
        assert rig.watcher._keys == 10
        bus._dispatch_event({"event_type": "window_title"})
        assert rig.watcher._focus_at is None
        bus._dispatch_event({"event_type": "window_focus"})
        assert rig.watcher._focus_at is not None
    finally:
        rig.watcher.stop()
    assert built[0].running is False and bus._listeners == []


@pytest.mark.parametrize("policies,route", [
    ("outerapp:cloud", "local"),
    ("someapp:cloud", "local"),
    ("someapp:cloud,outerapp:cloud", "cloud"),
    ("someapp:cloud,outerapp:off", None),
])
def test_route_is_the_stricter_of_element_and_window(rig, monkeypatch, policies, route):
    monkeypatch.setattr(config, "ACTIVITY_APP_POLICIES", policies)
    rig.window_app = "outerapp"
    trigger(rig)
    assert [a[2] for a in rig.asks] == ([route] if route else [])


def test_window_app_switched_off_during_the_call_discards(rig, monkeypatch):
    rig.window_app = "outerapp"
    rig.during_ask = lambda: monkeypatch.setattr(
        config, "ACTIVITY_APP_POLICIES", "outerapp:off")
    trigger(rig)
    assert rig.asks and rig.state() is None


def test_injected_key_events_are_not_counted(rig):
    built = []

    class Listener:
        def __init__(self, on_press):
            self.on_press = on_press
            built.append(self)

        def start(self):
            pass

        def stop(self):
            pass

    rig.watcher.start(bus=EventBus(), listener_factory=Listener)
    try:
        for _ in range(20):
            built[0].on_press("q", True)
        assert rig.watcher._keys == 0
        built[0].on_press("q", False)
        assert rig.watcher._keys == 1
    finally:
        rig.watcher.stop()


def test_pynput_hands_the_callback_its_injected_flag():
    """Without this the `injected` argument is silently trimmed away."""
    util = pytest.importorskip("pynput._util")
    import inspect
    seen = []
    rig_callback = aw._key_callback(lambda: seen.append("counted"))
    wrapped = util.AbstractListener._wrap(None, rig_callback, 2)
    assert len(inspect.signature(wrapped).parameters) == 2
    wrapped("q", True)
    wrapped("q", False)
    assert seen == ["counted"]


# Every way a trigger can end is logged, without content.
@pytest.mark.parametrize("setup,expected", [
    ({}, "stored writing"),
    ({"status": "no_caret"}, "nothing read from someapp: no_caret"),
    ({"reply": None}, "no reply"),
    ({"reply": "not json"}, "unusable reply"),
])
def test_each_outcome_is_logged_without_content(rig, caplog, setup, expected):
    for key, value in setup.items():
        setattr(rig, key, value)
    with caplog.at_level(logging.DEBUG, logger="activity"):
        rig.type(10)
        rig.run(10)
    assert expected in caplog.text
    assert "zebramarker" not in caplog.text and "migration" not in caplog.text


def test_a_held_trigger_is_logged_once(rig, caplog):
    rig.watcher.note_focus_change()
    rig.run(10)
    with caplog.at_level(logging.INFO, logger="activity"):
        rig.type(10)
        rig.run(10)
    assert caplog.text.count("trigger held") == 1


# Switching back to an untouched field must not cost another model call.
def switch(rig, after):
    rig.run(after)
    rig.watcher.note_focus_change()
    rig.run(5)


def test_unchanged_text_refreshes_without_a_call(rig, caplog):
    rig.edited = False
    switch(rig, 0)
    first = rig.state()
    rig.reply = '{"activity":"reading","topic":"migration","confidence":0.9}'
    with caplog.at_level(logging.INFO, logger="activity"):
        switch(rig, 100)
    got = rig.state()
    assert len(rig.asks) == 1
    assert got.activity == "writing" and got.since == first.since
    assert got.observed_at > first.observed_at
    assert "unchanged" in caplog.text and "zebramarker" not in caplog.text


def test_unchanged_text_starts_no_gap(rig):
    rig.edited = False
    switch(rig, 0)
    switch(rig, 100)
    rig.edited = True
    switch(rig, 1)
    assert len(rig.asks) == 2


@pytest.mark.parametrize("change", ["app", "policy", "expired", "no_reply"])
def test_the_same_text_is_asked_again(rig, monkeypatch, change):
    rig.edited = False
    if change == "no_reply":
        rig.reply = None
    switch(rig, 0)
    if change == "app":
        rig.app = "otherapp"
    if change == "policy":
        monkeypatch.setattr(config, "ACTIVITY_APP_POLICIES", "someapp:cloud")
    switch(rig, 700 if change == "expired" else 100)
    assert len(rig.asks) == 2


def test_another_apps_reading_replaces_the_remembered_one(rig):
    rig.edited = False
    switch(rig, 0)
    rig.app = "otherapp"
    switch(rig, 100)
    rig.app = "someapp"
    switch(rig, 100)
    assert len(rig.asks) == 3 and rig.state().app == "someapp"


def test_the_text_itself_is_not_kept(rig):
    switch(rig, 0)
    kept = repr(vars(rig.watcher))
    assert "zebramarker" not in kept


# A character or two says nothing about what the user is doing.
@pytest.mark.parametrize("text,asked", [("a" * 19, 0), (" a " + " " * 40, 0), ("a" * 20, 1)])
def test_too_little_text_reaches_no_model(rig, monkeypatch, caplog, text, asked):
    rig.watcher._reader = lambda **kw: FocusText("ok", "someapp", text, "someapp")
    with caplog.at_level(logging.INFO, logger="activity"):
        rig.watcher.note_focus_change()
        rig.run(5)
    assert len(rig.asks) == asked
    assert ("too short" in caplog.text) == (not asked)
    assert (rig.watcher._last_call is None) == (not asked), "gap started without a call"
