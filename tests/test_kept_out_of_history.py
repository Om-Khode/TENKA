"""A turn saved with `security_skip` never hands TENKA's reply to a model.

Two kinds of turn are saved that way: one a security control refused or
skipped (KI-28 -- its reply may describe something that did not happen), and,
since Web Intelligence explain, one whose reply carries text a web page wrote
(`core.private_output.keep_out_of_history`). The row stays in the person's
transcript; what changes is what later prompts read.

CLAUDE.md rule 10: the mark is only as good as the readers that honour it. This
file enumerates every reader of recent turns in `assistant/` and pins each:

| Reader | Feeds | Treatment |
| --- | --- | --- |
| `main._build_conversation_messages` | chat model, compression model | reply dropped |
| `MemoryRepo.build_recent_context` | planner, code generation | reply dropped |
| `MemoryRepo.search_conversations` / `hybrid_search_conversations` | `memory_query` synthesis | reply blanked |
| `MemoryRepo.summarize_session` | (no caller today) | reply blanked |
| `actions/file_ops.handle_file_task` | the file-operation parser | reply blanked |
| `reflection._gather_reflection_context` | personality reflection | reply blanked |
| `proactive._load_recent_turns` | the offer composer | reply blanked |
| `intent.pick_last_exchange` | the intent classifier | whole exchange dropped (already) |
| `actions/simple._previous_reply` | reminder parsing | ignored (already) |
| `session.save_snapshot` / shutdown snapshot | next-session summary | whole turn dropped (already) |
| `llm/prompts._get_recent_memory` | personality prompt | user words only, by construction |
| `personality.check_absence` | nothing | timestamp only |
| `knowledge_graph` provenance lookup | nothing (no caller) | KG ingest is skipped for kept-out turns |
| `main` shutdown snapshot query | `session.save_snapshot` | carries `security_skip` |
| `storage/db.py` | FTS triggers | not a reader |

A new reader of `conversations` anywhere in the tree fails
`test_every_reader_of_recent_turns_is_accounted_for` until it is added here.

Run with:  py -3.11 -m pytest tests/test_kept_out_of_history.py -v
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.storage.repos.memory import for_models  # noqa: E402

MARK = "ZQXPAGEREPLY"


def _turns():
    return [
        {"id": 1, "timestamp": "2026-12-18T10:00:00", "user_input": "where is the cost set",
         "intent": "web_intelligence", "response": f"It doubles. {MARK}", "security_skip": 1,
         "session_id": "s1"},
        {"id": 2, "timestamp": "2026-12-18T10:01:00", "user_input": "thanks",
         "intent": "small_talk", "response": "Any time.", "security_skip": 0,
         "session_id": "s1"},
    ]


# ─── the rule ────────────────────────────────────────────────────────────────

def test_for_models_keeps_the_persons_words_and_drops_the_reply():
    out = for_models(_turns())
    assert out[0]["user_input"] == "where is the cost set"
    assert out[0]["response"] == ""
    assert out[1]["response"] == "Any time."
    assert MARK in _turns()[0]["response"], "the input was changed in place"


# ─── the repository, on a real database ──────────────────────────────────────

@pytest.fixture()
def repo(tmp_path):
    from assistant.storage.db import Database
    from assistant.storage.repos.memory import MemoryRepo
    db = Database(tmp_path / "m.db")
    for t in _turns():
        db.execute(
            "INSERT INTO conversations (timestamp, user_input, intent, response, "
            "session_id, security_skip) VALUES (?, ?, ?, ?, ?, ?)",
            (t["timestamp"], t["user_input"], t["intent"], t["response"],
             t["session_id"], t["security_skip"]))
    db.commit()
    try:
        yield MemoryRepo(db, tmp_path), db
    finally:
        db._conn.close()


def test_the_stored_row_is_untouched(repo):
    r, _ = repo
    rows = r.get_recent(5)
    assert MARK in rows[0]["response"] and rows[0]["security_skip"] == 1


def test_build_recent_context_drops_the_reply(repo):
    r, _ = repo
    ctx = r.build_recent_context()
    assert "where is the cost set" in ctx and "Any time." in ctx
    assert MARK not in ctx


def test_conversation_search_blanks_the_reply(repo):
    r, _ = repo
    for results in (r.search_conversations("cost"), r.hybrid_search_conversations("cost"),
                    r.search_conversations(MARK), r.hybrid_search_conversations(MARK)):
        assert all(MARK not in (x.get("response") or "") for x in results), results
    assert r.search_conversations("cost"), "searched nothing -- the test proves nothing"


def test_build_recent_context_writes_no_empty_reply_line(repo):
    """Not "Assistant: " with nothing after it: that reads as her having said
    nothing, and is an example a model copies."""
    r, _ = repo
    lines = r.build_recent_context().splitlines()
    i = next(n for n, line in enumerate(lines) if "where is the cost set" in line)
    assert not lines[i + 1].strip().startswith("Assistant:"), lines[i:i + 2]


def test_the_search_fallback_blanks_the_reply_too(repo, monkeypatch):
    """With neither index answering, the hybrid search falls back to LIKE --
    a separate return."""
    r, _ = repo
    monkeypatch.setattr(r, "_search_conversations_fts", lambda q, limit=10: [])
    results = r.hybrid_search_conversations("cost")
    assert results, "the fallback found nothing -- the test proves nothing"
    assert all(MARK not in (x.get("response") or "") for x in results)


def test_summarize_session_blanks_the_reply(repo):
    r, _ = repo
    text = r.summarize_session("s1")
    assert "where is the cost set" in text and MARK not in text


# ─── the readers outside the repository ──────────────────────────────────────

def test_the_conversation_messages_leave_the_reply_out(monkeypatch):
    from assistant import main as m
    monkeypatch.setattr(m.memory, "get_recent", lambda n=10, session_id="": _turns())
    monkeypatch.setattr(m, "_get_personality_switch_ts", lambda: None)
    messages, _ = asyncio.run(m._build_conversation_messages())
    text = " ".join(x["content"] for x in messages)
    assert "where is the cost set" in text and "Any time." in text
    assert MARK not in text


def test_the_compressed_history_leaves_the_reply_out(monkeypatch):
    from assistant import main as m
    import assistant.llm.contracts as contracts

    many = [dict(_turns()[0], id=i) for i in range(1, 20)] + [dict(_turns()[1], id=20)]
    seen: list = []

    async def _compress(turns):
        seen.append(turns)
        return "summary"

    monkeypatch.setattr(m.memory, "get_recent", lambda n=10, session_id="": many)
    monkeypatch.setattr(m, "_get_personality_switch_ts", lambda: None)
    monkeypatch.setattr(m, "_compression_cache", None)
    monkeypatch.setattr(contracts, "ask_for_context_compression", _compress)
    asyncio.run(m._build_conversation_messages())
    assert seen, "compression never ran -- the test proves nothing"
    assert all(MARK not in t["response"] for t in seen[0])


def test_the_file_parser_does_not_read_the_reply(monkeypatch):
    import assistant.llm.contracts as contracts
    from assistant import memory
    from assistant.actions import file_ops

    prompts: list[str] = []

    class _Stop(Exception):
        pass

    async def _ask(prompt, **k):
        prompts.append(prompt)
        raise _Stop()

    monkeypatch.setattr(memory, "get_recent", lambda n=10, session_id="": _turns()[:1])
    monkeypatch.setattr(contracts, "ask_for_intent", _ask)
    with pytest.raises(_Stop):
        asyncio.run(file_ops.handle_file_task({"goal": "find that one"}, ""))
    assert prompts and "where is the cost set" in prompts[0]
    assert MARK not in prompts[0]


def test_reflection_does_not_read_the_reply():
    from assistant import reflection

    class _Mem:
        @staticmethod
        def get_recent(n=10, session_id=""):
            return _turns()

    text = reflection._gather_reflection_context(_Mem)
    assert "where is the cost set" in text and MARK not in text


def test_the_offer_composer_does_not_read_the_reply(repo, monkeypatch):
    from assistant import proactive
    import assistant.storage.db as db_mod

    _, db = repo
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    turns = proactive._load_recent_turns(None)
    assert turns and any(t["user_input"] == "where is the cost set" for t in turns)
    assert all(MARK not in (t["response"] or "") for t in turns)


def test_the_classifier_never_sees_a_kept_out_exchange(monkeypatch):
    from assistant import config, intent
    from datetime import datetime
    monkeypatch.setattr(config, "INTENT_CONTEXT_ENABLED", True)
    t = dict(_turns()[0], intent="small_talk", timestamp=datetime.now().isoformat())
    assert intent.pick_last_exchange(t, "yes") is None
    t["security_skip"] = 0
    assert intent.pick_last_exchange(t, "yes") is not None


# ─── the enumeration ─────────────────────────────────────────────────────────

#: Every file that reads recent conversation turns, and why it is safe.
_READERS = {
    "assistant/main.py": "conversation messages, compression, shutdown snapshot",
    "assistant/storage/repos/memory.py": "for_models, build_recent_context, searches",
    "assistant/memory.py": "facade",
    "assistant/actions/file_ops.py": "for_models",
    "assistant/actions/memory_search.py": "repo searches, blanked there",
    "assistant/actions/planner/planner.py": "build_recent_context",
    "assistant/code_executor/orchestrator.py": "build_recent_context",
    "assistant/actions/simple.py": "checks security_skip",
    "assistant/reflection.py": "checks security_skip",
    "assistant/proactive.py": "for_models",
    "assistant/session.py": "_exclude_security_skips",
    "assistant/llm/prompts.py": "user words only",
    "assistant/personality.py": "timestamp only",
    "assistant/knowledge_graph.py": "provenance by id; kept-out turns are never ingested",
    "assistant/storage/db.py": "FTS triggers and migrations",
}

_READ = re.compile(r"get_recent\(|FROM conversations\b|build_recent_context\(|"
                   r"search_conversations\(|summarize_session\(")


def test_every_reader_of_recent_turns_is_accounted_for():
    found = set()
    walked = 0
    for path in (_ROOT / "assistant").rglob("*.py"):
        walked += 1
        if _READ.search(path.read_text(encoding="utf-8-sig")):
            found.add(path.relative_to(_ROOT).as_posix())
    assert walked > 100 and found, "walked nothing"
    assert found == set(_READERS), (
        f"new: {sorted(found - set(_READERS))}, gone: {sorted(set(_READERS) - found)} "
        f"-- a reader of recent turns must honour security_skip before it is listed")


def test_main_skips_the_graph_for_a_kept_out_turn():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert "if replayed or _kept_out:" in src
