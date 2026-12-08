"""The honesty filters, over a reply that has a layout to keep.

`identity` and `claims` rebuild the text they are given and trim it, which is
right for speech and would flatten a list or a code block. Here they see one
line of prose at a time, and never a line of code or of a table.
"""
from . import claims, identity
from .speech_text import unspoken_lines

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
    code = unspoken_lines(text)
    kept: list[str] = []
    dropped: "str | None" = None
    for i, line in enumerate(text.split("\n")):
        if i in code:
            kept.append(line)
            continue
        keep, fallback = _line(line, intent)
        if keep is not None:
            kept.append(keep)
        dropped = dropped or fallback
    result = "\n".join(kept)
    if dropped and not result.strip():
        return dropped
    return result
