"""Does this text look like a recovery phrase?

Prompt state cannot answer that: a phrase typed late, under another identity,
or with no question open is still the key to every backup. So the shape of the
text is checked too, and registered into `core/sensitive_input` -- which may
not import upward to find out for itself.

Two rules, by whether a question asking for a secret is open:

- **Asked for** (`sensitive_input.any_armed()`): at least `_MIN_WORDS`
  wordlist words within any `_WINDOW` consecutive words, so a phrase with two
  words mistyped still qualifies. The open question masks its owner's answer
  anyway; this also catches the phrase sent by someone else meanwhile, and
  tells a mistyped phrase apart from a request to cancel.
- **Not asked for:** exactly `_PHRASE_LENGTHS` words, every one on the
  wordlist. Lists of ordinary words ("milk eggs bread ...") are full of
  wordlist words, so anything looser would swallow them. The cost: a phrase
  with a typo, sent with no question open, is treated as ordinary text.
"""
import re

from mnemonic import Mnemonic

from ...core import sensitive_input

_WORDS = frozenset(Mnemonic("english").wordlist)
_WINDOW = 12
_MIN_WORDS = 10
_PHRASE_LENGTHS = (12, 24)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())


def _near_phrase(words: list[str]) -> bool:
    hits = [word in _WORDS for word in words]
    return any(sum(hits[start:start + _WINDOW]) >= _MIN_WORDS
               for start in range(max(1, len(hits) - _WINDOW + 1)))


def _exact_phrase(words: list[str]) -> bool:
    return len(words) in _PHRASE_LENGTHS and all(word in _WORDS for word in words)


def looks_like_recovery_phrase(text: str) -> bool:
    if not isinstance(text, str):
        return False
    words = _words(text)
    if sensitive_input.any_armed():
        return _near_phrase(words)
    return _exact_phrase(words)


sensitive_input.register_detector(looks_like_recovery_phrase)
