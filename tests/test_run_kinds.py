"""Which of the three kinds of run a task gets: folders or internet, never both."""

import pytest

from assistant.code_executor import run_kinds
from assistant.code_executor.run_kinds import LOCAL, MESSAGING, ONLINE, Refused, choose_kind


def choose(**given):
    facts = dict(needs_files=False, needs_internet=False, oauth_service=None,
                 messaging_service=None, private_context=False)
    return choose_kind(**{**facts, **given})


@pytest.mark.parametrize("given, kind", [
    ({}, LOCAL),
    ({"needs_files": True}, LOCAL),
    ({"needs_files": True, "private_context": True}, LOCAL),
    ({"needs_internet": True}, ONLINE),
    ({"oauth_service": "someservice"}, ONLINE),
    ({"messaging_service": "someservice"}, MESSAGING),
    ({"messaging_service": "someservice", "needs_internet": True}, MESSAGING),
    ({"messaging_service": "someservice", "needs_files": True}, MESSAGING),
    ({"messaging_service": "someservice", "private_context": True}, MESSAGING),
], ids=["nothing_asked", "files", "files_with_private_data", "internet", "oauth",
        "messaging", "messaging_not_online", "messaging_not_local", "messaging_private"])
def test_choose_kind_table(given, kind):
    assert choose(**given) == kind


@pytest.mark.parametrize("given", [
    {"needs_files": True, "needs_internet": True},
    {"needs_files": True, "oauth_service": "someservice"},
    {"needs_internet": True, "private_context": True},
    {"oauth_service": "someservice", "private_context": True},
], ids=["files_and_internet", "files_and_oauth", "private_to_internet", "private_to_oauth"])
def test_choose_kind_refuses(given):
    with pytest.raises(Refused) as refused:
        choose(**given)
    # It gets spoken aloud.
    assert 0 < len(str(refused.value)) < 120


def test_the_three_kinds_are_distinct():
    assert len({run_kinds.LOCAL, run_kinds.ONLINE, run_kinds.MESSAGING}) == 3
