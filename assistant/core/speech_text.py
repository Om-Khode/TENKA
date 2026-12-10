"""What of a written reply is worth saying aloud.

Pure text: no audio, no model. Code, tables, markup and web addresses are for
the eyes; a voice reading them out is noise.
"""
import re
from urllib.parse import urlsplit

from markdown_it import MarkdownIt

# What is code or a table is decided by the same parser that draws the reply, so
# what is skipped here is exactly what is shown as such. Block level only.
_BLOCKS = MarkdownIt("commonmark").enable("table").disable(["inline", "text_join"],
                                                           ignoreInvalid=True)
_LINK = re.compile(
    r'!?\[([^\[\]\n]{0,500})\]\((?:[^()\s]|\([^()\s]{0,500}\)){0,2000}'
    r'(?:[ \t]+"[^"\n]{0,500}")?\)')
_URL = re.compile(r"\bhttps?://[^\s<>()\[\]]+", re.I)
# Inline maths between dollar signs. A closing sign followed by a letter or
# digit is a price or a variable name, not the end of an expression.
_MATH = re.compile(
    r"(?<![\\$\w])\$(?=[^\s$])([^$\n]{1,80}?)(?<=[^\s$])\$(?![$\w])")
_SYMBOLS = {"times": "×", "cdot": "·", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥"}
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


def _expression(match: "re.Match") -> str:
    body = match.group(1)
    if not (len(body) == 1 and body.isalpha()) and not re.search(r"[\\^_=(]", body):
        return match.group(0)
    body = re.sub(r"\\([A-Za-z]+)",
                  lambda m: _SYMBOLS.get(m.group(1), m.group(1)), body)
    return body.replace("{", "").replace("}", "")


def plain_math(text: str) -> str:
    """`$O(\\log n)$` as `O(log n)`. Nothing here can draw typeset maths."""
    return _MATH.sub(_expression, text)


def unspoken_lines(text: str) -> "set[int]":
    """Line numbers belonging to code blocks and tables."""
    out: set[int] = set()
    for token in _BLOCKS.parse(text):
        if token.type in ("fence", "code_block", "table_open") and token.map:
            out.update(range(*token.map))
    return out


def speakable(text: str) -> str:
    """`text` as it should sound."""
    skip = unspoken_lines(text)
    if skip:
        text = "\n".join(line for i, line in enumerate(text.split("\n"))
                         if i not in skip)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(_host, text)
    text = re.sub(r"^[ \t]*#{1,6}[ \t]+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*(?:>[ \t]?)+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*[-*+][ \t]+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*(?:[-*_][ \t]*){3,}$", "", text, flags=re.M)
    text = re.sub(r"\*\*(?=\S)([^\n]+?)(?<=\S)\*\*", r"\1", text)
    text = re.sub(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])", r"\1", text)
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    # Before the backticks go, so inline code can still be told apart.
    text = "".join(part if part.startswith("`") else plain_math(part)
                   for part in re.split(r"(`+[^`\n]*`+)", text))
    text = re.sub(r"`+([^`\n]*)`+", r"\1", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


_STRUCTURE = re.compile(r"^[ \t]*(?:[-*+][ \t]|\d+[.)][ \t]|#{1,6}[ \t]|>)")


def _opening(lines: "list[str]") -> str:
    found: list[str] = []
    for line in lines:
        if not found and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if not line.strip() or _STRUCTURE.match(line):
            break
        found.append(line)
    return "\n".join(found)


def spoken_lead(text: str, limit: int = 300) -> str:
    """All of a short plain answer; otherwise how it starts, and where to look."""
    skip = unspoken_lines(text)
    whole = speakable(text)
    if not skip and len(whole) <= limit:
        return whole
    # Only the opening paragraph: it sums the answer up, and what follows (lists,
    # code, detail) is for reading.
    lines = text.split("\n")
    before = _opening(lines[:min(skip)] if skip else lines)
    lead = ""
    for sentence in re.split(r"(?<=[.!?:])\s+", speakable(before)):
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
