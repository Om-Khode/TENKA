"""A destructive question is answered by a whole phrase, never by a fragment.

A refusal that happens to contain a confirming phrase must not run anything.
"""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from assistant.core.confirmation import CANCEL, CONFIRM, UNCLEAR, parse_confirmation


@pytest.mark.parametrize("text", [
    "confirm", "Confirm.", "yes confirm", "yes, do it", "do it", "go ahead",
    "Yes, go ahead!", "proceed", "yeah do it", "confirm please", "okay go ahead",
])
def test_plain_confirmations(text):
    assert parse_confirmation(text) == CONFIRM


@pytest.mark.parametrize("text", [
    "don't do it", "don’t do it", "dont do it", "no, don't proceed", "do not do it",
    "no go ahead and cancel", "cancel", "no", "nope", "never mind", "stop",
    "i can't confirm that, cancel", "don't go ahead",
])
def test_anything_negated_cancels(text):
    assert parse_confirmation(text) == CANCEL


@pytest.mark.parametrize("text", [
    "what will you do", "how do i do it", "can you confirm the file name",
    "i would not say that now", "know what", "",
])
def test_everything_else_is_unclear_or_cancel_but_never_confirm(text):
    assert parse_confirmation(text) != CONFIRM


def test_a_word_containing_no_is_not_a_refusal():
    assert parse_confirmation("what is that now") == UNCLEAR


@pytest.mark.parametrize("text", ["don't do it", "no, don't proceed", "do not do it"])
def test_refused_delete_does_not_delete(text):
    import assistant.actions as actions
    from assistant.actions.file_ops import handle_pending_destructive

    try:
        actions.pending_destructive.set({"op": "delete", "path": Path("C:/x.txt")})
        with patch("assistant.file_manager.delete_path") as delete:
            asyncio.run(handle_pending_destructive(text))
        delete.assert_not_called()
        assert actions.pending_destructive.payload is None
    finally:
        actions.pending_destructive.clear()
