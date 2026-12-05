"""A typed or dictated backup recovery phrase reaches no log and no database.

While `backup_unlock_phrase` or `backup_restore_phrase` is armed and owned by
the principal speaking, whatever arrives may be the phrase. Every site that
would log or persist it has to say `<sensitive input>` instead, and the
handler still has to receive the real text -- a control that hides the phrase
by losing it would be the worse bug.

Only edges are stubbed: speech, the model, the restore itself. The turn
pipeline, the pending handlers, the repos and a real SQLite file in a tmp dir
are the real ones.

Run with:  py -3.11 -m pytest tests/test_phrase_not_logged.py -v
"""
import asyncio
import json
import logging
import struct
import types

import pytest

import assistant.actions as _act
from assistant import main as main_mod
from assistant.actions import LOCAL_GRANTS, LOCAL_PRINCIPAL
from assistant.core.capabilities import Capability
from assistant.io import unity_bridge
from assistant.io.audio import stt
from assistant.io.backup import orchestrator

PLACEHOLDER = "<sensitive input>"
# A published BIP39 test vector: valid checksum, no cancel words, guards nothing.
PHRASE = ("legal winner thank year wave sausage worth useful legal winner "
          "thank yellow")
MISTYPED = PHRASE.replace("yellow", "yelow")
# Short enough that a truncated or re-wrapped copy of the phrase still matches.
FRAGMENT = "winner thank"

STATES = ["pending_backup_unlock_phrase", "pending_backup_restore_phrase"]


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
    for name in STATES:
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
    _turn(PHRASE)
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


# ─── Before the turn: capture and enqueue ────────────────────────────────

@pytest.fixture
def armed():
    _act.pending_backup_unlock_phrase.set({}, principal=LOCAL_PRINCIPAL)


def test_a_unity_chat_message_is_queued_intact_and_not_logged(armed, caplog):
    caplog.set_level(logging.DEBUG)
    asyncio.run(main_mod.on_unity_event(
        {"event": "chat_message", "text": PHRASE}, unity_bridge.NullBridge()))
    assert main_mod._input_queue.get_nowait() == ("chat", PHRASE)
    assert FRAGMENT not in _logged(caplog)


def test_the_unity_event_server_does_not_log_the_text(armed, caplog):
    caplog.set_level(logging.DEBUG)
    received = []

    async def _run():
        body = json.dumps({"event": "chat_message", "text": PHRASE}).encode()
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
    assert received == [PHRASE]
    assert "Received from Unity" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_faster_whisper_does_not_log_the_text(armed, caplog, monkeypatch):
    model = types.SimpleNamespace(transcribe=lambda *a, **k: (
        [types.SimpleNamespace(text=PHRASE)], None))
    monkeypatch.setattr(stt, "_get_faster_whisper_model", lambda: model)
    caplog.set_level(logging.DEBUG)
    assert stt._transcribe_faster_whisper(None) == PHRASE
    assert "faster-whisper result" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_whisper_cpp_does_not_log_the_text(armed, caplog, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # the backend writes a debug wav to the cwd
    monkeypatch.setattr(stt, "_audio_to_wav_bytes", lambda a: b"")
    response = types.SimpleNamespace(raise_for_status=lambda: None,
                                     json=lambda: {"text": PHRASE})
    monkeypatch.setattr(stt.requests, "post", lambda *a, **k: response)
    caplog.set_level(logging.DEBUG)
    assert stt._transcribe_whisper_cpp(None) == PHRASE
    assert "whisper.cpp result" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)


def test_the_follow_up_listen_does_not_log_the_text(armed, caplog, monkeypatch):
    monkeypatch.setattr(main_mod, "recorder",
                        types.SimpleNamespace(is_recording=False))
    monkeypatch.setattr(main_mod, "record_until_silence",
                        lambda seconds: ([0.0], 2.0))
    monkeypatch.setattr(main_mod, "transcribe", lambda audio: PHRASE)
    caplog.set_level(logging.DEBUG)
    text, _ = asyncio.run(asyncio.wait_for(main_mod._follow_up_listen(), 5))
    assert text == PHRASE
    assert "[FOLLOWUP] Heard" in _logged(caplog)
    assert FRAGMENT not in _logged(caplog)
