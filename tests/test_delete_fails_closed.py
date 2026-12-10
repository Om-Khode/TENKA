"""When what to delete is unclear, nothing is deleted."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from assistant.storage.db import Database, _reset_for_testing
from assistant.storage.repos.memory import MemoryRepo


@pytest.fixture
def repo(tmp_path):
    db = Database(tmp_path / "test.db")
    yield MemoryRepo(db, data_dir=tmp_path)
    _reset_for_testing()


def _keys(repo):
    return {r["key"] for r in repo._db.fetchall("SELECT key FROM facts")}


def _seed(repo, *keys):
    for key in keys:
        repo.save_fact(key, "v", source="user")


# ─── forget ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content", [
    "it", "that", "me", "this", "about it", "it.", "that one", "all that",
])
def test_forget_without_a_subject_deletes_nothing(content):
    from assistant.actions.memory_search import handle_forget_memory

    with patch("assistant.memory.delete_fact") as delete:
        reply = asyncio.run(handle_forget_memory({"content": content}, ""))
    delete.assert_not_called()
    assert reply != "Forgotten."


def test_forget_with_a_subject_still_forgets():
    from assistant.actions.memory_search import handle_forget_memory

    with patch("assistant.memory.delete_fact", return_value=1) as delete:
        reply = asyncio.run(handle_forget_memory({"content": "my favorite food"}, ""))
    delete.assert_called()
    assert reply == "Forgotten."


@pytest.mark.parametrize("content", [
    "my favorite city", "about my favorite city", "the favorite city", "favorite city",
])
def test_forget_finds_the_fact_behind_leading_words(repo, content):
    from assistant.actions.memory_search import handle_forget_memory

    _seed(repo, "favorite_city", "home_city")
    with patch("assistant.memory.delete_fact", side_effect=repo.delete_fact):
        reply = asyncio.run(handle_forget_memory({"content": content}, ""))
    assert reply == "Forgotten."
    assert _keys(repo) == {"home_city"}


def test_delete_fact_matches_whole_words_of_a_key(repo):
    _seed(repo, "favorite_city", "home_city", "writing_style", "capacity")
    assert repo.delete_fact("it") == 0
    assert repo.delete_fact("city") == 2
    assert _keys(repo) == {"writing_style", "capacity"}


def test_delete_fact_matches_a_run_of_words(repo):
    _seed(repo, "user_favorite_food", "user_favorite_color")
    assert repo.delete_fact("favorite food") == 1
    assert _keys(repo) == {"user_favorite_color"}


@pytest.mark.parametrize("pattern", ["", "%", "_", "   "])
def test_delete_fact_treats_wildcards_as_text(repo, pattern):
    _seed(repo, "home_city", "pet_name")
    assert repo.delete_fact(pattern) == 0
    assert len(_keys(repo)) == 2


# ─── cancel reminders ────────────────────────────────────────────────────────

@pytest.mark.parametrize("response", [
    "__LLM_UNAVAILABLE__",
    "not json",
    '{"keyword": null}',
    '{"scope": "specific", "keyword": null, "time_24": null}',
    '["all"]',
])
def test_unreadable_cancel_request_cancels_nothing(response):
    from assistant import reminders

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value=response)), \
         patch.object(reminders, "cancel_all_pending") as cancel_all:
        reply = asyncio.run(reminders.cancel_reminders("cancel the pills reminder"))
    cancel_all.assert_not_called()
    assert "which" in reply.lower()


@pytest.mark.parametrize("goal", [
    "cancel that reminder thing", "cancel the reminder", "cancel it",
    "call off the small one",
])
def test_the_model_cannot_decide_on_all_by_itself(goal):
    from assistant import reminders

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value='{"scope": "all"}')), \
         patch.object(reminders, "cancel_all_pending") as cancel_all:
        reply = asyncio.run(reminders.cancel_reminders(goal))
    cancel_all.assert_not_called()
    assert "which" in reply.lower()


@pytest.mark.parametrize("goal", [
    "Cancel every reminder", "cancel everything", "clear ALL my reminders",
])
def test_other_ways_of_saying_all(goal):
    from assistant import reminders

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value='{"scope": "all"}')), \
         patch.object(reminders, "cancel_all_pending", return_value=1) as cancel_all:
        asyncio.run(reminders.cancel_reminders(goal))
    cancel_all.assert_called_once()


def test_asking_for_all_still_cancels_all():
    from assistant import reminders

    with patch("assistant.llm.contracts.ask_for_intent",
               new=AsyncMock(return_value='{"scope": "all"}')), \
         patch.object(reminders, "cancel_all_pending", return_value=2) as cancel_all:
        reply = asyncio.run(reminders.cancel_reminders("cancel all reminders"))
    cancel_all.assert_called_once()
    assert "2" in reply
