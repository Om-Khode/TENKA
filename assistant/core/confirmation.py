"""
Reading the answer to "should I really do this?".

Pure stdlib. A confirmation is the whole utterance, never a fragment of one, and
any negation anywhere in it wins.
"""

import re

CONFIRM = "confirm"
CANCEL = "cancel"
UNCLEAR = "unclear"

_CONFIRM_PHRASES = frozenset({
    "confirm", "confirm it", "do it", "go ahead", "go ahead and do it", "proceed",
})
# Words that may surround a confirmation without changing it. A bare "yes" is
# deliberately not enough on its own.
_FILLER = frozenset({"yes", "yeah", "yep", "ok", "okay", "sure", "please", "now"})
_NEGATIONS = frozenset({
    "no", "nope", "nah", "not", "never", "cancel", "stop", "abort",
    "dont", "cant", "wont",
})


def parse_confirmation(text: str) -> str:
    """Return CONFIRM, CANCEL or UNCLEAR."""
    flat = (text or "").lower().replace("’", "").replace("'", "")
    words = re.findall(r"[a-z0-9]+", flat)
    if _NEGATIONS.intersection(words):
        return CANCEL
    if " ".join(w for w in words if w not in _FILLER) in _CONFIRM_PHRASES:
        return CONFIRM
    return UNCLEAR
