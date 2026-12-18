"""The UI bus: what TENKA says, what she was told, and when she is acting.

The notch (later tasks) draws only what reaches this bus, so each property is
pinned at the producer, through the real producer code:

- speech publishes what it says -- `speak` as one final reply, `speak_streaming`
  as deltas then one final -- whether or not the speaker can play it;
- the person at this machine is the only one whose words are shown, and a
  Studio turn's text never appears as though typed here;
- nothing secret is published except through `secret()`;
- a subscriber that raises breaks nothing and leaks no body into the log;
- `acting()` nests, unlocks after an exception, and is held around every path
  that can drive the desktop: `execute()` dispatch, every queued turn, and
  procedure replay -- so scheduler, event-bus and procedure turns are covered;
- a confirmation card is raised only for a question the local principal armed,
  closes when the question ends, and carries the sentence that asked it;
- notices come only from their real sources.

Nothing here plays audio, opens a browser, or touches the desktop: TTS is
made unavailable, handlers are stubs, and `webbrowser.open` is replaced.

Run with:  py -3.11 -m pytest tests/test_ui_bus.py -v
"""
import ast
import asyncio
import concurrent.futures
import logging
import os
import pathlib
import sys
import time
import types

import pytest

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(_ROOT / "tests"))

from assistant.core import sensitive_input  # noqa: E402
from assistant.core.principal import LOCAL_PRINCIPAL, current_principal  # noqa: E402
from assistant.io.ui_bus import ui_bus  # noqa: E402
from assistant.pending import PendingState  # noqa: E402

# The 6a.5 harness: one real turn through main.py with only the edges stubbed.
from test_6a5_predispatch_gate import turn, _local_grants, _remote_grants  # noqa: E402,F401


# ─── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def events():
    """Every event published during the test, in order. Bus state reset."""
    got: list[dict] = []
    ui_bus._open.clear()
    ui_bus._awaiting.clear()
    assert ui_bus._acting == 0, "a previous test leaked the acting lock"
    ui_bus.subscribe(got.append)
    yield got
    ui_bus.unsubscribe(got.append)
    ui_bus._open.clear()
    ui_bus._awaiting.clear()


@pytest.fixture
def principal():
    """Set the turn's principal for the duration of a block."""
    tokens = []

    def _set(value):
        tokens.append(current_principal.set(value))
    yield _set
    for t in reversed(tokens):
        try:
            current_principal.reset(t)
        except ValueError:
            # Set inside an async test's own context, which ended with it.
            pass


@pytest.fixture
def mute(monkeypatch):
    """TTS unavailable: no pipeline, and initialising it fails."""
    from assistant.io.audio import streaming, tts
    monkeypatch.setattr(tts, "_pipeline", None)
    monkeypatch.setattr(tts, "init_tts", lambda: False)
    monkeypatch.setattr(streaming, "_pipeline", None)
    monkeypatch.setattr(streaming, "init_tts", lambda: False)


def _of(events, kind):
    return [e for e in events if e["type"] == kind]


# ─── Speech reaches the bus ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_speak_publishes_its_text_even_when_tts_is_unavailable(events, mute):
    from assistant.io.audio import tts

    played = await tts.speak("The kettle is on.")

    assert played is False, "control: TTS really was unavailable"
    replies = _of(events, "reply")
    assert [r["text"] for r in replies] == ["The kettle is on."]
    assert replies[0]["final"] is True and replies[0]["reply_id"]


@pytest.mark.asyncio
async def test_speak_streaming_publishes_deltas_then_one_final(events, mute):
    from assistant.io.audio.streaming import speak_streaming

    async def _tokens():
        for t in ("The first sentence is right here. ",
                  "And a second one follows it closely. ", "Done now."):
            yield t

    await asyncio.wait_for(speak_streaming(_tokens()), timeout=10)

    replies = _of(events, "reply")
    deltas = [r for r in replies if not r["final"]]
    finals = [r for r in replies if r["final"]]
    assert deltas, "no deltas were published"
    assert len(finals) == 1, f"expected one final, got {finals}"
    assert replies[-1]["final"], "the final must come after every delta"
    assert len({r["reply_id"] for r in replies}) == 1, "one reply, one id"
    for part in ("first sentence", "second one", "Done now."):
        assert part in finals[0]["text"]
    texts = [d["text"] for d in deltas]
    assert all(b.startswith(a) for a, b in zip(texts, texts[1:])), "each is all so far"
    assert texts[-1] == finals[0]["text"]


@pytest.mark.asyncio
async def test_a_leading_emotion_tag_is_not_shown(events, mute):
    """Pending replies reach `speak` with their tag; the tag is not words."""
    from assistant.io.audio import tts
    await tts.speak("[happy] All set!")
    assert [r["text"] for r in _of(events, "reply")] == ["All set!"]


@pytest.mark.asyncio
async def test_speech_during_a_device_turn_is_not_published(events, mute, principal):
    from assistant.io.audio import tts
    principal("device:phone")
    await tts.speak("Answer for the phone.")
    assert _of(events, "reply") == []


@pytest.mark.asyncio
async def test_proactive_speech_outside_any_turn_is_published(events, mute, principal):
    """The control for the test above: no principal is TENKA's own speech."""
    from assistant.io.audio import tts
    principal(None)
    await tts.speak("Time for a break.")
    assert [r["text"] for r in _of(events, "reply")] == ["Time for a break."]


def test_tts_failure_raises_one_attention_notice(events, monkeypatch):
    from assistant.io.audio import tts
    monkeypatch.setattr(tts, "_pipeline", None)
    monkeypatch.setattr(tts, "_mute_noticed", False)
    monkeypatch.setitem(sys.modules, "kokoro", None)  # import fails, nothing loads

    assert tts.init_tts() is False
    assert tts.init_tts() is False

    notices = _of(events, "notice")
    assert len(notices) == 1 and notices[0]["kind"] == "attention"


# ─── Who is shown ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_local_turn_shows_what_was_typed(turn, events, monkeypatch):
    monkeypatch.setattr("assistant.main.detect_intent", _never_detect)
    await turn("/help", _local_grants(), source="chat")
    assert [e["text"] for e in _of(events, "user_said")] == ["/help"]


@pytest.mark.asyncio
async def test_a_studio_turn_is_not_shown_as_if_typed_here(turn, events, monkeypatch):
    monkeypatch.setattr("assistant.main.detect_intent", _never_detect)
    await turn("/help", _remote_grants(), source="studio",
               principal="device:phone")
    assert _of(events, "user_said") == []
    assert _of(events, "reply") == []


def test_user_said_refuses_a_device_principal_itself(events, principal):
    """Depth behind main.py's source check: the bus asks too."""
    principal("device:phone")
    ui_bus.user_said("hello")
    principal(None)
    ui_bus.user_said("hello")
    assert _of(events, "user_said") == []
    principal(LOCAL_PRINCIPAL)
    ui_bus.user_said("hello")
    assert [e["text"] for e in _of(events, "user_said")] == ["hello"]


async def _never_detect(*a, **k):
    raise AssertionError("a slash command must not reach intent detection")


@pytest.mark.asyncio
async def test_slash_output_is_published_once_in_full(turn, events, monkeypatch, capsys):
    monkeypatch.setattr("assistant.main.detect_intent", _never_detect)
    from assistant import slash_commands
    monkeypatch.setattr(slash_commands, "handle",
                        lambda t: "line one\nline two\nline three")

    await turn("/whatever", _local_grants(), source="chat")

    replies = _of(events, "reply")
    assert len(replies) == 1, f"published {len(replies)} times"
    assert replies[0]["text"] == "line one\nline two\nline three"
    assert "line two" in capsys.readouterr().out, "the console still prints it"


@pytest.mark.asyncio
async def test_console_only_slash_output_shows_only_its_pointer(
        turn, events, monkeypatch, capsys):
    """A live pair code prints on the console and never reaches the notch."""
    monkeypatch.setattr("assistant.main.detect_intent", _never_detect)
    from assistant import slash_commands
    monkeypatch.setattr(slash_commands, "handle", lambda t: slash_commands.ConsoleOnly(
        "Pair code minted.\nCode: ZX81-SECRET\n", notch="Shown in the console."))

    await turn("/studio pair phone", _local_grants(), source="chat")

    assert [r["text"] for r in _of(events, "reply")] == ["Shown in the console."]
    assert "ZX81-SECRET" in capsys.readouterr().out, "control: the console has it"


def test_the_real_pair_command_is_console_only(monkeypatch):
    """The command itself declares it, so the test above is about real output."""
    from assistant import slash_commands
    import types as _t
    store = _t.SimpleNamespace(mint=lambda label, grants: _t.SimpleNamespace(
        code="ZX81-SECRET", expires_at=time.monotonic() + 60))
    monkeypatch.setattr(slash_commands, "_resolve_running_main",
                        lambda: _t.SimpleNamespace(_studio_pair_store=store))
    monkeypatch.setattr(slash_commands, "_pairing_endpoint",
                        lambda m: ("http://127.0.0.1:1", False))
    monkeypatch.setattr(slash_commands, "_pair_code_ascii_qr", lambda p: "QR")
    out = slash_commands._studio_pair("phone")
    assert "ZX81-SECRET" in out
    assert "ZX81-SECRET" not in slash_commands.notch_text(out)


# ─── Secrets ─────────────────────────────────────────────────────────────────

def test_user_said_masks_text_a_detector_recognises(events, principal, monkeypatch):
    monkeypatch.setattr(sensitive_input, "_detectors",
                        [lambda t: "hunter2" in t])
    principal(LOCAL_PRINCIPAL)
    ui_bus.user_said("my password is hunter2")
    assert [e["text"] for e in _of(events, "user_said")] == [
        sensitive_input.PLACEHOLDER]


def test_user_said_masks_the_answer_to_an_armed_secret_question(events, principal):
    principal(LOCAL_PRINCIPAL)
    asked = PendingState("t_secret_question", timeout=30.0, sensitive_input=True)
    asked.set({"k": 1})
    try:
        ui_bus.user_said("plain words")
    finally:
        asked.clear()
    assert [e["text"] for e in _of(events, "user_said")] == [
        sensitive_input.PLACEHOLDER]


def test_reply_masks_secret_text_but_secret_cards_carry_it(events, principal,
                                                            monkeypatch):
    monkeypatch.setattr(sensitive_input, "_detectors",
                        [lambda t: "hunter2" in t])
    principal(None)
    ui_bus.reply("it is hunter2", "r1")
    ui_bus.secret("c1", "recovery_phrase", "Save this", "hunter2", ["/x"])
    assert _of(events, "reply")[0]["text"] == sensitive_input.PLACEHOLDER
    assert _of(events, "secret")[0]["body"] == "hunter2"


# ─── A bad subscriber ───────────────────────────────────────────────────────

def test_a_subscriber_that_raises_breaks_nothing_and_logs_no_body(
        events, principal, caplog):
    def _bad(event):
        raise RuntimeError(f"boom {event}")
    after: list = []
    ui_bus.subscribe(_bad)
    ui_bus.subscribe(after.append)
    try:
        principal(None)
        with caplog.at_level(logging.WARNING):
            ui_bus.reply("BODY-TEXT-42", "r1")
            with ui_bus.acting():
                pass
    finally:
        ui_bus.unsubscribe(_bad)
        ui_bus.unsubscribe(after.append)
    assert [e["type"] for e in after] == ["reply", "lock", "lock"]
    assert "RuntimeError" in caplog.text, "control: the failure was logged"
    assert "BODY-TEXT-42" not in caplog.text
    assert ui_bus.is_acting() is False


# ─── acting() ────────────────────────────────────────────────────────────────

def test_acting_nests_and_emits_only_on_the_edges(events):
    with ui_bus.acting():
        assert ui_bus.is_acting()
        with ui_bus.acting():
            assert ui_bus.is_acting()
        assert ui_bus.is_acting(), "the inner exit must not unlock the outer"
    assert not ui_bus.is_acting()
    assert _of(events, "lock") == [{"type": "lock", "locked": True},
                                   {"type": "lock", "locked": False}]


def test_acting_unlocks_when_announcing_the_lock_raises(events):
    """A delivery that raises past the subscriber guard (BaseException) while
    announcing the lock must not leave the count held."""
    def _interrupt(event):
        if event == {"type": "lock", "locked": True}:
            raise KeyboardInterrupt
    ui_bus.subscribe(_interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            with ui_bus.acting():
                pass
    finally:
        ui_bus.unsubscribe(_interrupt)
    assert not ui_bus.is_acting(), "the lock count leaked"
    assert _of(events, "lock")[-1] == {"type": "lock", "locked": False}


def test_acting_unlocks_after_an_exception(events):
    with pytest.raises(ValueError):
        with ui_bus.acting():
            with ui_bus.acting():
                raise ValueError("x")
    assert not ui_bus.is_acting()
    assert _of(events, "lock")[-1] == {"type": "lock", "locked": False}


def _recording_handler(seen):
    async def _handler(params, llm_response, bridge):
        seen.append(ui_bus.is_acting())
        return "ok"
    return _handler


@pytest.fixture
def stub_dispatch(monkeypatch):
    """`execute()` resolves this stub for any intent; no preferences DB."""
    import assistant.actions as act
    seen: list = []
    monkeypatch.setattr(act.tool_registry, "get",
                        lambda intent: _recording_handler(seen))
    monkeypatch.setattr(act, "_apply_preference_defaults", lambda i, p: p)
    return seen


async def _execute_locally(intent):
    import assistant.actions as act
    token = act.current_grants.set(act.LOCAL_GRANTS)
    try:
        return await act.execute(intent, {})
    finally:
        act.current_grants.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [
    "code_executor", "computer_task", "find_and_click", "manifest_dispatch",
    # The internal routing targets: in no table, so they take the default.
    "browser_action", "app_action",
    # And an intent nobody has classified yet: fail closed means it locks.
    "an_intent_added_tomorrow",
])
async def test_an_intent_that_can_drive_the_desktop_locks(events, stub_dispatch,
                                                           intent):
    assert await _execute_locally(intent) == "ok"
    assert stub_dispatch == [True]
    assert _of(events, "lock") == [{"type": "lock", "locked": True},
                                   {"type": "lock", "locked": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["get_time", "small_talk", "create_note"])
async def test_an_intent_that_cannot_does_not_lock(events, stub_dispatch, intent):
    assert await _execute_locally(intent) == "ok"
    assert stub_dispatch == [False], "control: the handler did run"
    assert _of(events, "lock") == []


@pytest.mark.asyncio
async def test_a_refused_intent_takes_no_lock(events, stub_dispatch):
    import assistant.actions as act
    token = act.current_grants.set(frozenset())
    try:
        await act.execute("get_time", {})
    finally:
        act.current_grants.reset(token)
    assert stub_dispatch == [], "control: the gate refused before dispatch"
    assert _of(events, "lock") == []


def _detect_as(monkeypatch, intent, **params):
    from assistant import main as main_mod
    from assistant.intent import IntentResult

    async def _detect(*a, **k):
        return IntentResult(intent=intent, response="", params=params)
    monkeypatch.setattr(main_mod, "detect_intent", _detect)
    monkeypatch.setattr(main_mod.regex_router, "pre_route", lambda t: None)


@pytest.mark.asyncio
async def test_a_small_talk_turn_takes_no_lock(turn, events, monkeypatch):
    """Answering is not acting: the notch stays usable while she talks."""
    from assistant import main as main_mod
    from assistant.io.audio import streaming
    monkeypatch.setattr(main_mod.memory, "get_recent", lambda *a, **k: [])

    async def _stream(*a, **k):
        for chunk in ("[neutral] ", "Hey ", "there."):
            yield chunk
    monkeypatch.setattr(main_mod.llm, "stream_for_small_talk", _stream)
    said = []

    async def _speak_streaming(tokens, bridge=None, emotion="neutral"):
        parts = [t async for t in tokens]
        said.append("".join(parts))
        return True, said[-1]
    monkeypatch.setattr(streaming, "speak_streaming", _speak_streaming)

    async def _write_reply(tokens, bridge=None, emotion="neutral", intent=""):
        return await _speak_streaming(tokens)
    from assistant.io.audio import written
    monkeypatch.setattr(written, "write_reply", _write_reply)
    _detect_as(monkeypatch, "small_talk")

    await turn("how are you", _local_grants(), source="chat")

    assert said, "control: the small-talk path really ran"
    assert _of(events, "lock") == []


@pytest.mark.asyncio
async def test_a_two_step_plan_locks_once(turn, events, monkeypatch, stub_dispatch):
    """One lock for the whole plan: it must not drop between steps, where the
    notch would briefly take input in the middle of a plan."""
    import assistant.actions as act
    from assistant.brain import plan_runner
    monkeypatch.setattr("assistant.main._task_store.begin", lambda *a, **k: None)

    async def _run(goal, **k):
        await act.execute("find_and_click", {})
        await act.execute("app_action", {})
        return "both done"
    monkeypatch.setattr(plan_runner, "run", _run)
    _detect_as(monkeypatch, "planner", goal="open it then click it")

    await turn("open it then click it", _local_grants(), source="chat")

    assert stub_dispatch == [True, True], "control: both steps dispatched"
    assert _of(events, "lock") == [{"type": "lock", "locked": True},
                                   {"type": "lock", "locked": False}]


@pytest.mark.asyncio
async def test_a_resumed_two_step_plan_locks_once(turn, events, monkeypatch,
                                                  stub_dispatch):
    """The pending chain resumes a suspended plan; same one-lock rule."""
    import assistant.actions as act
    from assistant import main as main_mod
    from assistant.brain import plan_runner

    async def _handler(text, *a):
        act.pending_messaging_send.clear()
        return "Sent."
    rows = [(_handler,) + tuple(r[1:])
            if r[5] is act.pending_messaging_send else r
            for r in main_mod._PENDING_HANDLERS]
    monkeypatch.setattr(main_mod, "_PENDING_HANDLERS", rows)

    async def _resume(answer):
        await act.execute("find_and_click", {})
        await act.execute("app_action", {})
        return "resumed"
    monkeypatch.setattr(plan_runner, "has_suspended_plan", lambda: True)
    monkeypatch.setattr(plan_runner, "resume", _resume)
    _detect_as(monkeypatch, "small_talk")
    act.pending_messaging_send.set({"to": "Alex"}, principal=LOCAL_PRINCIPAL)
    try:
        await turn("yes", _local_grants(), source="chat")
    finally:
        act.pending_messaging_send.clear()

    assert stub_dispatch == [True, True], "control: the plan resumed"
    assert _of(events, "lock") == [{"type": "lock", "locked": True},
                                   {"type": "lock", "locked": False}]


@pytest.mark.asyncio
async def test_the_code_executor_retry_path_is_locked(events, monkeypatch):
    """A pending handler retries a task by calling the orchestrator directly,
    outside `execute()` -- the lock has to be taken there too."""
    import assistant.actions as act
    from assistant.code_executor import orchestrator
    from assistant.actions.pending_handlers import handle_pending_device_auth
    from assistant.io import messaging_bridge
    seen = []

    async def _task(goal, llm_func, tts_func=None, **k):
        seen.append(ui_bus.is_acting())
        return "sent"
    monkeypatch.setattr(orchestrator, "_execute_code_task", _task)
    monkeypatch.setattr(messaging_bridge, "is_client_outdated", lambda s: False)
    monkeypatch.setattr(messaging_bridge, "is_connected", lambda s: True)
    act.pending_device_auth.set({"service": "chatapp", "original_goal": "send hi"})
    try:
        out = await handle_pending_device_auth("done")
    finally:
        act.pending_device_auth.clear()
    assert "sent" in out, "control: the retry really ran"
    assert seen == [True]


@pytest.mark.asyncio
async def test_procedure_replay_holds_acting_for_every_caller(events, monkeypatch):
    from assistant import procedure_executor as pe
    seen = []

    async def _steps(proc, text):
        seen.append(ui_bus.is_acting())
        return types.SimpleNamespace(text="done")
    monkeypatch.setattr(pe, "_run_procedure_steps", _steps)
    assert await pe.run_procedure({"name": "p"}, "go") == "done"
    assert seen == [True]


@pytest.mark.asyncio
async def test_scheduled_turns_hold_acting(events, monkeypatch, stub_dispatch):
    """Both scheduler entry points, through their real code."""
    from assistant import procedure_executor as pe
    from assistant import procedures, scheduler
    seen = []

    async def _steps(proc, text):
        seen.append(ui_bus.is_acting())
        return types.SimpleNamespace(text="done")
    monkeypatch.setattr(pe, "_run_procedure_steps", _steps)
    monkeypatch.setattr(procedures, "find_by_name_or_trigger",
                        lambda *a, **k: {"name": "p"})

    await scheduler._async_run_handler({"task_type": "web_search", "task_goal": "q"})
    await scheduler._async_run_handler({"task_type": "procedure", "task_goal": "p"})
    # A search reads the web and drives nothing, so it does not lock.
    assert stub_dispatch == [False], "control: the scheduled search dispatched"
    assert seen == [True], "the scheduled procedure ran unlocked"


@pytest.mark.asyncio
async def test_a_fired_monitor_holds_acting(events, stub_dispatch):
    from assistant.brain.turn import run_local_intent
    await run_local_intent(intent="code_executor", params={"goal": "g"},
                           label="test")
    assert stub_dispatch == [True]


# ─── Confirmation cards ─────────────────────────────────────────────────────

def test_a_voice_armed_question_raises_a_confirm_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_voice_q", answers=("yes", "no"), timeout=30.0)
    q.set({"op": "delete"})
    assert _of(events, "confirm") == [], "no card before the question is asked"
    ui_bus.reply("Delete the file?", "r1")
    q.clear()

    assert _of(events, "confirm") == [{"type": "confirm",
                                       "card_id": "pending:t_voice_q:1",
                                       "prompt": "Delete the file?",
                                       "answers": ["yes", "no"]}]
    assert _of(events, "close_card") == [{"type": "close_card",
                                          "card_id": "pending:t_voice_q:1",
                                          "reason": "closed"}]


def test_a_device_armed_question_raises_no_card(events, principal):
    principal("device:phone")
    q = PendingState("t_device_q", answers=("yes", "no"), timeout=30.0)
    q.set({"op": "delete"})
    principal(None)  # a reply that *is* published, so silence means something
    ui_bus.reply("Something else entirely.", "r1")
    q.clear()
    assert _of(events, "reply"), "control: the reply was published"
    assert _of(events, "confirm") == []


def test_a_question_without_answers_raises_no_card(events, principal):
    """Card behaviour is data: a question declaring no answers is typed."""
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_typed_q", timeout=30.0)
    q.set({"k": 1})
    ui_bus.reply("Which folder?", "r1")
    q.clear()
    assert _of(events, "reply"), "control: the reply was published"
    assert _of(events, "confirm") == []


def test_only_genuine_yes_no_questions_declare_answers():
    """Every registered question with a card is one its handler answers with
    exactly these words -- pinned so a new card is a decision, not a default."""
    from assistant.pending import pending_registry
    import assistant.actions  # noqa: F401 -- registers the states
    with_cards = {n: pending_registry.get(n).answers
                  for n in pending_registry.names()
                  if pending_registry.get(n).answers is not None}
    assert with_cards == {
        "destructive": ("confirm", "cancel"),
        "camera_settings": ("yes", "no"),
        "egress_confirm": ("yes", "no"),
        "knowledge_approval": ("yes", "no"),
        "messaging_send": ("yes", "no"),
        "proactive_offer": ("yes", "no"),
        # The notch is on this PC, and its button arrives as a local chat
        # turn -- the one kind of answer this live-only question takes.
        "web_snippet": ("yes", "no"),
    }


def test_an_answered_question_still_open_updates_its_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_reask_q", answers=("confirm", "cancel"), timeout=30.0)
    q.set({"step": 1})
    ui_bus.reply("Move it to Downloads?", "r1")
    q.reask()  # what the dispatch loop does after the handler answered
    ui_bus.reply("Move it to Desktop instead?", "r2")
    q.clear()
    confirms = _of(events, "confirm")
    assert [c["prompt"] for c in confirms] == [
        "Move it to Downloads?", "Move it to Desktop instead?"]
    assert {c["card_id"] for c in confirms} == {"pending:t_reask_q:1"}


@pytest.mark.asyncio
async def test_the_dispatch_loop_reasks_an_answered_open_question(
        turn, events, monkeypatch):
    """Through the real pending chain: a handler that answers and leaves its
    question armed gets the card updated with its new reply."""
    import assistant.actions as act
    from assistant import main as main_mod
    from assistant.io.audio import tts

    async def _handler(text, *a):
        act.pending_messaging_send.touch()
        return "Send it to Sam instead?"
    rows = [(_handler,) + tuple(r[1:])
            if r[5] is act.pending_messaging_send else r
            for r in main_mod._PENDING_HANDLERS]
    assert rows != list(main_mod._PENDING_HANDLERS), "walked nothing"
    monkeypatch.setattr(main_mod, "_PENDING_HANDLERS", rows)
    monkeypatch.setattr(main_mod.tts, "speak", _real_speak_publishes)
    _detect_as(monkeypatch, "small_talk")
    act.pending_messaging_send.set({"to": "Alex"}, principal=LOCAL_PRINCIPAL)
    ui_bus.reply("Send it to Alex?", "r0")
    try:
        await turn("no, sam", _local_grants(), source="chat")
    finally:
        act.pending_messaging_send.clear()
    assert [c["prompt"] for c in _of(events, "confirm")] == [
        "Send it to Alex?", "Send it to Sam instead?"]


@pytest.mark.parametrize("personality", ["tsundere", "warm_honest", "minimal"])
@pytest.mark.asyncio
async def test_an_unclear_answer_reasks_what_yes_will_send(
        events, principal, monkeypatch, personality):
    """The re-prompt replaces the card's question while "yes" still sends, so
    it has to name what is sent and to whom -- in every personality."""
    import assistant.actions as act
    from assistant import personalities
    from assistant.actions.pending_handlers import handle_pending_messaging_send
    from assistant.io import messaging_bridge
    sent = []
    monkeypatch.setattr(messaging_bridge, "execute",
                        lambda *a, **k: sent.append(a) or {"ok": True})
    monkeypatch.setattr(personalities, "_active_loader",
                        personalities.PersonalityLoader(personality))
    principal(LOCAL_PRINCIPAL)
    act.pending_messaging_send.set(
        {"service": "chatapp", "phone": "+100", "resolved_name": "Sam",
         "text": "running late, see you at six"})
    ui_bus.reply("Send it?", "r0")
    try:
        act.pending_messaging_send.reask()
        reply = await handle_pending_messaging_send("wait what")
        ui_bus.reply(reply, "r1")
        assert act.pending_messaging_send.active, "control: still asking"
    finally:
        act.pending_messaging_send.clear()
    assert sent == [], "an unclear answer sent the message"
    assert "Sam" in reply and "running late, see you at six" in reply, reply
    assert _of(events, "confirm")[-1]["prompt"] == reply


async def _real_speak_publishes(text, *a, **k):
    """The one thing about `tts.speak` these tests need: it publishes."""
    from assistant.io.audio.tts import _publish_reply
    _publish_reply(text)


def test_a_waiting_question_is_dropped_at_turn_end(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_turn_end_q", answers=("yes", "no"), timeout=30.0)
    with ui_bus.turn():
        q.set({"k": 1})  # the turn ends without asking it
    assert not ui_bus.is_open("pending:t_turn_end_q"), "still waiting after its turn"
    ui_bus.reply("Something unrelated, later.", "r1")
    q.clear()
    assert _of(events, "confirm") == []


@pytest.mark.asyncio
async def test_every_queued_turn_drops_its_unasked_questions(events, monkeypatch):
    """A turn that armed a question and ended without asking it must not
    let TENKA's next sentence -- a reminder, a nudge -- become its prompt."""
    from assistant import main as main_mod
    q = PendingState("t_unasked_q", answers=("yes", "no"), timeout=30.0)

    async def _pipeline(*a, **k):
        q.set({"k": 1})  # armed under the turn's local principal; never asked
    monkeypatch.setattr(main_mod, "_turn_pipeline", _pipeline)

    await main_mod.process_text_from_queue(
        "chat", "x", None, grants=frozenset(), principal=LOCAL_PRINCIPAL)
    ui_bus.reply("Reminder: stretch.", "r1")
    q.clear()
    assert _of(events, "reply"), "control: the later reply was published"
    assert _of(events, "confirm") == []


@pytest.mark.asyncio
async def test_a_scheduled_turn_drops_its_unasked_questions(events, monkeypatch):
    from assistant import procedure_executor as pe
    from assistant import procedures, scheduler
    q = PendingState("t_sched_q", answers=("yes", "no"), timeout=30.0)

    async def _steps(proc, text):
        q.set({"k": 1})  # under the scheduler's local principal; never asked
        return types.SimpleNamespace(text="done")
    monkeypatch.setattr(pe, "_run_procedure_steps", _steps)
    monkeypatch.setattr(procedures, "find_by_name_or_trigger",
                        lambda *a, **k: {"name": "p"})
    await scheduler._async_run_handler({"task_type": "procedure", "task_goal": "p"})
    assert q.active and q.owned_by(LOCAL_PRINCIPAL), "control: it was armed"
    ui_bus.reply("Something unrelated, later.", "r1")
    q.clear()
    assert _of(events, "confirm") == []


@pytest.mark.asyncio
async def test_a_fired_monitor_drops_its_unasked_questions(events, monkeypatch):
    """Through the real event bus and the dispatcher `main.py` installs."""
    import assistant.actions as act
    from assistant.automation.event_bus import EventBus
    from assistant.brain.turn import run_local_intent
    q = PendingState("t_monitor_q", answers=("yes", "no"), timeout=30.0)

    async def _arms(params, llm_response, bridge):
        q.set({"k": 1})  # under the monitor's local principal; never asked
        return "ok"
    monkeypatch.setattr(act.tool_registry, "get", lambda intent: _arms)
    monkeypatch.setattr(act, "_apply_preference_defaults", lambda i, p: p)
    bus = EventBus()
    bus.set_turn_dispatcher(run_local_intent)
    await bus._run_code_executor("g")
    assert q.active and q.owned_by(LOCAL_PRINCIPAL), "control: it was armed"
    ui_bus.reply("Something unrelated, later.", "r1")
    q.clear()
    assert _of(events, "confirm") == []


def test_a_secret_question_raises_no_confirm_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_secret_q", answers=("yes", "no"), timeout=30.0,
                     sensitive_input=True)
    q.set({"k": 1})
    ui_bus.reply("Say your phrase.", "r1")
    q.clear()
    assert _of(events, "confirm") == []


def test_an_expired_question_closes_its_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_expiring_q", answers=("yes", "no"), timeout=0.01)
    q.set({"k": 1})
    ui_bus.reply("Shall I?", "r1")
    time.sleep(0.03)
    assert q.payload is None
    assert _of(events, "close_card") == [{"type": "close_card",
                                          "card_id": "pending:t_expiring_q:1",
                                          "reason": "expired"}]


def test_a_concurrent_turn_cannot_ask_another_turns_question(events, principal):
    """A scheduled task can fire mid-conversation: its sentence must not
    become the question the conversation armed, nor end it."""
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_concurrent_q", answers=("yes", "no"), timeout=30.0)
    with ui_bus.turn():
        q.set({"k": 1})
        with ui_bus.turn():  # the other turn, interleaved
            ui_bus.reply("Your scheduled search finished.", "r1")
        assert _of(events, "confirm") == [], "another turn's reply asked it"
        ui_bus.reply("Delete it?", "r2")
    q.clear()
    assert [c["prompt"] for c in _of(events, "confirm")] == ["Delete it?"]


def test_a_new_arm_takes_down_the_old_question(events, principal):
    """A new payload is a new question: the card that showed the old one
    closes at once, and only a reply of the arming turn asks the new one."""
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_rearm_q", answers=("yes", "no"), timeout=30.0)
    with ui_bus.turn():
        q.set({"to": "Alex"})
        ui_bus.reply("Send it to Alex?", "r1")
    with ui_bus.turn():
        q.set({"to": "Sam"})  # re-armed; this turn never asks it
        assert _of(events, "close_card") == [{"type": "close_card",
                                              "card_id": "pending:t_rearm_q:1",
                                              "reason": "replaced"}]
    ui_bus.reply("Unrelated news.", "r2")
    q.clear()
    assert [c["prompt"] for c in _of(events, "confirm")] == ["Send it to Alex?"]
    assert ui_bus.replay() == [{"type": "lock", "locked": False}],         "an old prompt is still on screen"


def test_a_device_overwriting_a_local_question_closes_its_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_overwrite_q", answers=("yes", "no"), timeout=30.0)
    q.set({"k": 1})
    ui_bus.reply("Shall I?", "r1")
    q.set({"k": 2}, principal="device:phone")
    assert _of(events, "close_card")[-1]["card_id"] == "pending:t_overwrite_q:1"
    q.clear()


@pytest.mark.asyncio
async def test_an_announced_message_raises_its_card_with_the_announcement(
        events, mute, monkeypatch):
    """The one arming site outside a turn: the notification flusher. "Read
    it" is not a yes/no question, so the real state declares no answers; it
    is given some here, to prove that a card-bearing question armed there is
    asked by the announcement and not by whatever TENKA says next."""
    from assistant import config, main as main_mod, recording
    import assistant.actions as act
    monkeypatch.setattr(act.pending_incoming_messages, "answers", ("read it",))
    monkeypatch.setattr(config, "MESSAGING_NOTIFY_DEBOUNCE", 1.0, raising=False)
    monkeypatch.setattr(recording, "is_active", lambda: False)
    # A batch whose debounce window has already passed.
    monkeypatch.setattr(main_mod, "_notification_debounce_buffer", {
        ("chatapp", "s1"): {"sender_name": "Sam", "messages": [{"text": "hi"}],
                            "first_seen": time.time() - 5, "chat_type": "private",
                            "service": "chatapp"}})
    monkeypatch.setattr(main_mod.messaging_bridge, "drain_notifications",
                        lambda: [])
    act.pending_incoming_messages.clear()
    try:
        await main_mod._drain_and_announce_notifications(None)
    finally:
        act.pending_incoming_messages.clear()

    confirms = _of(events, "confirm")
    assert len(confirms) == 1, f"events: {events}"
    assert "Sam" in confirms[0]["prompt"]
    # A card id names one arming: `pending:<state>:<arm>`.
    assert confirms[0]["card_id"] == act.pending_incoming_messages.card_id
    assert confirms[0]["card_id"].startswith("pending:incoming_messages:")


def test_subscribers_never_run_under_the_bus_lock(events, principal):
    import threading
    could_take = []

    def _probe(event):
        got = []
        t = threading.Thread(target=lambda: got.append(
            ui_bus._lock.acquire(timeout=1)) or (got[0] and ui_bus._lock.release()))
        t.start()
        t.join()
        could_take.append(got[0])
    ui_bus.subscribe(_probe)
    try:
        principal(None)
        ui_bus.reply("hello", "r1")
        with ui_bus.acting():
            pass
    finally:
        ui_bus.unsubscribe(_probe)
    assert could_take == [True, True, True]


def test_a_subscriber_that_publishes_keeps_the_order(events, principal):
    principal(None)

    def _echo(event):
        if event["type"] == "reply" and event["text"] == "first":
            ui_bus.notice("done", "echo", "")
    # The echoing subscriber runs *before* this recorder, so a nested
    # delivery would hand the recorder "echo" ahead of "first".
    seen: list = []
    ui_bus.subscribe(_echo)
    ui_bus.subscribe(seen.append)
    try:
        ui_bus.reply("first", "r1")
        ui_bus.reply("second", "r2")
    finally:
        ui_bus.unsubscribe(_echo)
        ui_bus.unsubscribe(seen.append)
    assert [e.get("text", e.get("title")) for e in seen] == [
        "first", "echo", "second"]


def test_replay_returns_the_lock_and_every_open_card(events, principal):
    principal(LOCAL_PRINCIPAL)
    ui_bus.ask_secret("a1", "Phrase")
    ui_bus.confirm("c1", "Sure?")
    ui_bus.close_card("c1", "closed")
    with ui_bus.acting():
        got = ui_bus.replay()
    assert got == [{"type": "lock", "locked": True},
                   {"type": "ask_secret", "card_id": "a1", "title": "Phrase"}]
    ui_bus.close_card("a1", "closed")


def test_closing_an_unknown_card_publishes_nothing(events):
    ui_bus.close_card("never-opened", "closed")
    assert events == []


# ─── Links ───────────────────────────────────────────────────────────────────

def test_a_setup_page_puts_its_link_in_the_chat_without_becoming_a_prompt(
        events, principal, monkeypatch):
    import webbrowser
    from assistant.actions.pending_handlers import open_setup_page
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    principal(LOCAL_PRINCIPAL)
    q = PendingState("t_link_q", answers=("yes", "no"), timeout=30.0)
    q.set({"k": 1})
    open_setup_page("https://example.invalid/setup")
    ui_bus.reply("Paste the code here.", "r2")
    q.clear()
    assert opened == ["https://example.invalid/setup"]
    assert len(_of(events, "confirm")) == 1
    assert "https://example.invalid/setup" in _of(events, "reply")[0]["text"]
    assert [c["prompt"] for c in _of(events, "confirm")] == ["Paste the code here."]


# ─── Notices, from their real sources ───────────────────────────────────────

def test_a_fired_reminder_raises_a_reminder_notice(events, monkeypatch):
    from assistant import proactive, reminders
    waits = iter([False, True])
    monkeypatch.setattr(reminders._stop_event, "wait",
                        lambda timeout=None: next(waits))
    monkeypatch.setattr(reminders, "list_pending", lambda: [
        {"id": 7, "remind_at": "2000-01-01T00:00:00", "message": "stretch"}])
    monkeypatch.setattr(reminders, "_mark_fired", lambda rid: None)
    put = []
    monkeypatch.setattr(proactive._proactive_queue, "put", put.append)

    reminders._poll_loop()

    assert put, "control: the reminder fired"
    assert _of(events, "notice") == [{"type": "notice", "kind": "reminder",
                                      "title": "Reminder", "body": "stretch"}]


@pytest.mark.parametrize("ran, kind", [(True, "done"), (False, "attention")])
def test_a_scheduled_task_raises_done_or_attention(events, monkeypatch, ran, kind):
    from assistant import scheduler
    monkeypatch.setattr(scheduler, "_run_handler", lambda t: (ran, "result text"))
    monkeypatch.setattr(scheduler, "_evaluate_condition", lambda t, r: (True, r))
    monkeypatch.setattr(scheduler, "_should_notify_sync", lambda t, r: (True, r))
    monkeypatch.setattr(scheduler, "_push_notification", lambda n, s: None)
    monkeypatch.setattr(scheduler, "_compute_next_fire", lambda c, n: "next")

    class _Repo:
        def update_after_fire(self, *a):
            pass
    monkeypatch.setattr(scheduler, "_repo", _Repo(), raising=False)

    scheduler._fire_task({"id": 1, "name": "nightly", "cron_expr": "* * * * *",
                          "notify_mode": "always"}, None)
    notices = _of(events, "notice")
    assert [n["kind"] for n in notices] == [kind]
    assert "nightly" in notices[0]["title"]


def test_a_monitor_raises_notices_when_it_fires_and_finishes(events, monkeypatch):
    from assistant import proactive
    from assistant.automation.event_bus import EventBus
    bus = EventBus()
    monkeypatch.setattr(bus, "_record_fire_async", lambda mid: None)
    monkeypatch.setattr(proactive._proactive_queue, "put", lambda item: None)

    bus._fire_action({"id": 1, "name": "battery", "action_type": "tts_notify",
                      "action_payload": "battery low"}, {})

    # What `run_coroutine_threadsafe` hands the callback.
    ok = concurrent.futures.Future()
    ok.set_result("cleaned up")
    bad = concurrent.futures.Future()
    bad.set_exception(RuntimeError("x"))
    bus._on_action_complete(ok)
    bus._on_action_complete(bad)

    assert [n["kind"] for n in _of(events, "notice")] == [
        "attention", "done", "attention"]


def test_notices_are_raised_only_at_their_real_sources():
    """The enumeration. A notice is a card on the person's screen; one raised
    from anywhere not listed here is a card nobody decided should exist."""
    expected = {
        ("assistant/reminders.py", "reminder"),
        ("assistant/scheduler.py", None),          # kind chosen by `ran`
        ("assistant/automation/event_bus.py", None),
        ("assistant/main.py", "done"),             # background file search
        ("assistant/io/audio/tts.py", "attention"),  # no voice
    }
    found = set()
    for path in (_ROOT / "assistant").rglob("*.py"):
        rel = path.relative_to(_ROOT).as_posix()
        if rel == "assistant/io/ui_bus.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call)
                    and getattr(n.func, "attr", None) == "notice"
                    and "ui_bus" in ast.unparse(n.func)):
                first = n.args[0] if n.args else None
                kind = first.value if isinstance(first, ast.Constant) else None
                found.add((rel, kind))
    assert found, "walked nothing"
    assert found == expected, f"notice sources changed: {sorted(found ^ expected)}"
