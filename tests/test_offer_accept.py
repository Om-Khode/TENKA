"""Answering a proactive offer: "yes" replays its action as this turn.

Spec 2026-12-06-proactive-offers section 3. Accepting executes nothing in the
handler: it returns `Replay(action_text)` and the turn runs again with that
text, under the answerer's own grants and principal. So every check the
action would meet if typed -- the pending loop's capability skip and owner
check, the dispatch gate, the destructive confirmation -- still applies.

Every turn here goes through the real `main.process_text_from_queue` with only
the edges stubbed (the 6a.5 harness). No model call, no real file touched, no
desktop: every intent handler is a recording stub except where a test names
the real one, and that test fakes what the real one reads.

Run with:  py -3.11 -m pytest tests/test_offer_accept.py -v
"""
import asyncio
import inspect
import os
import pathlib
import sys
import time

import pytest

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(_ROOT / "tests"))

from assistant.core.capabilities import Capability  # noqa: E402
from assistant.core.offer import (  # noqa: E402
    BACKOFF_BASE_SECS, REPLAY_MARKER, Offer, OfferLedger,
)
from assistant.core.principal import LOCAL_PRINCIPAL  # noqa: E402

# The 6a.5 harness: one real turn through main.py with only the edges stubbed.
from test_6a5_predispatch_gate import turn, _local_grants, _remote_grants  # noqa: E402,F401

ACTION = "open the project notes"
KIND = "deadline"


# ─── Fixtures ────────────────────────────────────────────────────────────────

class _Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def env(monkeypatch):
    """A fresh ledger, a recording dispatcher, scripted intent detection, and
    the post-dispatch bookkeeping made inert. Disarms the offer afterwards."""
    import assistant.actions as act
    from assistant import file_manager, knowledge_graph, main as main_mod
    from assistant import memory, personality, preferences, proactive
    from assistant.code_executor import orchestrator  # noqa: F401 -- bind before patching
    import assistant.code_executor as code_executor
    from assistant.intent import IntentResult

    clock = _Clock()
    ledger = OfferLedger(clock=clock)
    monkeypatch.setattr(proactive, "ledger", ledger)

    # -- intent detection: scripted by text, and recorded ------------------
    detected: list[str] = []
    routes: dict[str, tuple[str, dict]] = {}

    async def _detect(text, *a, **k):
        detected.append(text)
        intent, params = routes.get(text, ("get_time", {}))
        return IntentResult(intent=intent, response="", params=dict(params))
    monkeypatch.setattr(main_mod, "detect_intent", _detect)
    monkeypatch.setattr(main_mod.regex_router, "pre_route", lambda t: None)

    # -- dispatch: every handler a recorder unless passed through ----------
    dispatched: list[dict] = []
    passthrough: set[str] = set()
    real_get = act.tool_registry.get

    def _get(intent):
        if intent in passthrough:
            return real_get(intent)

        async def _recorder(params, llm_response, bridge=None, **k):
            dispatched.append({
                "intent": intent, "params": dict(params),
                "grants": act.current_grants.get(),
                "principal": act.current_principal.get(),
            })
            return "Done."
        return _recorder
    monkeypatch.setattr(act.tool_registry, "get", _get)
    monkeypatch.setattr(act, "_apply_preference_defaults", lambda i, p: p)

    # -- a handler that runs the action itself would land here -------------
    ran_code: list[str] = []

    async def _code_task(goal="", **k):
        ran_code.append(goal)
        return "ran it"
    monkeypatch.setattr(code_executor, "execute_code_task", _code_task)

    # -- post-dispatch bookkeeping: no SQLite, no model --------------------
    monkeypatch.setattr(main_mod._task_store, "begin", lambda *a, **k: None)
    monkeypatch.setattr(main_mod._task_store, "finish", lambda *a, **k: None)

    # Everything that learns from a turn, recorded: a replayed turn's words
    # are the model's, so none of these may see them as the user's.
    learned: list[tuple[str, str]] = []

    async def _ingest(text, *a, **k):
        learned.append(("kg", text))
    monkeypatch.setattr(knowledge_graph, "ingest_turn", _ingest)

    async def _extract_facts(text, *a, **k):
        learned.append(("facts", text))
        return []
    monkeypatch.setattr(main_mod.llm, "extract_facts", _extract_facts)
    monkeypatch.setattr(personality, "increment_conversation_count", lambda: 0)
    monkeypatch.setattr(personality, "get_metadata", lambda k: None)
    monkeypatch.setattr(personality, "set_metadata", lambda k, v: None)
    monkeypatch.setattr(personality, "process_turn",
                        lambda text, *a, **k: learned.append(("personality", text)))
    monkeypatch.setattr(preferences, "check_for_corrections",
                        lambda text, *a, **k: learned.append(("preferences", text)))
    monkeypatch.setattr(memory, "get_recent", lambda *a, **k: [])
    monkeypatch.setattr(file_manager, "is_protected_path", lambda p: False)

    class _Env:
        pass

    e = _Env()
    e.act, e.main, e.clock, e.ledger = act, main_mod, clock, ledger
    e.detected, e.routes, e.dispatched = detected, routes, dispatched
    e.passthrough, e.ran_code, e.learned = passthrough, ran_code, learned

    def arm(action_text: str = ACTION, *, age: float = 0.0, ttl: float = 120.0):
        offer = Offer(KIND, "Want me to open your notes?", action_text,
                      "editor", time.time() - age, ttl)
        act.pending_offer.set(offer, principal=LOCAL_PRINCIPAL)
        ledger.record_delivered(offer)  # what `deliver_offer` does
        return offer
    e.arm = arm

    act.pending_offer.clear()
    act.pending_destructive.clear()
    yield e
    act.pending_offer.clear()
    act.pending_destructive.clear()


def _saved_user_inputs(run) -> list[str]:
    out = []
    for args, kwargs in run.saved:
        out.append(kwargs.get("user_input", args[0] if args else None))
    return out


def _saved_responses(run) -> list[str]:
    out = []
    for args, kwargs in run.saved:
        out.append(kwargs.get("response", args[2] if len(args) > 2 else None))
    return out


# ─── Accepting ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_yes_from_owner_runs_one_turn_with_action_text(turn, env):
    env.routes[ACTION] = ("computer_task", {"goal": ACTION})
    env.arm()

    run = await turn("yes", _local_grants(), source="chat")

    assert env.detected == ["yes", ACTION], (
        "the action text was not run as a turn of its own, from the top")
    assert [d["intent"] for d in env.dispatched] == ["computer_task"], (
        f"expected exactly one dispatch of the action: {env.dispatched}")
    assert env.dispatched[0]["params"]["goal"] == ACTION
    assert f"{REPLAY_MARKER} {ACTION}" in _saved_user_inputs(run), (
        f"the replayed turn was not recorded as one: {_saved_user_inputs(run)}")
    assert ACTION not in _saved_user_inputs(run), "stored as if the user said it"
    assert not env.act.pending_offer.active, "the offer is still armed"
    assert env.ledger.allowed(KIND, 3), "an accept must not silence the kind"


@pytest.mark.asyncio
async def test_yes_from_non_owner_does_not_accept(turn, env):
    """A paired device that can chat says "yes" to the operator's offer. The
    loop's owner check skips the row; the offer stays armed for her."""
    env.routes[ACTION] = ("computer_task", {"goal": ACTION})
    offer = env.arm()

    await turn("yes", _remote_grants(), source="studio", principal="device:phone")

    assert env.detected == ["yes"], "a foreign yes replayed the action"
    assert "computer_task" not in [d["intent"] for d in env.dispatched]
    assert env.ran_code == []
    assert env.act.pending_offer.payload is offer, "the offer was disturbed"
    assert env.act.pending_offer.owned_by(LOCAL_PRINCIPAL)
    assert env.ledger.allowed(KIND, 3), "a foreign yes was counted as an answer"


@pytest.mark.asyncio
async def test_replayed_action_checked_by_dispatch_gate(turn, env):
    """The owner answers from a turn that cannot EXECUTE. The offer accepts --
    it decides only who may say yes -- and the replayed action is refused by
    `capability_refusal` at dispatch, exactly as if she had typed it."""
    import assistant.actions as act
    env.routes[ACTION] = ("computer_task", {"goal": ACTION})
    env.arm()

    run = await turn("yes", frozenset({Capability.CHAT_SEND}), source="chat",
                     principal=LOCAL_PRINCIPAL)

    assert env.ran_code == [], "the action ran outside dispatch"
    assert env.dispatched == [], "the action ran without EXECUTE"
    assert env.detected == ["yes", ACTION], "control: the offer was accepted"
    assert not env.act.pending_offer.active
    refusal = act._REFUSAL_NOT_HELD.format(cap=Capability.EXECUTE.value)
    assert refusal in _saved_responses(run), (
        f"the dispatch gate did not refuse it: {_saved_responses(run)}")


@pytest.mark.asyncio
async def test_destructive_action_text_arms_confirmation_not_deletion(
        turn, env, monkeypatch, tmp_path):
    """A model-written delete is only an utterance: it reaches the real
    `file_task` handler and stops at the ordinary confirmation."""
    import assistant.llm.contracts as contracts
    from assistant.actions import file_ops

    target = tmp_path / "old_notes.txt"
    target.write_text("keep me")
    action = "delete old_notes.txt"
    env.routes[action] = ("file_task", {"goal": action})
    env.passthrough.add("file_task")

    async def _parse(*a, **k):
        return '{"op": "delete", "name": "old_notes.txt"}'
    monkeypatch.setattr(contracts, "ask_for_intent", _parse)
    monkeypatch.setattr(file_ops, "_resolve_file_path", lambda name: target)
    monkeypatch.setattr(env.act, "_destructive_disclosed", True)
    env.arm(action)

    run = await turn("yes", _local_grants(), source="chat")

    assert env.detected == ["yes", action], "control: the offer was accepted"
    assert target.exists() and target.read_text() == "keep me", "it deleted"
    payload = env.act.pending_destructive.payload
    assert payload is not None, "no destructive confirmation was armed"
    assert payload["op"] == "delete" and payload["path"] == target
    assert env.act.pending_destructive.owned_by(LOCAL_PRINCIPAL)
    assert any("confirm" in (r or "") for r in _saved_responses(run))


# ─── Not accepting ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_late_yes_after_ttl_does_nothing(turn, env):
    """The state is still armed (its own timeout counts from delivery), but
    the offer itself is past its TTL. "yes" is then just a word."""
    env.routes[ACTION] = ("computer_task", {"goal": ACTION})
    env.arm(age=200.0, ttl=120.0)
    env.clock.t += 200.0  # the ledger's view of the same lapse
    env.ledger.allowed_any(3)  # the analyzer's tick settles it first
    assert env.act.pending_offer.active, "control: the state is still armed"

    await turn("yes", _local_grants(), source="chat")

    assert env.detected == ["yes"], "a stale offer was replayed"
    assert [d["intent"] for d in env.dispatched] == ["get_time"], (
        "the turn did not proceed with its own text")
    assert not env.act.pending_offer.active
    assert not env.ledger.allowed(KIND, 3), "a late answer was not an ignore"
    assert env.ledger._streak[KIND] == 1, "the late answer was counted twice"


# ─── Which words answer ──────────────────────────────────────────────────────

async def _answer(env, text):
    from assistant.actions.pending_handlers import handle_pending_offer
    env.arm()
    return await handle_pending_offer(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "yes", "Yes!", "YEAH.", "yep", "yup", "Sure", "ok", "Okay!", "please do",
    "Do it.", "go ahead", "Yes please!", "sure do", "Go for it!",
])
async def test_the_fixed_affirmations_accept(env, text):
    from assistant.core.offer import Replay
    resp = await _answer(env, text)
    assert isinstance(resp, Replay) and resp.text == ACTION, (text, resp)
    assert not env.act.pending_offer.active


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "good morning", "right", "yes but wait, what time is it",
    "sure, and also open my files",
    # A common sarcastic refusal: never consent to a replayed action.
    "yeah sure", "Yeah, sure.",
])
async def test_an_utterance_that_merely_contains_yes_is_an_ignore(env, text):
    """An accept runs an action nobody typed, so only the whole utterance
    counts. These are ignores: cleared, counted, the turn keeps its text."""
    resp = await _answer(env, text)
    assert resp is None, f"{text!r} was taken as an answer: {resp!r}"
    assert not env.act.pending_offer.active
    assert not env.ledger.allowed(KIND, 3), "an ignore was not counted"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "no", "Nope.", "no thanks", "Not now!", "cancel", "never mind", "stop",
])
async def test_the_fixed_declines_decline(env, text):
    resp = await _answer(env, text)
    assert resp == "Alright, I'll leave it.", (text, resp)
    assert not env.ledger.allowed(KIND, 3)


# ─── Final review: transcribed punctuation inside an answer ─────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Yes, please.", "Okay, do it.", "Ok, do it!", "ok do it", "okay do it",
])
async def test_an_affirmation_with_inner_punctuation_accepts(env, text):
    """Speech-to-text punctuates: "Yes, please." is still the whole of a set
    phrase once its commas are spaces."""
    from assistant.core.offer import Replay
    resp = await _answer(env, text)
    assert isinstance(resp, Replay) and resp.text == ACTION, (text, resp)


@pytest.mark.asyncio
async def test_a_decline_with_inner_punctuation_declines(env):
    assert await _answer(env, "No, thanks.") == "Alright, I'll leave it."


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Yes, but wait.", "Yes. What time is it?", "Sure, open my files.", "Right.",
])
async def test_punctuation_never_widens_the_match(env, text):
    resp = await _answer(env, text)
    assert resp is None, f"{text!r} was taken as an answer: {resp!r}"


@pytest.mark.asyncio
async def test_unrelated_utterance_clears_and_counts_ignore(turn, env):
    text = "what time is it"
    env.arm()

    await turn(text, _local_grants(), source="chat")

    assert env.detected == [text], "the unrelated turn was rerouted"
    assert len(env.dispatched) == 1 and env.dispatched[0]["intent"] == "get_time", (
        "the unrelated turn did not proceed normally")
    assert not env.act.pending_offer.active, "the offer outlived the next turn"
    assert not env.ledger.allowed(KIND, 3), "an ignore was not counted"


@pytest.mark.asyncio
async def test_no_counts_decline_and_doubles_silence(turn, env):
    env.arm()
    run = await turn("no", _local_grants(), source="chat")

    assert env.detected == ["no"] and env.dispatched == [], "a decline dispatched"
    assert not env.act.pending_offer.active
    assert "Alright, I'll leave it." in run.spoken
    assert not env.ledger.allowed(KIND, 3), "a decline did not silence the kind"
    env.clock.t += BACKOFF_BASE_SECS + 1
    assert env.ledger.allowed(KIND, 3), "control: one decline is one base period"

    env.arm()
    await turn("not now", _local_grants(), source="chat")
    env.clock.t += BACKOFF_BASE_SECS + 1
    assert not env.ledger.allowed(KIND, 3), "a second decline did not double"
    env.clock.t += BACKOFF_BASE_SECS
    assert env.ledger.allowed(KIND, 3), "control: the doubled silence ends"


@pytest.mark.asyncio
async def test_accept_does_not_use_local_grants(turn, env):
    """The replay runs under the answerer's authority, not the machine's. An
    owner whose turn holds everything except SYSTEM_CONTROL replays with
    exactly that set -- `LOCAL_GRANTS` would add it back."""
    import assistant.actions as act
    from assistant.actions import pending_handlers

    narrowed = frozenset(act.LOCAL_GRANTS) - {Capability.SYSTEM_CONTROL}
    env.routes[ACTION] = ("computer_task", {"goal": ACTION})
    env.arm()

    await turn("yes", narrowed, source="chat", principal=LOCAL_PRINCIPAL)

    assert len(env.dispatched) == 1, "control: the action was replayed"
    assert env.dispatched[0]["grants"] == narrowed, (
        f"the replay ran with {env.dispatched[0]['grants']}, not the answerer's")
    assert env.dispatched[0]["principal"] == LOCAL_PRINCIPAL

    # And the handler names no way to get local authority or dispatch itself.
    src = inspect.getsource(pending_handlers.handle_pending_offer)
    for forbidden in ("LOCAL_GRANTS", "set_grants", "run_turn",
                      "run_local_intent", "execute(", "execute_code_task"):
        assert forbidden not in src, f"handle_pending_offer mentions {forbidden}"


# ─── Fix round 2: a replayed turn is marked and teaches nothing ─────────────

def _small_talk_edges(monkeypatch, env):
    """The conversational path, with its model and audio edges faked. Small
    talk is where facts are extracted, so it is the path to test that on."""
    from assistant import knowledge_graph
    from assistant.io.audio import streaming
    env.routes[ACTION] = ("small_talk", {})

    async def _messages():
        return [], None
    monkeypatch.setattr(env.main, "_build_conversation_messages", _messages)
    monkeypatch.setattr(env.main, "_build_facts_context", lambda: "")
    monkeypatch.setattr(knowledge_graph, "build_kg_context", lambda t: None)

    async def _stream(*a, **k):
        for chunk in ("[neutral] ", "Sure."):
            yield chunk
    monkeypatch.setattr(env.main.llm, "stream_for_small_talk", _stream)

    async def _speak_streaming(tokens, bridge=None, emotion="neutral"):
        return True, "".join([t async for t in tokens])
    monkeypatch.setattr(streaming, "speak_streaming", _speak_streaming)


@pytest.mark.asyncio
async def test_a_replayed_turn_teaches_nothing(turn, env, monkeypatch):
    _small_talk_edges(monkeypatch, env)
    env.arm()

    run = await turn("yes", _local_grants(), source="chat")
    await asyncio.sleep(0)  # let fire-and-forget KG ingestion run

    assert env.detected == ["yes", ACTION], "control: the offer was accepted"
    assert f"{REPLAY_MARKER} {ACTION}" in _saved_user_inputs(run)
    taught = [(k, t) for k, t in env.learned if ACTION in (t or "")]
    assert taught == [], f"learned from the model's words as the user's: {taught}"


@pytest.mark.asyncio
async def test_the_same_words_typed_by_the_user_still_teach(turn, env, monkeypatch):
    """Control for the test above: the fakes do record, and an ordinary turn
    is unchanged -- unmarked, and learned from."""
    _small_talk_edges(monkeypatch, env)

    run = await turn(ACTION, _local_grants(), source="chat")
    await asyncio.sleep(0)  # let fire-and-forget KG ingestion run

    assert ACTION in _saved_user_inputs(run)
    kinds = {k for k, t in env.learned if t == ACTION}
    assert kinds == {"kg", "facts", "personality", "preferences"}, env.learned


# ─── Fix round 3: a sensitive turn reaches no later save site ───────────────

@pytest.mark.asyncio
async def test_a_sensitive_turn_is_stored_only_as_the_placeholder(turn, env, monkeypatch):
    """Pins what round 2's switch from `transcription` to `_recorded` at the
    slash, pending-chain, policy-refusal and `_save_turn` saves means for a
    sensitive turn: nothing, because the sensitive branch answers and returns
    first. The only row written is the placeholder, and the turn never reaches
    intent detection, which every one of those four sites comes after."""
    from assistant.core import sensitive_input
    monkeypatch.setattr(sensitive_input, "_detectors", [lambda t: "hunter2" in t])

    run = await turn("my password is hunter2", _local_grants(), source="chat")

    assert env.detected == [], "a sensitive turn went on past the secret branch"
    assert _saved_user_inputs(run) == [sensitive_input.PLACEHOLDER], run.saved
    assert not any("hunter2" in repr(row) for row in run.saved), "the secret was stored"
