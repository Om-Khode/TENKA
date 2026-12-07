"""A typed or dictated backup recovery phrase reaches no log and no database.

While `backup_unlock_phrase` or `backup_restore_phrase` is armed and owned by
the principal speaking, whatever arrives may be the phrase. Every site that
would log or persist it has to say `<sensitive input>` instead, and the
handler still has to receive the real text -- a control that hides the phrase
by losing it would be the worse bug.

Only edges are stubbed: speech, the model, the restore itself. The turn
pipeline, the pending handlers, the repos and a real SQLite file in a tmp dir
are the real ones.

Text that looks like a phrase is masked whatever is armed. So the tests of
the *armed* mechanism use `SHORT`, which the content check cannot recognise,
and the tests of the content check arm nothing. Otherwise each would pass on
the other's work.

The content check has two rules. With no question for a secret open, only an
exact phrase counts: 12 or 24 words, all on the wordlist -- so a shopping
list passes through. While one is open, for anyone, a phrase with typos or
around other words counts too.

Run with:  py -3.11 -m pytest tests/test_phrase_not_logged.py -v
"""
import asyncio
import hashlib
import json
import logging
import os
import struct
import subprocess
import sys
import types
from pathlib import Path

import pytest
from mnemonic import Mnemonic

# Before `assistant.main` is imported: it opens the real debug.log for writing.
os.environ["DEBUG_LOG"] = "false"

import assistant.actions as _act
from assistant import main as main_mod
from assistant.actions import LOCAL_GRANTS, LOCAL_PRINCIPAL
from assistant.core.capabilities import Capability
from assistant.io import unity_bridge
from assistant import recording
from assistant.core import sensitive_input
from assistant.io.audio import stt
from assistant.io.backup import crypto, orchestrator

PLACEHOLDER = "<sensitive input>"
# A published BIP39 test vector: valid checksum, no cancel words, guards nothing.
PHRASE = ("legal winner thank year wave sausage worth useful legal winner "
          "thank yellow")
MISTYPED = PHRASE.replace("yellow", "yelow")
TWO_MISTYPED = MISTYPED.replace("sausage", "sausge")
# Too little for the content check; only an armed prompt can mask it.
SHORT = "legal winner thank year"
# Short enough that a truncated or re-wrapped copy of the phrase still matches.
FRAGMENT = "winner thank"
# Ordinary text dense with wordlist words: what the loose rule used to swallow.
SHOPPING = ("add milk eggs bread butter cheese apple banana orange lemon sugar "
            "salt pepper to my shopping list")
POEM = ("spring rain fall gentle over garden young bird sing about summer love "
        "under silver moon")  # 15 words, every one on the wordlist

CONFIRM = "pending_backup_confirm_phrase"
STATES = ["pending_backup_unlock_phrase", "pending_backup_restore_phrase"]
ALL_STATES = STATES + [CONFIRM]
HINT = "looks like a recovery phrase"


def _phrase_containing(word: str) -> str:
    """A valid mnemonic holding `word`, found the same way every run."""
    maker = Mnemonic("english")
    for i in range(100_000):
        phrase = maker.to_mnemonic(hashlib.sha256(str(i).encode()).digest()[:16])
        if word in phrase.split():
            return phrase
    raise AssertionError(f"no mnemonic found holding {word!r}")


@pytest.fixture
def db(tmp_path, monkeypatch):
    from assistant import memory, telemetry
    from assistant.storage import db as db_module
    from assistant.storage.repos.memory import MemoryRepo
    from assistant.storage.repos.telemetry import TelemetryRepo

    db_module._reset_for_testing()
    db_module.init_db(tmp_path / "test.db")
    database = db_module.get_db()
    monkeypatch.setattr(memory, "_repo", MemoryRepo(database, tmp_path))
    monkeypatch.setattr(telemetry, "_repo", TelemetryRepo(database))
    yield database
    db_module._reset_for_testing()


@pytest.fixture(autouse=True)
def _clean():
    yield
    for name in ALL_STATES + ["pending_backup_oauth"]:
        getattr(_act, name).clear()
    orchestrator.set_unlocked_key(None)
    main_mod._shutdown_event.clear()
    from assistant.core import shutdown_signal
    shutdown_signal._reset_for_testing()
    while not main_mod._input_queue.empty():
        main_mod._input_queue.get_nowait()


@pytest.fixture
def edges(db, monkeypatch):
    """Stub what leaves the process; record what reaches it."""
    seen = types.SimpleNamespace(model=[], restored=[], spoken=[], topics=[])

    async def _speak(text, *a, **k):
        seen.spoken.append(text)

    async def _finish(*a, **k):
        return None

    async def _model(*a, **k):
        seen.model.append(repr((a, k)))
        # A deterministic tool intent: nothing downstream wants a model.
        return json.dumps({"intent": "get_time", "response": "",
                           "params": {}})

    async def _nothing(*a, **k):
        return 0

    async def _no_network(*a, **k):
        raise AssertionError("a unit test reached a real model")

    class _Topic:
        def push_turn(self, text, *a):
            seen.topics.append(text)

        def resolve_query(self, q):
            return q

        def get_topic_hint(self):
            return None

    import assistant.session as session_mod
    monkeypatch.setattr(session_mod, "get_current_session_id", lambda: "probe")
    monkeypatch.setattr(session_mod, "record_turn", lambda *a, **k: None)
    monkeypatch.setattr(main_mod.tts, "speak", _speak)
    monkeypatch.setattr(main_mod, "_finish_turn", _finish)
    monkeypatch.setattr(main_mod, "_wake_listener", None)
    monkeypatch.setattr(main_mod, "_publish_turn_status", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_get_topic_tracker", lambda: _Topic())
    monkeypatch.setattr(main_mod.procedures, "match_trigger", lambda t: None)
    monkeypatch.setattr(main_mod.shortcuts, "match_shortcut", lambda t: None)
    monkeypatch.setattr(main_mod.regex_router, "match_procedure_command",
                        lambda t: None)
    monkeypatch.setattr(main_mod.llm, "ask_for_intent", _model)
    monkeypatch.setattr(main_mod.llm, "chat", _model)
    monkeypatch.setattr(main_mod.knowledge_graph, "ingest_turn", _nothing)
    monkeypatch.setattr(main_mod, "_extract_and_store_facts", _nothing)
    from assistant.llm import contracts, router
    for module in (contracts, router):
        for name in ("get_llm_response", "get_llm_response_stream"):
            monkeypatch.setattr(module, name, _no_network)
    monkeypatch.setattr(orchestrator, "run_restore",
                        lambda phrase, provider: seen.restored.append(phrase))
    return seen


def _logged(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _stored(database) -> str:
    """Every value of every table, so a store nobody thought of still counts."""
    names = [r["name"] for r in database.fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert "conversations" in names, "walked nothing"
    return "\n".join(
        repr(tuple(row)) for name in names
        for row in database.fetchall(f'SELECT * FROM "{name}"'))


def _turn(text, source="chat", grants=LOCAL_GRANTS, principal=LOCAL_PRINCIPAL):
    return asyncio.run(asyncio.wait_for(main_mod.process_text_from_queue(
        source, text, unity_bridge.NullBridge(), grants=grants,
        principal=principal), 30))


# ─── The turn itself ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [PHRASE, MISTYPED], ids=["valid", "mistyped"])
@pytest.mark.parametrize("source", ["chat", "stt", "studio"])
@pytest.mark.parametrize("state_name", STATES)
def test_the_phrase_reaches_no_log_and_no_table(
        edges, db, caplog, state_name, source, text):
    principal = "device:abc" if source == "studio" else LOCAL_PRINCIPAL
    state = getattr(_act, state_name)
    state.set({}, principal=principal)
    caplog.set_level(logging.DEBUG)

    _turn(text, source=source, principal=principal)

    assert FRAGMENT not in _logged(caplog)
    assert FRAGMENT not in _stored(db)
    assert FRAGMENT not in "\n".join(edges.model + edges.topics)
    assert PLACEHOLDER in _logged(caplog)

    telemetry = db.fetchall("SELECT transcript FROM interaction_events")
    assert [r["transcript"] for r in telemetry] == [PLACEHOLDER]

    # ...and the handler still got the real thing.
    rows = db.fetchall("SELECT user_input FROM conversations")
    if text == MISTYPED:
        assert state.active, "a mistyped phrase must stay retryable"
        assert [r["user_input"] for r in rows] == [PLACEHOLDER]
    elif state_name == "pending_backup_unlock_phrase":
        assert orchestrator.is_unlocked()
        assert [r["user_input"] for r in rows] == [PLACEHOLDER]
    else:
        assert edges.restored == [PHRASE]
        assert main_mod._shutdown_event.is_set()
        assert rows == [], "a restore closes the database; nothing may write"


def test_with_nothing_armed_the_text_is_logged_as_before(edges, db, caplog):
    """The control: proves the capture above can see a phrase at all."""
    caplog.set_level(logging.DEBUG)
    _turn("what a lovely winner thank you")
    assert FRAGMENT in _logged(caplog)
    assert FRAGMENT in _stored(db)


def test_another_principals_prompt_does_not_mask_this_turn(edges, db, caplog):
    _act.pending_backup_unlock_phrase.set({}, principal="device:abc")
    caplog.set_level(logging.DEBUG)
    _turn("what a lovely winner thank you")
    assert FRAGMENT in _stored(db)
    assert not orchestrator.is_unlocked()


def test_an_owner_without_execute_is_refused_and_still_masked(
        edges, db, caplog):
    """A raise can lapse while the prompt is open. Skipping the handler must
    not drop the phrase into the ordinary pipeline."""
    _act.pending_backup_unlock_phrase.set({}, principal="device:abc")
    caplog.set_level(logging.DEBUG)

    _turn(PHRASE, source="studio", principal="device:abc",
          grants=frozenset({Capability.CHAT_SEND}))

    assert not orchestrator.is_unlocked()
    assert FRAGMENT not in _logged(caplog)
    assert FRAGMENT not in _stored(db)
    assert FRAGMENT not in "\n".join(edges.model)
    rows = db.fetchall("SELECT user_input, response FROM conversations")
    assert [r["user_input"] for r in rows] == [PLACEHOLDER]
    assert "execute permission" in rows[0]["response"]


@pytest.mark.parametrize("state_name", ALL_STATES)
def test_an_armed_prompt_masks_text_the_content_check_cannot_see(
        edges, db, caplog, state_name):
    assert not sensitive_input.looks_secret(SHORT)
    getattr(_act, state_name).set({"phrase": PHRASE},
                                  principal=LOCAL_PRINCIPAL)
    caplog.set_level(logging.DEBUG)
    _turn(SHORT)
    assert FRAGMENT not in _logged(caplog)
    assert FRAGMENT not in _stored(db)
    assert FRAGMENT not in "\n".join(edges.model + edges.topics)


@pytest.mark.parametrize("answer", ["saved it", PHRASE], ids=["yes", "typed"])
def test_confirming_the_phrase_is_masked_and_still_advances(
        edges, db, caplog, answer):
    _act.pending_backup_confirm_phrase.set({"phrase": PHRASE},
                                           principal=LOCAL_PRINCIPAL)
    caplog.set_level(logging.DEBUG)
    _turn(answer)
    assert FRAGMENT not in _logged(caplog)
    assert FRAGMENT not in _stored(db)
    rows = db.fetchall("SELECT user_input, intent FROM conversations")
    assert [(r["user_input"], r["intent"]) for r in rows] == [
        (PLACEHOLDER, "manage_backup")]
    if answer == "saved it":
        assert orchestrator.is_unlocked()
        assert _act.pending_backup_oauth.active


# ─── The content check: no prompt, no owner, any source ──────────────────

def _assert_never_recorded(db, caplog, edges):
    assert FRAGMENT not in _logged(caplog)
    assert FRAGMENT not in _stored(db)
    assert FRAGMENT not in "\n".join(edges.model + edges.topics)


@pytest.mark.parametrize("text", [
    PHRASE, PHRASE.title().replace(" ", ", ") + ".", " ".join([PHRASE] * 2),
], ids=["valid", "punctuated", "24-words"])
@pytest.mark.parametrize("source", ["chat", "stt", "studio"])
def test_a_phrase_with_nothing_armed_is_answered_and_never_recorded(
        edges, db, caplog, source, text):
    principal = "device:abc" if source == "studio" else LOCAL_PRINCIPAL
    caplog.set_level(logging.DEBUG)
    _turn(text, source=source, principal=principal)

    _assert_never_recorded(db, caplog, edges)
    assert edges.model == [] and not orchestrator.is_unlocked()
    rows = db.fetchall("SELECT user_input, response FROM conversations")
    assert [r["user_input"] for r in rows] == [PLACEHOLDER]
    assert HINT in rows[0]["response"]
    assert "unlock backup" in rows[0]["response"]
    assert len(rows[0]["response"]) < 120
    spoken = [] if source == "studio" else [rows[0]["response"]]
    assert edges.spoken == spoken


@pytest.mark.parametrize("state_name", ALL_STATES)
def test_someone_elses_prompt_neither_takes_nor_exposes_the_phrase(
        edges, db, caplog, state_name):
    state = getattr(_act, state_name)
    state.set({"phrase": "x"}, principal="device:abc")
    caplog.set_level(logging.DEBUG)
    _turn(PHRASE)
    _assert_never_recorded(db, caplog, edges)
    assert state.active and not orchestrator.is_unlocked()
    assert HINT in db.fetchone("SELECT response FROM conversations")["response"]


@pytest.mark.parametrize("text", [
    PHRASE,
    PHRASE.title().replace(" ", ", ") + ".",
    "\n".join(f"{i}. {w}" for i, w in enumerate(PHRASE.split(), 1)),
    " ".join([PHRASE] * 2),
], ids=["valid", "punctuated", "numbered", "24-words"])
def test_the_content_check_catches(text):
    assert sensitive_input.looks_secret(text)


NEAR_MISSES = [MISTYPED, TWO_MISTYPED,
               f"my recovery phrase is {PHRASE} please keep it",
               " ".join(PHRASE.split()[:11])]
NEAR_IDS = ["one-typo", "two-typos", "embedded", "one-short"]


@pytest.mark.parametrize("text", NEAR_MISSES, ids=NEAR_IDS)
def test_while_a_phrase_is_asked_for_near_misses_are_caught(text):
    """Anyone's question: this is the content check, not the owner's mask."""
    assert not sensitive_input.looks_secret(text), "control: unarmed, ordinary"
    _act.pending_backup_unlock_phrase.set({}, principal="device:abc")
    assert sensitive_input.looks_secret(text)


def test_while_a_phrase_is_asked_for_generated_phrases_with_two_typos_are_caught():
    _act.pending_backup_restore_phrase.set({}, principal="device:abc")
    for i in range(300):
        words = Mnemonic("english").to_mnemonic(
            hashlib.sha256(str(i).encode()).digest()[:16]).split()
        words[i % 12] = "qzx"
        words[(i + 5) % 12] = "vvk"
        assert sensitive_input.looks_secret(" ".join(words)), words


@pytest.mark.parametrize("text", [
    "",
    "what time is it",
    "unlock backup",
    "can you open the window and turn on the light in my room please",
    "remind me to call my brother about the car insurance before friday "
    "evening and then again next week if he does not answer the phone",
    "I think we should move the meeting to next month because half of the "
    "team will be away and nobody wants to present to an empty room",
    "play some music while I cook dinner and tell me when twenty minutes "
    "have passed so the rice does not burn again like it did yesterday",
    "search the web for the best way to learn a new language quickly",
    SHORT, SHOPPING, POEM, *NEAR_MISSES,
], ids=lambda t: t[:20] or "empty")
def test_the_content_check_leaves_ordinary_speech_alone(text):
    assert not sensitive_input.looks_secret(text)


@pytest.mark.parametrize("text", [SHOPPING, POEM], ids=["shopping", "poem"])
def test_an_ordinary_list_of_wordlist_words_goes_through_as_usual(
        edges, db, caplog, text):
    _turn(text)
    assert edges.model, "never reached normal handling"
    rows = db.fetchall("SELECT user_input, response FROM conversations")
    assert [r["user_input"] for r in rows] == [text]
    assert HINT not in (rows[0]["response"] or "")


def test_importing_the_assistant_installs_the_content_check():
    """The detector registers itself on import; nothing masks if nothing
    imports it. A fresh interpreter, so this file's own imports cannot help."""
    code = ("import assistant.main\n"
            "from assistant.core import sensitive_input\n"
            f"print(sensitive_input.loggable({PHRASE!r}))\n")
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        timeout=120, cwd=str(Path(__file__).resolve().parent.parent),
        env={**os.environ, "DEBUG_LOG": "false"})
    assert out.stdout.strip().splitlines()[-1:] == [PLACEHOLDER], out.stderr


# ─── The pending epilogue the early branch shares ────────────────────────

@pytest.fixture
def suspended_plan(monkeypatch):
    from assistant.brain import plan_runner
    resumed = []

    async def _resume(response):
        resumed.append(response)
        return None

    monkeypatch.setattr(plan_runner, "has_suspended_plan", lambda: True)
    monkeypatch.setattr(plan_runner, "resume", _resume)
    return resumed


def test_a_plan_is_not_resumed_when_no_handler_ran(edges, db, suspended_plan):
    _turn(PHRASE)
    assert suspended_plan == []


def test_a_plan_is_resumed_when_the_handler_ran(edges, db, suspended_plan):
    _act.pending_backup_unlock_phrase.set({}, principal=LOCAL_PRINCIPAL)
    _turn(PHRASE)
    assert len(suspended_plan) == 1


@pytest.mark.parametrize("state_name,answer", [
    ("pending_backup_unlock_phrase", MISTYPED),  # the early branch
    ("pending_backup_oauth", "hmm"),             # the ordinary chain
])
def test_a_foreign_attempt_is_logged_and_told_to_the_owner(
        edges, db, caplog, state_name, answer):
    """Answers that keep the state armed: a handler that clears it also
    clears the count, on either path."""
    state = getattr(_act, state_name)
    state.set({"step": "has_app"}, principal=LOCAL_PRINCIPAL)
    state.note_foreign_attempt()
    caplog.set_level(logging.DEBUG)
    _turn(answer)
    assert any(r.levelno == logging.WARNING
               and "foreign answer attempt" in r.getMessage()
               for r in caplog.records)
    assert main_mod._FOREIGN_ATTEMPT_NOTICE in edges.spoken[-1]


# ─── A phrase may contain the word "cancel" ──────────────────────────────

@pytest.mark.parametrize("state_name", STATES)
def test_a_phrase_containing_cancel_is_not_a_cancel(edges, db, state_name):
    phrase = _phrase_containing("cancel")
    getattr(_act, state_name).set({}, principal=LOCAL_PRINCIPAL)
    _turn(phrase)
    if state_name == "pending_backup_unlock_phrase":
        assert orchestrator.get_unlocked_key() == crypto.derive_key(phrase)
    else:
        assert edges.restored == [phrase]


@pytest.mark.parametrize("state_name", STATES)
def test_a_mistyped_phrase_containing_cancel_stays_retryable(
        edges, db, state_name):
    words = _phrase_containing("cancel").split()
    words[(words.index("cancel") + 1) % 12] = "qzx"
    state = getattr(_act, state_name)
    state.set({}, principal=LOCAL_PRINCIPAL)
    _turn(" ".join(words))
    assert state.active and edges.restored == []


@pytest.mark.parametrize("state_name", STATES)
def test_saying_cancel_still_cancels(edges, db, state_name):
    state = getattr(_act, state_name)
    state.set({}, principal=LOCAL_PRINCIPAL)
    _turn("actually cancel that please")
    assert not state.active and edges.restored == []


# ─── Long-form recording ─────────────────────────────────────────────────

def test_a_recorded_phrase_is_neither_logged_nor_stored(monkeypatch, caplog):
    import numpy as np
    saved = []
    monkeypatch.setattr(recording.memory, "save_chunk",
                        lambda sid, index, text: saved.append(text))
    caplog.set_level(logging.DEBUG)
    recording._flush_chunk("s", [np.zeros(160, dtype=np.int16)],
                           lambda audio: PHRASE)
    assert saved == [PLACEHOLDER]
    assert "[RECORDING] Chunk" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


# ─── Before the turn: capture and enqueue ────────────────────────────────

@pytest.fixture(params=["armed", "content"])
def captured(request):
    """The text a capture site receives, and why it must be masked."""
    if request.param == "armed":
        _act.pending_backup_unlock_phrase.set({}, principal=LOCAL_PRINCIPAL)
        return SHORT
    return PHRASE


def test_a_unity_chat_message_is_queued_intact_and_not_logged(captured, caplog):
    caplog.set_level(logging.DEBUG)
    asyncio.run(main_mod.on_unity_event(
        {"event": "chat_message", "text": captured}, unity_bridge.NullBridge()))
    assert main_mod._input_queue.get_nowait() == ("chat", captured)
    assert FRAGMENT not in _logged(caplog)


def test_the_unity_event_server_does_not_log_the_text(captured, caplog):
    caplog.set_level(logging.DEBUG)
    received = []

    async def _run():
        body = json.dumps({"event": "chat_message", "text": captured}).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">I", len(body)) + body)
        reader.feed_eof()
        writer = types.SimpleNamespace(get_extra_info=lambda n: "peer",
                                       close=lambda: None)
        bridge = unity_bridge.UnityBridge()

        async def _callback(message):
            received.append(message["text"])

        bridge._event_callback = _callback
        await asyncio.wait_for(bridge._handle_event_client(reader, writer), 5)

    asyncio.run(_run())
    assert received == [captured]
    assert "Received from Unity" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_faster_whisper_does_not_log_the_text(captured, caplog, monkeypatch):
    model = types.SimpleNamespace(transcribe=lambda *a, **k: (
        [types.SimpleNamespace(text=captured)], None))
    monkeypatch.setattr(stt, "_get_faster_whisper_model", lambda: model)
    caplog.set_level(logging.DEBUG)
    assert stt._transcribe_faster_whisper(None) == captured
    assert "faster-whisper result" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_whisper_cpp_does_not_log_the_text(captured, caplog, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # the backend writes a debug wav to the cwd
    monkeypatch.setattr(stt, "_audio_to_wav_bytes", lambda a: b"")
    response = types.SimpleNamespace(raise_for_status=lambda: None,
                                     json=lambda: {"text": captured})
    monkeypatch.setattr(stt.requests, "post", lambda *a, **k: response)
    caplog.set_level(logging.DEBUG)
    assert stt._transcribe_whisper_cpp(None) == captured
    assert "whisper.cpp result" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_the_follow_up_listen_does_not_log_the_text(captured, caplog, monkeypatch):
    monkeypatch.setattr(main_mod, "recorder",
                        types.SimpleNamespace(is_recording=False))
    monkeypatch.setattr(main_mod, "record_until_silence",
                        lambda seconds: ([0.0], 2.0))
    monkeypatch.setattr(main_mod, "transcribe", lambda audio: captured)
    caplog.set_level(logging.DEBUG)
    text, _ = asyncio.run(asyncio.wait_for(main_mod._follow_up_listen(), 5))
    assert text == captured
    assert "[FOLLOWUP] Heard" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


# ─── The Google app setup answers are secrets too ────────────────────────

@pytest.mark.parametrize("step,value", [
    ("client_secret", "GOCSPX-zzzzzzzzzz9999999999zzzz"),
    ("auth_code", "4/0AfJohXzzzzzzzzzz9999999999"),
])
def test_a_setup_credential_reaches_no_log_table_or_model(
        edges, db, caplog, monkeypatch, step, value):
    from assistant import credentials, oauth_helper

    saved: list[str] = []
    monkeypatch.setattr(credentials, "set_credential",
                        lambda s, k, v: saved.append(v))
    monkeypatch.setattr(oauth_helper, "get_setup_url", lambda *a, **k: "")
    monkeypatch.setattr(oauth_helper, "exchange_code_for_tokens",
                        lambda s, code, *a, **k: (
                            saved.append(code) or (False, "invalid_grant")))
    _act.pending_backup_oauth.set(
        {"step": step, "auth_url": "a", "token_url": "t", "scopes": "s",
         "redirect_uri": "r"}, principal=LOCAL_PRINCIPAL)
    caplog.set_level(logging.DEBUG)

    _turn(value)

    assert saved == [value], "the setup flow never received it"
    assert value not in _logged(caplog)
    assert value not in _stored(db)
    assert value not in "\n".join(edges.model + edges.topics)
