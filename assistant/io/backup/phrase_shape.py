"""Does this text look like a recovery phrase?

Prompt state cannot answer that: a phrase typed late, under another identity,
or with no question open is still the key to every backup. So the shape of the
text is checked too, and registered into `core/sensitive_input` -- which may
not import upward to find out for itself.

The rule: at least `_MIN_WORDS` wordlist words within any `_WINDOW`
consecutive words. A 12-word phrase with two words mistyped still qualifies.
Ordinary sentences do not come close, because the wordlist leaves out the
small words ("the", "and", "to", "a") that every sentence is built from.
"""
import re

from mnemonic import Mnemonic

from ...core import sensitive_input

_WORDS = frozenset(Mnemonic("english").wordlist)
_WINDOW = 12
_MIN_WORDS = 10


def looks_like_recovery_phrase(text: str) -> bool:
    if not isinstance(text, str):
        return False
    hits = [word in _WORDS for word in re.findall(r"[a-z]+", text.lower())]
    return any(sum(hits[start:start + _WINDOW]) >= _MIN_WORDS
               for start in range(max(1, len(hits) - _WINDOW + 1)))


sensitive_input.register_detector(looks_like_recovery_phrase)
