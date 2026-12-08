"""A typed turn: write the answer on screen, then say how it begins."""
import logging
import re
import uuid
from typing import AsyncGenerator

from ...core.speech_text import spoken_lead
from ...core.written import filter_written
from . import playback, tts

logger = logging.getLogger("written")

# Where it is safe to show up to: the end of a line or a sentence, so a word
# (or a secret the mask must see whole) is never shown in halves.
_BOUNDARY = re.compile(r"\n|[.!?]\s")


async def write_reply(token_stream: AsyncGenerator[str, None], bridge=None,
                      emotion: str = "neutral", intent: str = "") -> "tuple[bool, str]":
    from ..ui_bus import ui_bus

    reply_id = uuid.uuid4().hex
    since = playback.since_now()
    raw, shown = "", 0
    try:
        async for token in token_stream:
            if playback.mark() != since:
                break
            raw += token
            ends = [m.end() for m in _BOUNDARY.finditer(raw, shown)]
            if ends:
                shown = ends[-1]
                ui_bus.reply(filter_written(raw[:shown], intent), reply_id,
                             final=False)
    except Exception as e:
        logger.warning("[written] stream failed: %s", type(e).__name__)

    text = filter_written(raw, intent).strip()
    if not text:
        return False, ""
    ui_bus.reply(text, reply_id, final=True)
    await tts.speak(spoken_lead(text), bridge, emotion=emotion, publish=False)
    return True, text
