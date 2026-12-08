"""Delivering a proactive offer: only at a quiet moment, never re-queued.

Everything here is a fake: no speech, no notch child, no keyboard listener.
`main` is imported for `deliver_offer` and the proactive drain; nothing in it
starts.
"""
import os
import sys
import pathlib
import time

import pytest

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant import actions, config, main, proactive  # noqa: E402
from assistant.automation import activity_watcher as aw  # noqa: E402
from assistant.brain import world  # noqa: E402
from assistant.core.activity import WorldState  # noqa: E402
from assistant.core.offer import Offer, OfferLedger  # noqa: E402
from assistant.core.quiet_gate import QuietSignals, may_interrupt  # noqa: E402
from assistant.core.principal import LOCAL_PRINCIPAL  # noqa: E402
from assistant.io.ui_bus import ui_bus  # noqa: E402

APP = "someapp"
NOW = 1_000_000.0

OPEN = QuietSignals(processing=False, speaking=False, recording=False,
                    pending_active=False, secs_since_key=60.0, fullscreen=False)
# Closed because nothing is watching the keyboard -- today's production default.
CLOSED = QuietSignals(processing=False, speaking=False, recording=False,
                      pending_active=False, secs_since_key=None, fullscreen=False)


def offer(text="Want me to remind you about the report at 5?", *,
          app=APP, composed_at=NOW - 10, ttl=900.0, action="remind me about the report at 5"):
    return Offer("deadline", text, action, app, composed_at, ttl)


def shown(o):
    """The one line a person sees or hears for an offer: what she says AND
    exactly what "yes" will run. Spelled out here, not imported, so a change
    to the template is a change to this test."""
    return f"Say yes and I'll: {o.action_text} ({o.text})"


def snap(app=APP):
    return WorldState(app=app, activity="writing", topic=None, guess=None,
                      since=0.0, observed_at=0.0)


def _drain_queue():
    q = proactive.get_queue()
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


class Calls:
    """show/speak fakes recording what happened, and whether the state was
    armed at the moment each was called."""

    def __init__(self, *, show_raises=None, speak_raises=None):
        self.log: list[tuple[str, str, bool]] = []
        self.show_raises, self.speak_raises = show_raises, speak_raises

    def show(self, text):
        self.log.append(("show", text, actions.pending_offer.active))
        if self.show_raises:
            raise self.show_raises

    async def speak(self, text):
        self.log.append(("speak", text, actions.pending_offer.active))
        if self.speak_raises:
            raise self.speak_raises

    def kinds(self):
        return [k for k, _, _ in self.log]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    actions.pending_offer.clear()
    _drain_queue()
    ui_bus._open.clear()
    ui_bus._awaiting.clear()
    monkeypatch.setattr(proactive, "ledger", OfferLedger(clock=lambda: NOW))
    monkeypatch.setattr(main, "_last_voice_turn_ts", None)
    monkeypatch.setattr(config, "PROACTIVE_VOICE_WINDOW_SECS", 120.0)
    yield
    actions.pending_offer.clear()
    _drain_queue()
    ui_bus._open.clear()
    ui_bus._awaiting.clear()


@pytest.fixture
def events():
    got: list[dict] = []
    ui_bus.subscribe(got.append)
    yield got
    ui_bus.unsubscribe(got.append)


async def deliver(o, calls, *, signals=OPEN, snapshot="default", now=NOW):
    return await main.deliver_offer(
        o, now=now, signals=signals,
        snapshot=snap() if snapshot == "default" else snapshot,
        speak=calls.speak, show=calls.show)


def test_the_fixtures_gate_states_are_what_they_claim():
    assert may_interrupt(OPEN) and not may_interrupt(CLOSED)


# ─── The drain: requested strings untouched, offers never re-queued ─────────

class _FakeTts:
    def __init__(self):
        self.spoken = []

    def is_speaking(self):
        return False

    async def speak(self, text, bridge=None, emotion="neutral"):
        self.spoken.append((text, emotion))
        return True


@pytest.fixture
def drain_fakes(monkeypatch):
    from assistant.io.audio import streaming
    fake_tts = _FakeTts()
    saved = []
    monkeypatch.setattr(main, "tts", fake_tts)
    monkeypatch.setattr(streaming, "is_speaking", lambda: False)
    monkeypatch.setattr(main.memory, "save_turn",
                        lambda *a, **k: saved.append(a))
    monkeypatch.setattr(main, "_is_processing", False)
    # The quiet gate reads closed throughout: a requested string ignores it.
    monkeypatch.setattr(proactive, "gather_signals", lambda: CLOSED)
    monkeypatch.setattr(world, "snapshot", lambda: snap())
    return fake_tts, saved


@pytest.mark.asyncio
async def test_requested_str_delivered_with_gate_closed_exactly_as_before(
        drain_fakes, monkeypatch):
    fake_tts, saved = drain_fakes
    monkeypatch.setattr(config, "PROACTIVE_MODE", "always")
    proactive.get_queue().put(("Your timer is done.", "happy"))
    await main._drain_proactive_queue(bridge=None)
    assert fake_tts.spoken == [("Your timer is done.", "happy")]
    assert saved and saved[0][:3] == ("[proactive]", "proactive", "Your timer is done.")
    assert not actions.pending_offer.active
    assert _drain_queue() == []


@pytest.mark.asyncio
async def test_requested_str_still_deferred_while_busy(drain_fakes, monkeypatch):
    """The existing deferral is kept: a string that cannot be spoken now goes
    back on the queue, exactly as before."""
    fake_tts, _ = drain_fakes
    monkeypatch.setattr(config, "PROACTIVE_MODE", "smart")
    monkeypatch.setattr(main, "_is_processing", True)
    proactive.get_queue().put(("Reminder.", "neutral"))
    await main._drain_proactive_queue(bridge=None)
    assert fake_tts.spoken == []
    assert _drain_queue() == [("Reminder.", "neutral")]


@pytest.mark.asyncio
async def test_closed_gate_drops_offer_and_does_not_arm(drain_fakes, events):
    fake_tts, saved = drain_fakes
    proactive.get_queue().put(offer())
    await main._drain_proactive_queue(bridge=None)
    assert _drain_queue() == [], "an offer is never re-queued"
    assert not actions.pending_offer.active
    assert fake_tts.spoken == [] and saved == []
    assert [e for e in events if e["type"] in ("reply", "confirm")] == []


@pytest.mark.asyncio
async def test_open_gate_offer_through_the_drain_is_shown_and_armed(
        drain_fakes, monkeypatch, events):
    """The permitted path, end to end through the drain."""
    monkeypatch.setattr(proactive, "gather_signals", lambda: OPEN)
    o = offer(composed_at=time.time() - 10)
    proactive.get_queue().put(o)
    await main._drain_proactive_queue(bridge=None)
    assert actions.pending_offer.payload is o
    assert actions.pending_offer.owned_by(LOCAL_PRINCIPAL)
    assert [e["text"] for e in events if e["type"] == "reply"] == [shown(o)]
    confirms = [e for e in events if e["type"] == "confirm"]
    assert len(confirms) == 1 and confirms[0]["answers"] == ["yes", "no"]
    assert _drain_queue() == []
    assert proactive.ledger.seen(o)


# ─── deliver_offer: each refusal ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_closed_gate_refuses_at_deliver_offer_too():
    calls = Calls()
    assert await deliver(offer(), calls, signals=CLOSED) is False
    assert calls.log == [] and not actions.pending_offer.active
    assert not proactive.ledger.seen(offer())


@pytest.mark.asyncio
async def test_stale_offer_dropped():
    calls = Calls()
    stale = offer(composed_at=NOW - 901, ttl=900.0)
    assert await deliver(stale, calls) is False
    assert calls.log == [] and not actions.pending_offer.active
    # Control: the same offer just inside its TTL is delivered.
    fresh = offer(composed_at=NOW - 899, ttl=900.0)
    assert await deliver(fresh, calls) is True


@pytest.mark.asyncio
async def test_changed_app_dropped():
    calls = Calls()
    assert await deliver(offer(), calls, snapshot=snap("otherapp")) is False
    assert await deliver(offer(), calls, snapshot=None) is False
    assert calls.log == [] and not actions.pending_offer.active
    assert await deliver(offer(), calls, snapshot=snap(APP)) is True


@pytest.mark.asyncio
async def test_second_offer_while_one_armed_is_dropped_and_first_survives():
    calls = Calls()
    first, second = offer("First?"), offer("Second?", action="do the second thing")
    assert await deliver(first, calls) is True
    assert await deliver(second, calls) is False
    assert actions.pending_offer.payload is first
    assert calls.kinds() == ["show"]
    assert not proactive.ledger.seen(second)


# ─── deliver_offer: the delivery itself ─────────────────────────────────────

@pytest.mark.asyncio
async def test_delivery_arms_before_show(events):
    calls = Calls()
    o = offer()
    assert await deliver(o, calls) is True
    assert calls.log == [("show", shown(o), True)], "armed before it was shown"
    assert actions.pending_offer.payload is o
    assert actions.pending_offer.principal == LOCAL_PRINCIPAL
    assert proactive.ledger.seen(o)


@pytest.mark.asyncio
async def test_the_card_is_published_with_the_shown_reply(events):
    """Arming first is what lets the reply carry the yes/no card."""
    o = offer()

    def show(text):
        ui_bus.reply(text, "offer-test")

    async def speak(text):
        raise AssertionError("no voice turn happened")

    assert await main.deliver_offer(o, now=NOW, signals=OPEN, snapshot=snap(),
                                    speak=speak, show=show) is True
    kinds = [e["type"] for e in events]
    assert kinds.index("reply") < kinds.index("confirm")
    confirm = next(e for e in events if e["type"] == "confirm")
    assert confirm["prompt"] == shown(o) and confirm["answers"] == ["yes", "no"]


@pytest.mark.asyncio
async def test_text_only_unless_recent_voice(monkeypatch):
    calls = Calls()
    assert await deliver(offer(), calls) is True
    assert calls.kinds() == ["show"]

    # A voice turn long ago: still text only.
    actions.pending_offer.clear()
    monkeypatch.setattr(main, "_last_voice_turn_ts", NOW - 121)
    calls = Calls()
    assert await deliver(offer(), calls) is True
    assert calls.kinds() == ["show"]

    # A recent voice turn: spoken. Speech publishes what it speaks to the
    # notch itself, so it is not shown a second time.
    actions.pending_offer.clear()
    monkeypatch.setattr(main, "_last_voice_turn_ts", NOW - 30)
    calls = Calls()
    assert await deliver(offer(), calls) is True
    assert calls.kinds() == ["speak"]
    assert calls.log[0][2] is True, "armed before it was spoken"


@pytest.mark.asyncio
async def test_missing_notch_does_not_raise_and_still_arms_or_disarms_consistently(
        monkeypatch):
    o = offer()
    calls = Calls(show_raises=RuntimeError("no notch"))
    assert await deliver(o, calls) is False
    assert calls.log == [("show", shown(o), True)]
    assert not actions.pending_offer.active, "a failure after arming disarms"
    assert not proactive.ledger.seen(o), "an undelivered offer is not counted"

    monkeypatch.setattr(main, "_last_voice_turn_ts", NOW - 5)
    calls = Calls(speak_raises=OSError("no audio device"))
    assert await deliver(o, calls) is False
    assert not actions.pending_offer.active

    # And a later offer can still be delivered.
    monkeypatch.setattr(main, "_last_voice_turn_ts", None)
    assert await deliver(o, Calls()) is True


def test_the_offer_state_is_a_yes_no_question():
    st = actions.pending_offer
    assert st.name == "proactive_offer" and st.answers == ("yes", "no")
    assert st.timeout == 120.0


# ─── The voice-turn stamp and the signal source ─────────────────────────────

@pytest.mark.asyncio
async def test_a_voice_turn_is_stamped_and_a_typed_one_is_not(monkeypatch):
    async def fake_run_turn(**kw):
        return None
    import assistant.brain.turn as bt
    monkeypatch.setattr(bt, "run_turn", fake_run_turn)
    await main.process_text_from_queue("chat", "hi", None)
    assert main._last_voice_turn_ts is None
    before = time.time()
    await main.process_text_from_queue("stt", "hi", None)
    assert main._last_voice_turn_ts is not None
    assert before <= main._last_voice_turn_ts <= time.time()


def test_main_registers_the_quiet_signal_source():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert "proactive.register_signal_source(_quiet_signals)" in src


def test_the_signal_source_reads_the_live_flags(monkeypatch):
    from assistant.io.audio import streaming
    from assistant.pending import pending_registry

    class _Tts:
        def is_speaking(self):
            return False

    monkeypatch.setattr(main, "tts", _Tts())
    monkeypatch.setattr(streaming, "is_speaking", lambda: False)
    monkeypatch.setattr(main, "_is_processing", False)
    monkeypatch.setattr(main.recorder, "is_recording", False, raising=False)
    monkeypatch.setattr(main.recording, "is_active", lambda: False)
    assert main._quiet_signals() == (False, False, False, False)
    # A long-form recording session never sets `recorder.is_recording`.
    monkeypatch.setattr(main.recording, "is_active", lambda: True)
    assert main._quiet_signals()[2] is True, "a recording session reads as quiet"
    monkeypatch.setattr(main.recording, "is_active", lambda: False)
    monkeypatch.setattr(main, "_is_processing", True)
    assert main._quiet_signals()[0] is True
    monkeypatch.setattr(main, "_is_processing", False)
    monkeypatch.setattr(streaming, "is_speaking", lambda: True)
    assert main._quiet_signals()[1] is True
    monkeypatch.setattr(streaming, "is_speaking", lambda: False)
    monkeypatch.setattr(main.recorder, "is_recording", True, raising=False)
    assert main._quiet_signals()[2] is True
    monkeypatch.setattr(main.recorder, "is_recording", False, raising=False)
    monkeypatch.setattr(pending_registry, "any_active", lambda exclude=None: True)
    assert main._quiet_signals()[3] is True


# ─── The keyboard clock reaches the gate in production ──────────────────────

class _FakeListener:
    """Stands in for pynput's listener: never hooks a real keyboard."""

    def __init__(self, on_press):
        self.on_press = on_press
        self.daemon = False

    def start(self):
        pass

    def stop(self):
        pass


class _FakeBus:
    def add_event_listener(self, fn):
        pass

    def remove_event_listener(self, fn):
        pass


def test_the_gate_can_open_end_to_end_with_a_running_watcher(monkeypatch):
    """`ActivityProvider` -- the object main registers, unchanged -- exposes
    the running watcher's keyboard clock, so the gate is not closed forever."""
    clock = {"t": 100.0}
    monkeypatch.setattr(config, "ACTIVITY_ENABLED", True)

    def factory(store):
        def no_read(**_):
            raise AssertionError("the screen is never read here")
        return aw.ActivityWatcher(store, clock=lambda: clock["t"],
                                  synthetic=lambda: False, reader=no_read,
                                  ask=no_read)

    real_start = aw.ActivityWatcher.start

    def start(self, *, bus):
        real_start(self, bus=bus, listener_factory=_FakeListener)

    monkeypatch.setattr(aw.ActivityWatcher, "start", start)
    monkeypatch.setattr(proactive, "_signal_source", lambda: (False, False, False, False))
    monkeypatch.setattr("assistant.io.foreground.foreground_covers_monitor",
                        lambda: False)
    world.register(aw.ActivityProvider())
    watcher = None
    try:
        assert world.seconds_since_input() is None, "no watcher yet"
        watcher = aw.start_if_enabled(_FakeBus(), factory=factory)
        assert watcher is not None
        assert not may_interrupt(proactive.gather_signals()), "no key seen yet"
        watcher.note_key()
        clock["t"] += 30.0
        assert world.seconds_since_input() == 30.0
        assert may_interrupt(proactive.gather_signals())
        watcher.stop()
        watcher = None
        assert world.seconds_since_input() is None, "a stopped watcher is not read"
    finally:
        if watcher is not None:
            watcher.stop()
        world.register(None)


# ─── Fix round 2: consent shows what runs ───────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("voice", [False, True])
async def test_every_delivery_path_names_the_action_verbatim(monkeypatch, voice):
    """"Yes" replays `action_text`, so the person must have been shown or told
    exactly that text -- on the notch-only path and the spoken one alike."""
    o = offer("Want a hand with the report?",
              action="delete the report draft and email Sam")
    if voice:
        monkeypatch.setattr(main, "_last_voice_turn_ts", NOW - 5)
    calls = Calls()
    assert await deliver(o, calls) is True
    assert len(calls.log) == 1 and calls.log[0][0] == ("speak" if voice else "show")
    said = calls.log[0][1]
    assert said == shown(o)
    assert o.action_text in said and o.text in said


# ─── Final review: the ledger at delivery, and the message flusher ──────────

@pytest.mark.asyncio
async def test_a_silenced_kind_is_dropped_at_delivery(monkeypatch):
    monkeypatch.setattr(config, "PROACTIVE_DAILY_OFFERS", 3)
    proactive.ledger.record_outcome("deadline", False)
    calls = Calls()
    assert await deliver(offer(), calls) is False
    assert calls.log == [] and not actions.pending_offer.active
    assert not proactive.ledger.seen(offer())
    # Control: another kind on the same ledger is delivered.
    other = Offer("pattern", "Again?", "open my notes", APP, NOW - 10, 900.0)
    assert await deliver(other, calls) is True


@pytest.mark.asyncio
async def test_the_daily_budget_is_rechecked_at_delivery(monkeypatch):
    monkeypatch.setattr(config, "PROACTIVE_DAILY_OFFERS", 2)
    calls = Calls()
    for i in range(2):
        assert await deliver(offer(f"Offer {i}?", action=f"do thing {i}"), calls)
        actions.pending_offer.clear()
    over = offer("One more?", action="do thing 3")
    assert await deliver(over, calls) is False, "delivered past the daily budget"
    assert len(calls.log) == 2 and not actions.pending_offer.active
    assert not proactive.ledger.seen(over)


def _ready_batch(monkeypatch):
    monkeypatch.setattr(config, "MESSAGING_NOTIFY_DEBOUNCE", 1.0, raising=False)
    monkeypatch.setattr(main.recording, "is_active", lambda: False)
    monkeypatch.setattr(main.messaging_bridge, "drain_notifications", lambda: [])
    monkeypatch.setattr(main, "_notification_debounce_buffer", {
        ("chatapp", "s1"): {"sender_name": "Sam", "messages": [{"text": "hi"}],
                            "first_seen": time.time() - 5, "chat_type": "private",
                            "service": "chatapp"}})
    actions.pending_incoming_messages.clear()


class _LedgerClock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


@pytest.mark.asyncio
async def test_a_ready_message_batch_is_announced_while_an_offer_is_open(
        drain_fakes, monkeypatch):
    """An open offer must not hold a requested announcement back: deferred,
    the batch is evicted before the offer's question closes, and lost. The
    newest question wins: the offer is closed before the announcement is
    spoken, and counted as ignored exactly once."""
    fake_tts, _ = drain_fakes
    clock = _LedgerClock()
    ledger = OfferLedger(clock=clock)
    monkeypatch.setattr(proactive, "ledger", ledger)
    offer_open_when_spoken = []
    real_speak = fake_tts.speak

    async def _speak(text, bridge=None, emotion="neutral"):
        offer_open_when_spoken.append(actions.pending_offer.active)
        return await real_speak(text, bridge, emotion)
    monkeypatch.setattr(fake_tts, "speak", _speak)
    _ready_batch(monkeypatch)
    o = offer(composed_at=time.time(), ttl=120.0)
    actions.pending_offer.set(o, principal=LOCAL_PRINCIPAL)
    ledger.record_delivered(o)
    try:
        await main._drain_and_announce_notifications(None)
        assert [t for t, _ in fake_tts.spoken] == [
            "You got a Chatapp message from Sam. Should I read it?"], "the batch was held back"
        assert main._notification_debounce_buffer == {}
        assert offer_open_when_spoken == [False], (
            "the offer was still armed when the announcement was spoken")
        assert not actions.pending_offer.active, "the offer outlived the announcement"
        assert actions.pending_incoming_messages.active, "the message question is not armed"
        assert ledger._streak.get(o.kind) == 1, "the closed offer was not counted as ignored"
        # The open-delivery sweep must not count it a second time.
        clock.t += o.ttl_secs + 1
        ledger.allowed_any(3)
        assert ledger._streak.get(o.kind) == 1, "the closed offer was counted twice"
    finally:
        actions.pending_incoming_messages.clear()


@pytest.mark.asyncio
async def test_a_yes_after_the_message_question_expires_replays_nothing(
        drain_fakes, monkeypatch):
    """Offer shown, then a message announced; "yes" arrives after the 30 s
    message question expired. It answered the message, never the offer, so no
    row of the pending table may take it and nothing is replayed."""
    from assistant.actions.pending_handlers import handle_pending_offer
    from assistant.core.offer import Replay
    _ready_batch(monkeypatch)
    o = offer(composed_at=time.time(), ttl=120.0)
    actions.pending_offer.set(o, principal=LOCAL_PRINCIPAL)
    proactive.ledger.record_delivered(o)
    try:
        await main._drain_and_announce_notifications(None)
        incoming = actions.pending_incoming_messages
        assert incoming.active, "control: the message question was armed"
        incoming._ts -= incoming.timeout + 1  # 31+ s later
        assert time.time() - o.composed_at < o.ttl_secs, (
            "control: the offer itself would still be inside its TTL")

        rows = main._PENDING_HANDLERS
        assert rows, "walked nothing"
        answers = []
        for handler, label, *_rest, state in rows:
            if state.active:
                answers.append((label, await handler("yes")))
        assert answers == [], f"a row took the yes: {answers}"
        resp = await handle_pending_offer("yes")
        assert not isinstance(resp, Replay) and resp is None, resp
    finally:
        actions.pending_incoming_messages.clear()


@pytest.mark.asyncio
async def test_with_no_offer_open_the_flusher_is_unchanged(drain_fakes, monkeypatch):
    fake_tts, _ = drain_fakes
    outcomes = []
    monkeypatch.setattr(proactive.ledger, "record_outcome",
                        lambda kind, accepted: outcomes.append((kind, accepted)))
    _ready_batch(monkeypatch)
    try:
        await main._drain_and_announce_notifications(None)
        assert [t for t, _ in fake_tts.spoken] == [
            "You got a Chatapp message from Sam. Should I read it?"]
        assert main._notification_debounce_buffer == {}
        assert actions.pending_incoming_messages.active
        assert not actions.pending_offer.active
        assert outcomes == [], "an outcome was recorded with no offer open"
    finally:
        actions.pending_incoming_messages.clear()


# ─── Fix round 3: a line the notch would alter is never offered ─────────────

SECRETISH = "save api_key=sk_" "live_9fK2mQ7xL0pR4tV8wZ3bN6cJ1hD5 to my notes"


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", [False, True])
async def test_a_secret_shaped_action_is_dropped_not_masked(monkeypatch, voice):
    """The notch would mask it, so the person would consent to a blur while
    'yes' replays the raw text. Dropped before anything is armed or shown."""
    from assistant.io.ui_bus import _scrub
    o = offer("Want me to keep that?", action=SECRETISH)
    assert _scrub(shown(o), answer=False) != shown(o), (
        "control: the notch really would alter this line")
    if voice:
        monkeypatch.setattr(main, "_last_voice_turn_ts", NOW - 5)
    calls = Calls()
    assert await deliver(o, calls) is False
    assert calls.log == [], "a line the notch would alter was shown or spoken"
    assert not actions.pending_offer.active
    assert not proactive.ledger.seen(o), "an undelivered offer was counted"
    # Control: an ordinary action on the same path is delivered.
    assert await deliver(offer(), calls) is True
