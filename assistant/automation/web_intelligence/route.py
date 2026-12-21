"""Questions about the watched tab, recognised without the classifier.

The classifier does not know that a tab is being watched, so "why does the cost
go up on this page?" reads to it as a web search, or as a page to fetch. Here
the sentence's shape and the add-on's own answer decide, and no model is asked.

Narrow on purpose. A sentence is taken only when it asks why, how or where
something is worked out, points at what is in front of the person or names the
feature, is one request, and the add-on answers. Everything else goes to the
classifier as before. Taking a sentence grants nothing: the intent still passes
the same gates as any other.

**Only for the person at this machine.** Whether a sentence is taken says
whether a watch is running, or a record of what was sent is held. A paired
device must not learn either, so for a turn from anywhere else nothing is
taken and nothing is asked: the sentence goes where it would without this file.
"""

from __future__ import annotations

import logging
import re

from . import sent, session

logger = logging.getLogger(__name__)

MAX_QUESTION = 300

_FEATURE = r"web\s+intel+[a-z]*"

_ASKS_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|so|and|but|please|tenka)\b[,\s]*)*"
    rf"(?:(?:use|using|with)\s+{_FEATURE}[,:\s]+)?"
    r"(?:why\b"
    r"|how\s+(?:is|are|does)\b"
    r"|where\b.*\b(?:calculated|computed|decided|set|defined|stored|checked"
    r"|handled|loaded|coming\s+from|come\s+from)\b)",
    re.IGNORECASE,
)
_HERE_RE = re.compile(
    r"\bthis\s+(?:page|site|website|web\s?app|tab|game)\b", re.IGNORECASE)
# Words that can only mean the browser: with nothing watched they are still
# ours, so the reply says so instead of the classifier guessing a search.
_BROWSER_RE = re.compile(
    r"\bthis\s+(?:page|site|website|web\s?app|tab)\b", re.IGNORECASE)
_NAMED_RE = re.compile(rf"\b{_FEATURE}\b", re.IGNORECASE)
_SECOND_REQUEST_RE = re.compile(
    r";|\b(?:and\s+then|after\s+that"
    r"|then\s+(?:open|close|tell|send|save|set|search|play|click))\b",
    re.IGNORECASE,
)
_FORGET_SENT_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|please|tenka)\b[,\s]*)*(?:forget|drop)\s+"
    r"(?:what|everything)\s+you\s+(?:just\s+)?sent"
    r"(?:\s+to\s+(?:the\s+)?(?:model|ai))?(?:\s+please)?[\s.!]*$",
    re.IGNORECASE,
)


def forgets_sent(text: object, *, at_this_machine: bool) -> bool:
    """"Forget what you sent", while a record of what was sent is held, said
    at this machine. The memory rules read it as a fact to delete; with
    nothing held, or from elsewhere, they may."""
    if at_this_machine is not True:
        return False
    return (isinstance(text, str) and bool(_FORGET_SENT_RE.match(text))
            and sent.current() is not None)


def asks(text: object) -> bool:
    """Is this a why, how or where-is-it-worked-out question?"""
    return isinstance(text, str) and bool(_ASKS_RE.search(text))


async def claims(text: object, *, at_this_machine: bool) -> bool:
    """Should this sentence go to `web_intelligence` as a question? Never for
    a turn that is not at this machine, and then the add-on is not asked."""
    if at_this_machine is not True:
        return False
    if not asks(text) or len(text) > MAX_QUESTION or "\n" in text:
        return False
    named = bool(_NAMED_RE.search(text))
    if not (named or _HERE_RE.search(text)):
        return False
    if _SECOND_REQUEST_RE.search(text):
        return False
    try:
        watch = await session.watch_state()
    except Exception as e:  # no add-on, no answer: the classifier's turn
        logger.info(f"[WEBINTEL] not routed here: {type(e).__name__}")
        return False
    # "This game" may be a desktop one; a page or a name is ours regardless,
    # and the reply says when nothing is watched.
    if (watch["state"] == "idle" and not named
            and not _BROWSER_RE.search(text)):
        logger.info("[WEBINTEL] not routed here: nothing is watched")
        return False
    logger.info("[WEBINTEL] a question about the watched tab; no classifier call")
    return True
