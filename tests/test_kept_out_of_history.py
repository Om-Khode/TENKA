"""Two markers on a conversation row, and what each means to a later prompt.

`security_skip` (schema V20, KI-28): a turn a control refused or skipped. Its
meaning is exactly what it was before Web Intelligence: the session summary
leaves it out (`session._exclude_security_skips`), the classifier and the
reminder parser ignore it, and every other reader reads it as an ordinary
turn. This file pins that nothing here changed that.

`page_derived` (schema V26): a turn whose reply carries text a web page wrote
(`core.private_output.keep_out_of_history`). Dropped WHOLE -- question and
reply -- from every model prompt, summary, memory search and index, through
one SQL condition, `storage.repos.memory.MODEL_VISIBLE`. Only a display of the
person's own transcript asks for it back (`include_page_derived=True`).

CLAUDE.md rule 10: the marker is only as good as the readers that honour it.

| Reader | Feeds | How a page-derived turn is dropped |
| --- | --- | --- |
| `MemoryRepo.get_recent` (default) | everything below that calls it | `MODEL_VISIBLE` |
| `main._build_conversation_messages` (+ compression) | chat model | `get_recent` |
| `MemoryRepo.build_recent_context` | planner, code generation | `get_recent` |
| `actions/file_ops` context hint | file-operation parser | `get_recent` |
| `reflection._gather_reflection_context` | personality reflection | `get_recent` |
| `intent.pick_last_exchange` via `main` | classifier | `get_recent` |
| `actions/simple._previous_reply` | reminder parsing | `get_recent` |
| `llm/prompts._get_recent_memory` | personality prompt | `get_recent` |
| `personality.check_absence` | nothing (timestamp) | `get_recent` |
| `search_conversations`, `hybrid_search_conversations` | `memory_query` | `MODEL_VISIBLE` on every fetch |
| `summarize_session` | (no caller today) | `MODEL_VISIBLE` |
| FAISS conversation index | semantic search | never embedded; start-up sync filters |
| FTS index | keyword search | rows filtered at fetch |
| `proactive._load_recent_turns` | offer composer | `page_derived = 0` |
| `session.recover_crashed_session`, `main` shutdown snapshot | next-session summary | `page_derived = 0` |
| `knowledge_graph` provenance | (no caller) | `page_derived = 0`; KG ingest skipped |
| `list_conversation_sessions` | Studio's session list | display only |
| Studio `conversation()` | the person's transcript | display only, `include_page_derived=True` |

Run with:  py -3.11 -m pytest tests/test_kept_out_of_history.py -v
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import re
import sqlite3
import sys
import warnings

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.storage.repos.memory import MODEL_VISIBLE  # noqa: E402

PAGE_Q = "where is the upgrade cost set"
PAGE_A = "ZQXPAGEREPLY doubles each level"
REFUSED_Q = "delete the downloads folder"
REFUSED_A = "ZQXREFUSEDREPLY that needs the PC"
PLAIN_Q = "thanks"
PLAIN_A = "Any time."


def _rows():
    """(user_input, intent, response, security_skip, page_derived)"""
    return [
        (REFUSED_Q, "file_task", REFUSED_A, 1, 0),
        (PAGE_Q, "web_intelligence", PAGE_A, 0, 1),
        (PLAIN_Q, "small_talk", PLAIN_A, 0, 0),
    ]


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A real database file, every migration run, and the facade bound to it."""
    from assistant import memory
    from assistant.storage.db import Database
    from assistant.storage.repos.memory import MemoryRepo
    db = Database(tmp_path / "m.db")
    for i, (q, intent, a, skip, page) in enumerate(_rows()):
        db.execute(
            "INSERT INTO conversations (timestamp, user_input, intent, response, "
            "session_id, security_skip, page_derived) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"2026-12-18T10:0{i}:00", q, intent, a, "s1", skip, page))
    db.commit()
    r = MemoryRepo(db, tmp_path)
    monkeypatch.setattr(memory, "_get_repo", lambda: r)
    try:
        yield r, db
    finally:
        db._conn.close()


def _no_page(text: str):
    assert PAGE_Q not in text and "ZQXPAGEREPLY" not in text, text


def _refused_as_before(text: str):
    assert REFUSED_Q in text and "ZQXREFUSEDREPLY" in text, text


# ─── the schema ──────────────────────────────────────────────────────────────

def test_a_v25_database_gains_the_column_and_keeps_its_rows(tmp_path):
    """Real file, real migration: a database left at V25 reopens at V26 and
    every row it already had reads as an ordinary turn."""
    from assistant.storage.db import Database
    path = tmp_path / "old.db"
    db = Database(path)
    db.execute("INSERT INTO conversations (timestamp, user_input, intent, response, "
               "session_id) VALUES ('t', 'hello', 'small_talk', 'hi', 's')")
    db.execute("ALTER TABLE conversations DROP COLUMN page_derived")
    db._set_version(25)
    db.commit()
    db._conn.close()

    db = Database(path)
    try:
        assert db._get_version() == 26
        row = db.fetchone("SELECT user_input, page_derived FROM conversations")
        assert row["user_input"] == "hello" and row["page_derived"] == 0
    finally:
        db._conn.close()


def test_save_turn_writes_the_marker_and_never_embeds_a_page_turn(repo, monkeypatch):
    r, db = repo
    embedded: list = []
    monkeypatch.setattr(r, "_index_new_turn", lambda *a: embedded.append(a[0]))
    page_id = r.save_turn("q", "web_intelligence", "a", "s2", page_derived=True)
    plain_id = r.save_turn("q", "small_talk", "a", "s2")
    marks = {row["id"]: (row["page_derived"], row["security_skip"])
             for row in db.fetchall("SELECT * FROM conversations")}
    assert marks[page_id] == (1, 0) and marks[plain_id] == (0, 0)
    assert embedded == [plain_id]


# ─── a page-derived turn reaches no model ────────────────────────────────────

def test_get_recent_leaves_it_out_unless_a_display_asks(repo):
    r, _ = repo
    assert [t["user_input"] for t in r.get_recent(10)] == [REFUSED_Q, PLAIN_Q]
    assert [t["user_input"] for t in r.get_recent(10, session_id="s1")] == [
        REFUSED_Q, PLAIN_Q]
    shown = r.get_recent(10, session_id="s1", include_page_derived=True)
    assert [t["user_input"] for t in shown] == [REFUSED_Q, PAGE_Q, PLAIN_Q]
    # Only exactly True asks.
    assert len(r.get_recent(10, include_page_derived=1)) == 2


def test_build_recent_context(repo):
    r, _ = repo
    text = r.build_recent_context()
    _no_page(text)
    _refused_as_before(text)


def test_conversation_searches(repo, monkeypatch):
    r, _ = repo
    for query in ("upgrade", "ZQXPAGEREPLY", "doubles"):
        for results in (r.search_conversations(query), r.hybrid_search_conversations(query)):
            _no_page(repr(results))
    # The FTS index holds the row; the fetch is what drops it.
    assert r._search_conversations_fts("upgrade"), "FTS found nothing to drop"
    # And with no index answering, the LIKE fallback.
    monkeypatch.setattr(r, "_search_conversations_fts", lambda q, limit=10: [])
    _no_page(repr(r.hybrid_search_conversations("upgrade")))
    _refused_as_before(repr(r.search_conversations("ZQXREFUSEDREPLY")))


def test_summarize_session(repo):
    r, _ = repo
    text = r.summarize_session("s1")
    _no_page(text)
    _refused_as_before(text)


def test_the_chat_messages_and_their_compression(repo, monkeypatch):
    from assistant import main as m
    import assistant.llm.contracts as contracts
    r, db = repo
    for i in range(14):
        db.execute("INSERT INTO conversations (timestamp, user_input, intent, response, "
                   "session_id) VALUES (?, ?, 'small_talk', 'ok', 's1')",
                   (f"2026-12-18T09:{i:02d}:00", f"filler {i}"))
    db.execute("UPDATE conversations SET timestamp = '2026-12-18T08:00:00' "
               "WHERE user_input IN (?, ?)", (PAGE_Q, REFUSED_Q))
    db.commit()
    seen: list = []

    async def _compress(turns):
        seen.append(turns)
        return "summary"

    monkeypatch.setattr(m, "_get_personality_switch_ts", lambda: None)
    monkeypatch.setattr(m, "_compression_cache", None)
    monkeypatch.setattr(contracts, "ask_for_context_compression", _compress)
    messages, _ = asyncio.run(m._build_conversation_messages())
    text = repr(messages) + repr(seen)
    assert seen, "compression never ran -- the test proves nothing"
    _no_page(text)
    _refused_as_before(text)


def test_the_file_parser(repo, monkeypatch):
    import assistant.llm.contracts as contracts
    from assistant.actions import file_ops
    r, db = repo
    prompts: list[str] = []

    class _Stop(Exception):
        pass

    async def _ask(prompt, **k):
        prompts.append(prompt)
        raise _Stop()

    monkeypatch.setattr(contracts, "ask_for_intent", _ask)
    # The page turn is the newest: the hint must reach past it, not show it.
    db.execute("UPDATE conversations SET id = 99 WHERE user_input = ?", (PAGE_Q,))
    db.commit()
    with pytest.raises(_Stop):
        asyncio.run(file_ops.handle_file_task({"goal": "find that one"}, ""))
    _no_page(prompts[0])


def test_the_file_parser_still_reads_a_refused_turn(repo, monkeypatch):
    import assistant.llm.contracts as contracts
    from assistant.actions import file_ops
    r, db = repo
    db.execute("DELETE FROM conversations WHERE user_input = ?", (PLAIN_Q,))
    db.commit()
    prompts: list[str] = []

    class _Stop(Exception):
        pass

    async def _ask(prompt, **k):
        prompts.append(prompt)
        raise _Stop()

    monkeypatch.setattr(contracts, "ask_for_intent", _ask)
    with pytest.raises(_Stop):
        asyncio.run(file_ops.handle_file_task({"goal": "find that one"}, ""))
    _refused_as_before(prompts[0])


def test_reflection(repo):
    from assistant import memory, reflection
    text = reflection._gather_reflection_context(memory)
    _no_page(text)
    _refused_as_before(text)


def test_the_offer_composer(repo, monkeypatch):
    from assistant import proactive
    import assistant.storage.db as db_mod
    _, db = repo
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    turns = proactive._load_recent_turns(None)
    _no_page(repr(turns))
    _refused_as_before(repr(turns))


def test_the_crash_recovery_summary(repo, monkeypatch):
    """A refused turn is left out here as it always was (KI-28); the page
    turn is left out too, and the plain one reaches the summarizer."""
    from assistant import session
    import assistant.llm.contracts as contracts
    _, db = repo
    seen: list = []

    class _Sessions:
        _db = db

        @staticmethod
        def get_unsummarized_session():
            return {"session_id": "s1"}

        @staticmethod
        def save_summary(*a, **k):
            pass

    async def _summary(turns):
        seen.append(turns)
        return {"task_summary": "x"}

    monkeypatch.setattr(session, "_get_repo", lambda: _Sessions)
    monkeypatch.setattr(contracts, "ask_for_session_summary", _summary)
    asyncio.run(session.recover_crashed_session())
    assert seen and PLAIN_Q in repr(seen), "summarised nothing"
    _no_page(repr(seen))
    assert REFUSED_Q not in repr(seen)


def _row_id(db, user_input):
    return db.fetchone("SELECT id FROM conversations WHERE user_input = ?",
                       (user_input,))["id"]


def test_the_graph_s_provenance_never_shows_a_page_turn(repo, monkeypatch):
    """By behaviour, not only by the text sweep: an entity learned from a page
    turn has no conversation to show; one from an ordinary turn has."""
    from assistant import knowledge_graph as kg
    _, db = repo

    class _Repo:
        _db = db

    monkeypatch.setattr(kg, "_get_repo", lambda: _Repo)
    ids = {}
    for name, q in (("from-page", PAGE_Q), ("from-chat", PLAIN_Q)):
        db.execute(
            "INSERT INTO kg_entities (type, canonical_name, display_name, source, "
            "created_at, updated_at, source_turn_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("thing", name, name, "chat", "t", "t", f"s1:{_row_id(db, q)}"))
        ids[name] = db.fetchone("SELECT id FROM kg_entities WHERE canonical_name = ?",
                                (name,))["id"]
    db.commit()
    page = kg.why_do_you_think_that(entity_id=ids["from-page"])
    plain = kg.why_do_you_think_that(entity_id=ids["from-chat"])
    assert plain and plain["conversation"]["user_input"] == PLAIN_Q, "control"
    assert page is not None and page["conversation"] is None
    _no_page(repr(page))


def test_the_shutdown_snapshot_never_reads_a_page_turn(repo):
    """By behaviour: what the shutdown snapshot hands the summarizer."""
    from assistant import main as m
    turns = m._snapshot_turns("s1")
    assert turns and PLAIN_Q in repr(turns), "control: read nothing"
    _no_page(repr(turns))
    # A refused turn is still read here; the summarizer leaves it out by its
    # own mark (KI-28), which this keeps.
    assert any(t["security_skip"] for t in turns)


def test_the_studio_transcript_shows_it_only_at_this_machine(repo):
    """The person's own transcript, read at this machine, still shows it; a
    read that does not say it is here leaves it out (the rest is
    `tests/test_web_intelligence_readiness.py`)."""
    from assistant.actions.studio_runtime import LiveChatRuntime
    rt = object.__new__(LiveChatRuntime)
    here = asyncio.run(rt.conversation("s1", at_this_machine=True))
    assert PAGE_Q in repr(here) and "ZQXPAGEREPLY" in repr(here)
    elsewhere = asyncio.run(rt.conversation("s1"))
    _no_page(repr(elsewhere))


# ─── the enumeration ─────────────────────────────────────────────────────────

#: Every file that reads conversation turns, and how. Reviewed.
_READERS = {
    "assistant/main.py": "get_recent; shutdown snapshot SQL filters",
    "assistant/storage/repos/memory.py": "MODEL_VISIBLE",
    "assistant/memory.py": "facade",
    "assistant/actions/file_ops.py": "get_recent",
    "assistant/actions/memory_search.py": "repo searches",
    "assistant/actions/planner/planner.py": "build_recent_context",
    "assistant/actions/studio_runtime.py": "display: include_page_derived only at this machine",
    "assistant/code_executor/orchestrator.py": "build_recent_context",
    "assistant/actions/simple.py": "get_recent",
    "assistant/reflection.py": "get_recent",
    "assistant/proactive.py": "SQL filters",
    "assistant/session.py": "SQL filters",
    "assistant/llm/prompts.py": "get_recent",
    "assistant/personality.py": "get_recent",
    "assistant/knowledge_graph.py": "SQL filters",
    "assistant/storage/db.py": "FTS triggers and migrations",
}

_READ = re.compile(r"get_recent\b|FROM conversations\b|build_recent_context\(|"
                   r"search_conversations\(|summarize_session\(|list_conversation_sessions")


def _sources():
    walked = 0
    for path in (_ROOT / "assistant").rglob("*.py"):
        walked += 1
        yield path.relative_to(_ROOT).as_posix(), path.read_text(encoding="utf-8-sig")
    assert walked > 100, "walked nothing"


def test_every_reader_of_conversations_is_accounted_for():
    found = {rel for rel, text in _sources() if _READ.search(text)}
    assert found, "walked nothing"
    assert found == set(_READERS), (
        f"new: {sorted(found - set(_READERS))}, gone: {sorted(set(_READERS) - found)}"
        f" -- a reader must drop page-derived turns before it is listed")


#: `FROM conversations` statements that may go without the filter, each a
#: reviewed decision: the schema itself. (The session list used to be the
#: second; it filters now, unless read at this machine.)
_UNFILTERED = {
    "assistant/storage/db.py": None,          # triggers, backfill, migrations
}


def test_every_conversations_query_filters_page_turns():
    """Every `FROM conversations` outside the reviewed exemptions carries the
    page condition within the statement."""
    statements = 0
    for rel, text in _sources():
        bare = 0
        for m in re.finditer(r"FROM conversations\b(?!_)", text):
            statements += 1
            window = text[m.start():m.start() + 260]
            if not any(k in window for k in (
                    "MODEL_VISIBLE", "page_derived = 0", "{visible}")):
                bare += 1
        if not bare:
            continue
        allowed = _UNFILTERED.get(rel, 0)
        if allowed is None:
            continue
        assert bare == allowed, f"{rel}: {bare} unfiltered conversation queries"
    assert statements > 8, "walked nothing"


_PASS_THROUGH = {"assistant/storage/repos/memory.py", "assistant/memory.py"}
_DISPLAY = "assistant/actions/studio_runtime.py"
#: Readers that take the flag, and how many positional arguments come before it.
_FLAG_TAKERS = {"get_recent": 2, "list_conversation_sessions": 1}


def _flag_violations(sources) -> list[str]:
    """Every way a file could ask for page turns back, outside the two that
    define and pass the argument through: only the Studio transcript may,
    and only with `here`, which it may only set to `at_this_machine is True`.

    Caught: the keyword with any other value or in any other file; the name
    as a string anywhere (`**{"include_page_derived": True}`, `getattr`);
    `**` or `*args` into a reader that takes it, where the value cannot be
    seen; the flag passed by position; a reader handed on as a value
    (`to_thread(memory.get_recent, ...)`, `partial`, `gr = ...get_recent`)
    or imported under another name, since its arguments are then out of
    sight; and, in the transcript, `here` or `at_this_machine` bound any
    other way (a tuple, a loop, a parameter, an import, a walrus)."""
    bad: list[str] = []
    for rel, text in sources:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(text)
        parents = {child: node for node in ast.walk(tree)
                   for child in ast.iter_child_nodes(node)}
        call_funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and node.value == "include_page_derived"
                    and rel not in _PASS_THROUGH):
                bad.append(f"{rel}:{node.lineno} names the flag as a string")
            # A reader referred to other than by calling it directly.
            ref = (node.attr if isinstance(node, ast.Attribute)
                   else node.id if isinstance(node, ast.Name) else None)
            if ref in _FLAG_TAKERS and id(node) not in call_funcs:
                bad.append(f"{rel}:{node.lineno} hands {ref} on as a value")
            if isinstance(node, ast.alias) and node.name.rsplit(".", 1)[-1] in _FLAG_TAKERS \
                    and node.asname and node.asname != node.name.rsplit(".", 1)[-1]:
                bad.append(f"{rel}: imports {node.name} as {node.asname}")
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in _FLAG_TAKERS:
                if any(kw.arg is None for kw in node.keywords):
                    bad.append(f"{rel}:{node.lineno} passes ** to {name}")
                if any(isinstance(a, ast.Starred) for a in node.args):
                    bad.append(f"{rel}:{node.lineno} passes *args to {name}")
                if len(node.args) > _FLAG_TAKERS[name]:
                    bad.append(f"{rel}:{node.lineno} passes the flag to {name} by position")
            for kw in node.keywords:
                if kw.arg != "include_page_derived":
                    continue
                value = ast.unparse(kw.value)
                if rel in _PASS_THROUGH and value == "include_page_derived":
                    continue
                if rel == _DISPLAY and value == "here":
                    continue
                bad.append(f"{rel}:{node.lineno} include_page_derived={value}")
        if rel != _DISPLAY:
            continue
        sets = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in ("here", "at_this_machine") \
                    and isinstance(node.ctx, (ast.Store, ast.Del)):
                parent = parents.get(node)
                ok = (node.id == "here" and isinstance(parent, ast.Assign)
                      and parent.targets == [node]
                      and ast.unparse(parent.value) == "at_this_machine is True")
                sets += ok
                if not ok:
                    bad.append(f"{rel}:{node.lineno} binds {node.id} another way")
            elif isinstance(node, ast.arg) and node.arg == "here":
                bad.append(f"{rel}:{node.lineno} has a parameter named here")
            elif isinstance(node, ast.alias) and (node.asname or node.name) in (
                    "here", "at_this_machine"):
                bad.append(f"{rel}: imports a name {node.asname or node.name}")
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and \
                    {"here", "at_this_machine"} & set(node.names):
                bad.append(f"{rel}:{node.lineno} declares here global")
        if "include_page_derived=here" in text and not sets:
            bad.append(f"{rel}: `here` is never set to `at_this_machine is True`")
    return bad


def test_only_a_display_asks_for_page_turns_back():
    sources = list(_sources())
    display = [t for r, t in sources if r == _DISPLAY]
    assert display and "include_page_derived=here" in display[0], "walked nothing"
    assert _flag_violations(sources) == []


@pytest.mark.parametrize("plant, rel", [
    ('memory.get_recent(5, "s", **{"include_page_derived": True})', "assistant/x.py"),
    ('memory.get_recent(5, "s", **opts)', "assistant/x.py"),
    ('memory.get_recent(5, "s", True)', "assistant/x.py"),
    ("memory.list_conversation_sessions(20, True)", "assistant/x.py"),
    ("memory.get_recent(5, include_page_derived=True)", "assistant/x.py"),
    ("memory.get_recent(5, include_page_derived=here)", "assistant/x.py"),
    ('getattr(m, "include_page_derived")', "assistant/x.py"),
    ("here = True\nmemory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("here = bool(at_this_machine)\nmemory.get_recent(5, include_page_derived=here)",
     _DISPLAY),
    ("here = at_this_machine is True\nmemory.get_recent(5, include_page_derived=True)",
     _DISPLAY),
    ('asyncio.to_thread(memory.get_recent, 5, "s", True)', "assistant/x.py"),
    ('functools.partial(memory.get_recent, include_page_derived=1)', "assistant/x.py"),
    ("gr = memory.get_recent\ngr(5, 's', True)", "assistant/x.py"),
    ("from .memory import get_recent as gr\ngr(5, 's', True)", "assistant/x.py"),
    ("memory.get_recent(*args)", "assistant/x.py"),
    ("memory.list_conversation_sessions(*[20, True])", "assistant/x.py"),
    ("here, x = True, 1\nmemory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("def f(here=True):\n    memory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("for here in (True,):\n    memory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("at_this_machine = True\nhere = at_this_machine is True\n"
     "memory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("if (here := True):\n    memory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("from x import here\nmemory.get_recent(5, include_page_derived=here)", _DISPLAY),
    ("memory.get_recent(5, include_page_derived=here)", _DISPLAY),
])
def test_the_flag_sweep_sees_a_planted_way_around(plant, rel):
    assert _flag_violations([(rel, plant)]), plant


def test_the_flag_sweep_passes_the_shape_it_allows():
    ok = ("async def conversation(self, cid, at_this_machine=False):\n"
          "    here = at_this_machine is True\n"
          "    return await asyncio.to_thread(\n"
          "        lambda: memory.get_recent(5, cid, include_page_derived=here))")
    assert _flag_violations([(_DISPLAY, ok)]) == []


def test_the_condition_is_the_column():
    assert MODEL_VISIBLE == "page_derived = 0"
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE conversations (page_derived INTEGER)")
    con.executemany("INSERT INTO conversations VALUES (?)", [(0,), (1,)])
    assert con.execute(f"SELECT COUNT(*) FROM conversations WHERE {MODEL_VISIBLE}"
                       ).fetchone()[0] == 1


def test_main_skips_the_graph_for_a_page_turn():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert "if replayed or _kept_out:" in src
