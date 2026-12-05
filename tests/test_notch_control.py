"""What the notch sends back, and what the main process does with it.

`NotchControl.handle` runs on `overlay_manager`'s reader thread with messages
from a child process, which is untrusted. Pinned here:

- `chat` enqueues exactly `("chat", text)` -- the existing local source --
  and nothing for empty or malformed text;
- a card button answers only the confirm card on screen now, with one of
  its own answers; a stale card id is ignored;
- a confirmation armed by a voice turn is answered by notch text through the
  real queued-item path and the existing ownership check, and one armed by a
  device is not;
- while TENKA is acting, everything except `stop` is dropped -- here, not
  only in the notch -- and `stop` asks for an abort as "notch";
- `mic` drives `on_unity_event`'s own start and stop of recording;
- settings are saved on the loop, re-checked against the lock there, and the
  notch is sent the result, the rows and its prefs; dragged positions are
  saved with validation;
- no message body reaches the log.

Nothing here records, plays, or touches the desktop: the recorder, the
pipeline and the bridge are fakes, and no model is called.

Run with:  py -3.11 -m pytest tests/test_notch_control.py -v
"""
import asyncio
import logging
import os
import pathlib
import queue
import sys
import threading

import pytest

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(_ROOT / "tests"))

from assistant import notch_control  # noqa: E402
from assistant.io.ui_bus import ui_bus  # noqa: E402
from assistant.notch_control import NotchControl  # noqa: E402

from test_6a5_predispatch_gate import turn  # noqa: E402,F401

SECRET = "zebra-PLUM-4471-body"


# ─── Fakes ───────────────────────────────────────────────────────────────────

class FakeLoop:
    """Holds what `call_soon_threadsafe` is handed until `run()`."""

    def __init__(self):
        self.pending = []

    def call_soon_threadsafe(self, fn, *args):
        self.pending.append((fn, args))

    def run(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)


class FakeSettings:
    def __init__(self, result=None, raises=None):
        self.saved = []
        self.result = result or {"saved": True, "reason": "", "needs_restart": False}
        self.raises = raises

    def save(self, key, value):
        if self.raises:
            raise self.raises
        self.saved.append((key, value))
        return self.result

    def rows(self):
        return [{"key": "made_up", "value": 1}]


class FakeAbort:
    def __init__(self):
        self.reasons = []

    def request_abort(self, reason="user"):
        self.reasons.append(reason)


@pytest.fixture(autouse=True)
def _clean_bus():
    ui_bus._open.clear()
    ui_bus._awaiting.clear()
    ui_bus._acting = 0
    yield
    ui_bus._open.clear()
    ui_bus._awaiting.clear()
    ui_bus._acting = 0


@pytest.fixture
def aborts(monkeypatch):
    fake = FakeAbort()
    monkeypatch.setattr(notch_control, "abort", fake)
    return fake


class Rig:
    def __init__(self, settings=None):
        self.queue = queue.Queue()
        self.loop = FakeLoop()
        self.mics = []
        self.sent = []
        self.settings = settings or FakeSettings()

        async def on_mic(on):
            self.mics.append(on)

        self.control = NotchControl(self.queue, self.loop, on_mic,
                                    self.settings, send=self.sent.append)

    def handle(self, **message):
        self.control.handle(message)

    def queued(self):
        out = []
        while True:
            try:
                out.append(self.queue.get_nowait())
            except queue.Empty:
                return out


@pytest.fixture
def rig():
    return Rig()


# ─── Chat ────────────────────────────────────────────────────────────────────

def test_chat_enqueues_exactly_a_chat_item(rig):
    rig.handle(type="chat", text="  open my notes  ")
    assert rig.queued() == [("chat", "open my notes")]


def test_the_chat_source_is_an_existing_local_source():
    from assistant import main as main_mod
    rig = Rig()
    rig.handle(type="chat", text="hi")
    (item,) = rig.queued()
    assert item[0] in main_mod._LOCAL_SOURCES
    assert main_mod._LOCAL_SOURCES == frozenset({"stt", "chat"}), (
        "the notch added a source")


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_empty_chat_enqueues_nothing(rig, text):
    rig.handle(type="chat", text=text)
    assert rig.queued() == []


@pytest.mark.parametrize("message", [
    {"type": "chat"},
    {"type": "chat", "text": 5},
    {"type": "chat", "text": ["a"]},
    {"type": "chat", "text": None},
    {"type": "chat", "text": "x" * (notch_control.MAX_CHAT_CHARS + 1)},
])
def test_malformed_chat_enqueues_nothing(rig, message):
    rig.control.handle(message)
    assert rig.queued() == []


@pytest.mark.parametrize("message", [
    {"type": "no_such_type"}, {}, {"type": None}, "not a dict", None, [],
])
def test_unknown_or_malformed_messages_are_ignored(rig, aborts, message):
    rig.control.handle(message)  # must not raise
    rig.loop.run()
    assert rig.queued() == [] and rig.sent == [] and rig.mics == []
    assert aborts.reasons == []


# ─── Confirm cards ───────────────────────────────────────────────────────────

def test_a_card_button_answers_only_the_open_card_with_its_own_answers(rig):
    ui_bus.confirm("pending:probe", "Delete it?", ["yes", "no"])

    rig.handle(type="chat", text="yes", card_id="pending:probe")
    assert rig.queued() == [("chat", "yes")]

    rig.handle(type="chat", text="yes", card_id="pending:stale")
    rig.handle(type="chat", text="delete everything", card_id="pending:probe")
    rig.handle(type="chat", text="yes", card_id=7)
    assert rig.queued() == [], "a card answer reached the queue it should not"


def test_a_closed_card_can_no_longer_be_answered(rig):
    ui_bus.confirm("pending:probe", "Delete it?", ["yes", "no"])
    ui_bus.close_card("pending:probe", "closed")
    rig.handle(type="chat", text="yes", card_id="pending:probe")
    assert rig.queued() == []


def test_a_card_that_is_not_a_confirmation_takes_no_answer(rig):
    ui_bus.ask_secret("secret:probe", "Recovery phrase")
    rig.handle(type="chat", text="yes", card_id="secret:probe")
    assert rig.queued() == []


def _spy():
    answered = []

    async def handler(text):
        answered.append(text)
        return "Deleted."
    return answered, handler


@pytest.fixture
def _offline_turn(turn, monkeypatch):
    """The 6a.5 harness, plus: a turn the pending chain skips ends at a stub
    rather than at a real classifier."""
    from assistant import main as main_mod
    from assistant.intent import IntentResult

    async def _detect(*a, **k):
        return IntentResult(intent="get_time", response="ok", params={})
    monkeypatch.setattr(main_mod, "detect_intent", _detect)

    async def _execute(*a, **k):
        return "It is noon."
    monkeypatch.setattr(main_mod, "execute_action", _execute)
    monkeypatch.setattr(main_mod.regex_router, "pre_route", lambda t: None)
    return turn


@pytest.fixture
def _armable():
    from assistant.pending import pending_registry
    state = pending_registry.get("destructive")
    state.clear()
    yield state
    state.clear()


async def _run_notch_text(main_mod, text):
    rig = Rig()
    rig.handle(type="chat", text=text)
    (item,) = rig.queued()

    class _Bridge:
        async def send_command(self, *a, **k):
            pass
    await asyncio.wait_for(main_mod._process_one_queued_item(item, _Bridge()), 10)


@pytest.mark.asyncio
async def test_a_voice_armed_confirmation_is_answered_by_notch_text(
        _offline_turn, _armable, monkeypatch):
    from assistant import main as main_mod
    from assistant.actions import LOCAL_PRINCIPAL
    from assistant.core.capabilities import Capability

    answered, spy = _spy()
    # As a voice turn arms it: the local principal.
    _armable.set({"op": "delete", "path": "downloads"}, principal=LOCAL_PRINCIPAL)
    monkeypatch.setattr(main_mod, "_PENDING_HANDLERS", [
        (spy, "DESTRUCTIVE", "file_task", False, Capability.FILES, _armable)])

    await _run_notch_text(main_mod, "yes")
    assert answered == ["yes"], "notch text could not answer a local question"


@pytest.mark.asyncio
async def test_notch_text_cannot_answer_a_device_armed_confirmation(
        _offline_turn, _armable, monkeypatch):
    from assistant import main as main_mod
    from assistant.core.capabilities import Capability

    answered, spy = _spy()
    _armable.set({"op": "delete", "path": "downloads"}, principal="device:phone")
    monkeypatch.setattr(main_mod, "_PENDING_HANDLERS", [
        (spy, "DESTRUCTIVE", "file_task", False, Capability.FILES, _armable)])

    await _run_notch_text(main_mod, "yes")
    assert answered == [], "notch text answered a device's confirmation"
    assert _armable.active


# ─── The acting lock ─────────────────────────────────────────────────────────

_LOCKED_OUT = [
    {"type": "chat", "text": "hello"},
    {"type": "set", "key": "notch_autohide", "value": True},
    {"type": "set_position", "value": "top_left"},
    {"type": "set_position", "value": {"x": 10, "y": 20}},
]


@pytest.mark.parametrize("message", _LOCKED_OUT)
def test_while_acting_everything_but_stop_is_dropped(rig, aborts, message):
    with ui_bus.acting():
        rig.control.handle(message)
    # Run what was handed to the loop after the lock is off, so this tests
    # the gate in `handle` and not the second one on the loop.
    rig.loop.run()
    assert rig.queued() == []
    assert rig.mics == []
    assert rig.settings.saved == []
    assert [e for e in rig.sent if e["type"] == "save_result"] == []
    assert aborts.reasons == []


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_mic_is_dropped_while_acting(on):
    loop = asyncio.get_running_loop()
    pressed = []

    async def on_mic(value):
        pressed.append(value)

    control = NotchControl(queue.Queue(), loop, on_mic, FakeSettings(),
                           send=lambda e: None)
    with ui_bus.acting():
        control.handle({"type": "mic", "on": on})
    # The lock is off before the loop runs anything: only `handle`'s gate
    # can have stopped it.
    await asyncio.sleep(0.05)
    assert pressed == []


def test_a_card_answer_is_dropped_while_acting(rig):
    ui_bus.confirm("pending:probe", "Delete it?", ["yes", "no"])
    with ui_bus.acting():
        rig.handle(type="chat", text="yes", card_id="pending:probe")
    assert rig.queued() == []


def test_stop_asks_for_an_abort_as_the_notch(rig, aborts):
    rig.handle(type="stop")
    assert aborts.reasons == ["notch"]
    with ui_bus.acting():
        rig.handle(type="stop")
    assert aborts.reasons == ["notch", "notch"], "stop was dropped while acting"


def test_a_set_is_rechecked_against_the_lock_on_the_loop(rig):
    rig.handle(type="set", key="notch_autohide", value=True)
    with ui_bus.acting():
        rig.loop.run()     # the lock came on between handle and the loop
    assert rig.settings.saved == []


@pytest.mark.asyncio
async def test_a_mic_press_is_rechecked_against_the_lock_on_the_loop():
    loop = asyncio.get_running_loop()
    pressed = []

    async def on_mic(on):
        pressed.append(on)

    control = NotchControl(queue.Queue(), loop, on_mic, FakeSettings(),
                           send=lambda e: None)
    with ui_bus.acting():
        # Accepted on the reader thread before the lock... (simulated by
        # calling the inner step directly), run on the loop under it.
        control._mic(True)
        await asyncio.sleep(0.05)
    assert pressed == []


def test_ready_is_answered_even_while_acting(rig):
    with ui_bus.acting():
        rig.handle(type="ready")
        rig.loop.run()
    kinds = [e["type"] for e in rig.sent]
    assert kinds == ["settings", "prefs"]


# ─── Mic ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_mic_runs_on_the_loop_from_the_reader_thread():
    loop = asyncio.get_running_loop()
    pressed = []
    done = asyncio.Event()

    async def on_mic(on):
        assert threading.current_thread() is threading.main_thread()
        pressed.append(on)
        if len(pressed) == 2:
            done.set()

    control = NotchControl(queue.Queue(), loop, on_mic, FakeSettings(),
                           send=lambda e: None)
    reader = threading.Thread(target=lambda: (
        control.handle({"type": "mic", "on": True}),
        control.handle({"type": "mic", "on": False})))
    reader.start()
    reader.join(5)
    await asyncio.wait_for(done.wait(), 5)
    assert pressed == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [1, "true", None])
async def test_a_malformed_mic_is_dropped(on):
    pressed = []

    async def on_mic(value):
        pressed.append(value)

    control = NotchControl(queue.Queue(), asyncio.get_running_loop(), on_mic,
                           FakeSettings(), send=lambda e: None)
    control.handle({"type": "mic", "on": on})
    await asyncio.sleep(0.05)
    assert pressed == []


@pytest.mark.asyncio
async def test_mic_drives_the_unity_start_and_stop_of_recording(monkeypatch):
    from assistant import main as main_mod

    class FakeRecorder:
        is_recording = False
        starts = 0

        def start(self):
            self.starts += 1
            self.is_recording = True

    recorder = FakeRecorder()
    pipelines = []

    async def run_pipeline(bridge):
        pipelines.append(bridge)
        recorder.is_recording = False

    class Bridge:
        async def send_command(self, *a, **k):
            pass

    bridge = Bridge()
    monkeypatch.setattr(main_mod, "recorder", recorder)
    monkeypatch.setattr(main_mod, "run_pipeline", run_pipeline)
    monkeypatch.setattr(main_mod, "_notch_bridge", bridge)
    monkeypatch.setattr(main_mod, "_is_processing", False)

    seen = []
    real = main_mod.on_unity_event

    async def spy(event, b):
        seen.append(event.get("event"))
        await real(event, b)
    monkeypatch.setattr(main_mod, "on_unity_event", spy)

    loop = asyncio.get_running_loop()
    control = NotchControl(queue.Queue(), loop, main_mod._notch_mic,
                           FakeSettings(), send=lambda e: None)

    control.handle({"type": "mic", "on": True})
    for _ in range(50):
        if recorder.starts:
            break
        await asyncio.sleep(0.01)
    assert recorder.starts == 1 and recorder.is_recording

    control.handle({"type": "mic", "on": False})
    for _ in range(50):
        if pipelines:
            break
        await asyncio.sleep(0.01)
    assert pipelines == [bridge]
    assert seen == ["start_listening", "stop_listening"]


@pytest.mark.asyncio
async def test_mic_before_the_bridge_exists_does_nothing(monkeypatch):
    from assistant import main as main_mod
    called = []

    async def spy(*a, **k):
        called.append(a)
    monkeypatch.setattr(main_mod, "on_unity_event", spy)
    monkeypatch.setattr(main_mod, "_notch_bridge", None)
    await main_mod._notch_mic(True)
    assert called == []


# ─── Settings ────────────────────────────────────────────────────────────────

def test_a_set_is_saved_on_the_loop_then_reported(rig):
    rig.handle(type="set", key="notch_autohide", value=True)
    assert rig.settings.saved == [], "saved on the reader thread"
    rig.loop.run()
    assert rig.settings.saved == [("notch_autohide", True)]
    assert [e["type"] for e in rig.sent] == ["save_result", "settings", "prefs"]
    assert rig.sent[0] == {"type": "save_result", "key": "notch_autohide",
                           "saved": True, "reason": "", "needs_restart": False}
    assert rig.sent[1]["rows"] == [{"key": "made_up", "value": 1}]


def test_a_refused_save_is_reported_and_the_rows_resent():
    rig = Rig(FakeSettings({"saved": False, "reason": "not one of the choices",
                            "needs_restart": False}))
    rig.handle(type="set", key="notch_position", value="middle")
    rig.loop.run()
    assert rig.sent[0]["saved"] is False
    assert [e["type"] for e in rig.sent] == ["save_result", "settings", "prefs"]


@pytest.mark.parametrize("message", [
    {"type": "set", "key": 5, "value": True},
    {"type": "set", "key": "", "value": True},
    {"type": "set", "key": "k" * 65, "value": True},
    {"type": "set", "key": "notch_autohide", "value": None},
    {"type": "set", "key": "notch_autohide", "value": [1]},
    {"type": "set", "key": "notch_autohide", "value": {"a": 1}},
    {"type": "set", "key": "tts_speed", "value": float("nan")},
    {"type": "set", "key": "tts_speed", "value": float("inf")},
    {"type": "set", "key": "tts_speed", "value": 10 ** 400},
    {"type": "set", "key": "personality", "value": "x" * 257},
])
def test_a_malformed_set_never_reaches_save(rig, message):
    rig.control.handle(message)
    rig.loop.run()
    assert rig.settings.saved == [] and rig.sent == []


def test_ready_pushes_the_rows_and_prefs(rig, monkeypatch):
    monkeypatch.setattr(notch_control.config, "NOTCH_POSITION", "-1200,40")
    monkeypatch.setattr(notch_control.config, "NOTCH_AUTOHIDE", True)
    rig.handle(type="ready")
    rig.loop.run()
    assert rig.sent == [
        {"type": "settings", "rows": [{"key": "made_up", "value": 1}]},
        {"type": "prefs", "position": {"x": -1200, "y": 40}, "autohide": True},
    ]


def test_a_save_that_raises_breaks_nothing():
    rig = Rig(FakeSettings(raises=RuntimeError(SECRET)))
    rig.handle(type="set", key="notch_autohide", value=True)
    rig.loop.run()   # must not raise
    assert rig.sent == []


# ─── Position ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, stored", [
    ("top_left", "top_left"),
    ("top_right", "top_right"),
    ({"x": 100, "y": 0}, "100,0"),
    ({"x": -1920, "y": -40}, "-1920,-40"),
    ({"x": 32767, "y": -32767}, "32767,-32767"),
])
def test_set_position_saves_what_the_notch_sent(rig, value, stored):
    rig.handle(type="set_position", value=value)
    rig.loop.run()
    assert rig.settings.saved == [("notch_position", stored)]


@pytest.mark.parametrize("value", [
    "middle", "", "100,0", {"x": 1.5, "y": 0}, {"x": True, "y": 0},
    {"x": 40000, "y": 0}, {"x": 0}, {"x": 0, "y": 0, "z": 0}, [1, 2], None,
    {"x": "1", "y": "2"},
])
def test_a_malformed_position_is_dropped(rig, value):
    rig.handle(type="set_position", value=value)
    rig.loop.run()
    assert rig.settings.saved == [] and rig.sent == []


@pytest.mark.parametrize("stored, pref", [
    ("top_center", "top_center"), ("12,-3", {"x": 12, "y": -3}),
    ("garbage", "top_center"), ("99999,0", "top_center"), (None, "top_center"),
])
def test_the_stored_position_as_the_notch_is_told_it(stored, pref):
    assert notch_control.position_pref(stored) == pref


@pytest.fixture
def db(tmp_path):
    from assistant import config, personality, settings
    from assistant.personalities import get_active_personality_id, set_active_personality
    from assistant.storage.db import _reset_for_testing, init_db
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    active = get_active_personality_id()
    init_db(tmp_path / "t.db")
    settings.init_settings_db()
    config.reload_runtime_settings()
    yield
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    set_active_personality(active)
    config.reload_runtime_settings()


def test_a_dragged_position_is_saved_by_the_real_quick_settings(db):
    from assistant.quick_settings import default_quick_settings
    rig = Rig(default_quick_settings())
    rig.handle(type="set_position", value={"x": -1200, "y": 40})
    rig.loop.run()
    assert rig.sent[0]["saved"] is True, rig.sent[0]
    assert rig.sent[-1] == {"type": "prefs", "position": {"x": -1200, "y": 40},
                            "autohide": False}

    # Through the generic `set`, an unreadable position is still refused.
    rig.sent.clear()
    rig.handle(type="set", key="notch_position", value="12;40")
    rig.loop.run()
    assert rig.sent[0]["saved"] is False
    assert rig.sent[-1]["position"] == {"x": -1200, "y": 40}


# ─── Logging ─────────────────────────────────────────────────────────────────

def test_no_message_body_is_logged(rig, aborts, caplog):
    caplog.set_level(logging.DEBUG)
    ui_bus.confirm("pending:probe", "Delete it?", ["yes", "no"])
    messages = [
        {"type": "chat", "text": SECRET},
        {"type": "chat", "text": SECRET * 1000},
        {"type": "chat", "text": SECRET, "card_id": "pending:probe"},
        {"type": "chat", "text": "yes", "card_id": SECRET},
        {"type": "set", "key": SECRET, "value": [SECRET]},
        {"type": "set_position", "value": SECRET},
        {"type": "secret_input", "card_id": "x", "text": SECRET},
        {"type": SECRET},
    ]
    for m in messages:
        rig.control.handle(m)
    with ui_bus.acting():
        rig.control.handle({"type": "chat", "text": SECRET})
    rig.loop.run()
    bad = Rig(FakeSettings(raises=RuntimeError(SECRET)))
    bad.handle(type="set", key="notch_autohide", value=SECRET)
    bad.loop.run()

    assert caplog.records, "nothing was logged, so nothing was checked"
    for record in caplog.records:
        assert SECRET not in record.getMessage(), record.getMessage()


# ─── Wiring ──────────────────────────────────────────────────────────────────

def test_main_sets_the_handler_before_starting_the_overlay():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    body = src[src.index("async def async_main"):]
    handler = body.index("overlay_manager.set_handler(NotchControl(")
    start = body.index("overlay_manager.start()")
    assert handler < start, "a first `ready` would find no handler"
    assert "_notch_bridge = bridge" in body
