"""The honesty filters, over a reply that has a layout to keep.

`identity` and `claims` rebuild the text they are given and trim it, which is
right for speech and would flatten a list or a code block. Here they see one
line of prose at a time, and never the inside of a code fence.
"""
from . import claims, identity
from .speech_text import FENCE

_FALLBACKS = (identity._FALLBACK, claims._FALLBACK)


def _line(line: str, intent: str) -> "tuple[str | None, str | None]":
    """(the line to keep, the fallback that replaced it)."""
    body = line.lstrip()
    if not body:
        return line, None
    cleaned = claims.strip_effect_claims(identity.strip_self_description(body), intent)
    if cleaned == body:
        return line, None
    if cleaned in _FALLBACKS:
        return None, cleaned
    return line[: len(line) - len(body)] + cleaned, None


def filter_written(text: str, intent: str = "") -> str:
    out: list[str] = []
    dropped: "str | None" = None

    def _prose(chunk: str) -> None:
        nonlocal dropped
        kept = []
        for line in chunk.split("\n"):
            keep, fallback = _line(line, intent)
            if keep is not None:
                kept.append(keep)
            dropped = dropped or fallback
        out.append("\n".join(kept))

    at = 0
    for block in FENCE.finditer(text):
        _prose(text[at:block.start()])
        out.append(block.group(0))
        at = block.end()
    _prose(text[at:])
    result = "".join(out)
    if dropped and not result.strip():
        return dropped
    return result
