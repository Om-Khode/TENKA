"""One connection, many threads: a multi-step write lands whole or not at all."""

import threading

import pytest

from assistant.storage.db import Database
from assistant.storage.repos.knowledge_graph import KnowledgeGraphRepo


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    database.execute("CREATE TABLE t (v TEXT)")
    database.commit()
    yield database
    database.close()


def _values(db):
    return sorted(r["v"] for r in db.fetchall("SELECT v FROM t"))


def _add(db, value):
    db.execute("INSERT INTO t (v) VALUES (?)", (value,))
    db.commit()


# ─── transaction() ───────────────────────────────────────────────────────────

def test_a_failed_transaction_leaves_nothing_behind(db):
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute("INSERT INTO t (v) VALUES ('half')")
            raise RuntimeError("boom")
    _add(db, "later")
    assert _values(db) == ["later"]


def test_commit_inside_a_transaction_does_not_end_it(db):
    with pytest.raises(RuntimeError):
        with db.transaction():
            _add(db, "half")
            raise RuntimeError("boom")
    assert _values(db) == []


def test_a_good_transaction_is_saved(db):
    with db.transaction():
        db.execute("INSERT INTO t (v) VALUES ('a')")
        db.execute("INSERT INTO t (v) VALUES ('b')")
    assert _values(db) == ["a", "b"]


def test_a_rollback_does_not_undo_a_write_made_before_it(db):
    db.execute("INSERT INTO t (v) VALUES ('earlier')")  # not yet committed
    with pytest.raises(RuntimeError):
        with db.transaction():
            raise RuntimeError("boom")
    assert _values(db) == ["earlier"]


def test_another_thread_waits_for_an_open_transaction(db):
    inside = threading.Event()
    done = threading.Event()

    def other():
        inside.wait(5)
        _add(db, "other")
        done.set()

    worker = threading.Thread(target=other, daemon=True)
    worker.start()

    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute("INSERT INTO t (v) VALUES ('mine')")
            inside.set()
            assert not done.wait(0.3), "another thread wrote into an open transaction"
            raise RuntimeError("boom")

    worker.join(5)
    assert done.is_set()
    assert _values(db) == ["other"]


# ─── deleting a knowledge entity ─────────────────────────────────────────────

@pytest.fixture
def graph(db):
    return KnowledgeGraphRepo(db, embed_model_loader=lambda: None)


def _count(db, table):
    return db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")["n"]


def _entity_with_everything(graph):
    entity_id, _ = graph.upsert_entity("person", "Sam", source="user")
    graph.add_fact(entity_id, "likes", "tea", source="user")
    graph.add_commitment(entity_id, "call back", source="user")
    return entity_id


def test_an_entity_with_a_commitment_can_be_deleted(db, graph):
    entity_id = _entity_with_everything(graph)
    assert graph.delete_entity(entity_id) is True
    assert graph.get_entity(entity_id) is None
    assert _count(db, "kg_facts") == 0
    assert _count(db, "kg_commitments") == 0


def test_a_delete_that_fails_removes_nothing(db, graph):
    entity_id = _entity_with_everything(graph)
    db.execute(
        "CREATE TRIGGER refuse BEFORE DELETE ON kg_entities "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    db.commit()

    with pytest.raises(Exception, match="refused"):
        graph.delete_entity(entity_id)
    db.commit()  # the next unrelated save must not persist half a delete

    assert graph.get_entity(entity_id) is not None
    assert _count(db, "kg_facts") == 1
    assert _count(db, "kg_commitments") == 1
