"""What of a written reply is worth saying aloud.

Pure text: no audio, no model. Code, tables, markup and web addresses are for
the eyes; a voice reading them out is noise.
"""
import re
from urllib.parse import urlsplit

# A fence runs to its closing line, or to the end if it never closes.
FENCE = re.compile(r"^[ \t]*(```|~~~)[^\n]*(?:\n.*?)??(?:^[ \t]*\1[ \t]*$|\Z)",
                   re.M | re.S)
_TABLE = re.compile(r"^[ \t]*\|.*$", re.M)
_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)\s]*)[^)]*\)")
_URL = re.compile(r"\bhttps?://[^\s<>()\[\]]+", re.I)
_REST = "The rest is on screen."
_ONLY = "It's on screen."


def _host(match: "re.Match") -> str:
    url = match.group(0)
    tail = url[len(url.rstrip(".,;:!?")):]
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    return (host[4:] if host.startswith("www.") else host or "a link") + tail


def speakable(text: str) -> str:
    """`text` as it should sound."""
    text = FENCE.sub("", text)
    text = _TABLE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(_host, text)
    text = re.sub(r"^[ \t]*#{1,6}[ \t]+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*(?:>[ \t]?)+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*[-*+][ \t]+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*(?:[-*_][ \t]*){3,}$", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*|__(?=\S)(.+?)(?<=\S)__",
                  lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])", r"\1", text)
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    text = re.sub(r"`+([^`\n]*)`+", r"\1", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


def spoken_lead(text: str, limit: int = 300) -> str:
    """All of a short plain answer; otherwise how it starts, and where to look."""
    left_out = bool(FENCE.search(text) or _TABLE.search(text))
    whole = speakable(text)
    if not left_out and len(whole) <= limit:
        return whole
    # What comes before the code introduces it; what follows assumes it was seen.
    start = len(text)
    for pattern in (FENCE, _TABLE):
        found = pattern.search(text)
        if found:
            start = min(start, found.start())
    lead = ""
    for sentence in re.split(r"(?<=[.!?:])\s+", speakable(text[:start])):
        if lead and len(lead) + len(sentence) >= limit:
            break
        lead = f"{lead} {sentence}".strip()
    if not lead:
        return _ONLY
    if len(lead) > limit:
        lead = lead[:limit].rsplit(" ", 1)[0]
    lead = lead.rstrip(":")
    if lead[-1] not in ".!?":
        lead += "."
    return f"{lead} {_REST}"
