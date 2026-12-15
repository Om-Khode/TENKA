"""What only TENKA said is a guess about the user, not context for a model (KI-73).

A reply's passing mention of a "project" was stored from TENKA's own text, shown
back as the user's project on a later turn, and the model invented its details.

Run with:  py -3.11 -m pytest tests/test_kg_unconfirmed.py -v
"""
import pytest

from assistant import knowledge_graph as kg
from assistant.storage.db import _reset_for_testing, init_db
from assistant.storage.repos.knowledge_graph import KnowledgeGraphRepo


def _stub_embed_loader():
    def _load():
        class _Stub:
            def encode(self, text, normalize_embeddings=True):
                import numpy as np
                return np.zeros(384, dtype="float32")
        return _Stub()
    return _load


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _reset_for_testing()
    db = init_db(tmp_path / "kg.db")
    r = KnowledgeGraphRepo(db, embed_model_loader=_stub_embed_loader())
    monkeypatch.setattr(kg, "_repo", r)
    yield r
    db.close()
    _reset_for_testing()


def test_entity_only_tenka_said_is_not_context(repo):
    repo.upsert_entity("project", "Hamlet", source="tenka_resp")
    assert kg.build_kg_context("Who wrote Hamlet") is None


def test_entity_the_user_said_is_context(repo):
    """The other half: the filter must not hide what the user really told us."""
    repo.upsert_entity("project", "Hamlet", source="user_msg")
    block = kg.build_kg_context("Who wrote Hamlet")
    assert block and "Hamlet (project)" in block


def test_user_mentioning_it_confirms_it(repo):
    eid, _ = repo.upsert_entity("project", "Hamlet", source="tenka_resp")
    assert kg.build_kg_context("Who wrote Hamlet") is None
    again, created = repo.upsert_entity("project", "Hamlet", source="user_msg")
    assert again == eid and created is False
    assert "Hamlet (project)" in kg.build_kg_context("Who wrote Hamlet")


def test_tenka_mentioning_it_again_does_not_confirm_it(repo):
    repo.upsert_entity("project", "Hamlet", source="tenka_resp")
    repo.upsert_entity("project", "Hamlet", source="tenka_resp")
    assert kg.build_kg_context("Who wrote Hamlet") is None


def test_fact_only_tenka_said_is_left_out_until_confirmed(repo):
    eid, _ = repo.upsert_entity("person", "Priya", source="user_msg")
    repo.add_fact(eid, "lives_in", "Delhi", source="tenka_resp", confidence=0.7)
    block = kg.build_kg_context("Tell me about Priya")
    assert "Delhi" not in block
    repo.add_fact(eid, "lives_in", "Delhi", source="user_msg")
    assert "Delhi" in kg.build_kg_context("Tell me about Priya")


def test_neighbor_only_tenka_said_is_left_out(repo):
    priya, _ = repo.upsert_entity("person", "Priya", source="user_msg")
    ghost, _ = repo.upsert_entity("project", "Zephyr", source="tenka_resp")
    repo.add_relationship(priya, ghost, "works_on", source="tenka_resp")
    block = kg.build_kg_context("Tell me about Priya")
    assert "Zephyr" not in block


def test_multi_hop_formatter_also_hides_unconfirmed(repo):
    """expand_multi_hop formats through the same function, not build_kg_context."""
    eid, _ = repo.upsert_entity("project", "Hamlet", source="tenka_resp")
    assert kg._format_entity_block(repo.expand_entity_context(eid)) == ""
