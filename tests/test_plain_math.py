"""Inline maths in a reply is shown and spoken as plain text.

Run with:  py -3.11 -m pytest tests/test_plain_math.py -v
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.core.speech_text import speakable  # noqa: E402
from assistant.io.overlay.markdown import blocks  # noqa: E402


def _shown(text):
    return " ".join(b.get("html", b.get("code", "")) for b in blocks(text))


@pytest.mark.parametrize("raw, plain", [
    ("It takes $O(1)$ time.", "It takes O(1) time."),
    (r"So $O(N)$, not $O(\log N)$.", "So O(N), not O(log N)."),
    ("There are $n$ items.", "There are n items."),
    ("That is $O(n^{2})$.", "That is O(n^2)."),
    (r"Here $a \times b = c$.", "Here a × b = c."),
])
def test_maths_loses_its_markup_when_spoken_and_shown(raw, plain):
    assert speakable(raw) == plain
    assert plain in _shown(raw)


@pytest.mark.parametrize("text", [
    "It costs $5 and $10.",
    "A range of $5-$10 today.",
    "Pay $100 (about 8000 rupees) or $90.",
    "Set $HOME and $PATH first.",
])
def test_money_and_variables_are_left_alone(text):
    assert speakable(text) == text
    assert text in _shown(text)


def test_code_is_left_alone():
    assert "$(date)$" in _shown("Run `echo $(date)$` now.")
    assert "x = '$y$'" in _shown("```\nx = '$y$'\n```").replace("&#x27;", "'")
