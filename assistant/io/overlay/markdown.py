"""A reply's markdown, as blocks the notch can draw.

The notch shows rich text only for what this module built: the parser has raw
HTML off, so everything the reply says is escaped; no `<img>` is ever emitted,
so drawing fetches nothing; and only web addresses become links.
"""
from functools import lru_cache
from html import escape
import re

from markdown_it import MarkdownIt
from markdown_it.token import Token

from ...core.speech_text import plain_math

_LINK_COLOUR = "#00D5E8"
_URL = re.compile(r"https?://[^\s<>()\[\]\"']*[^\s<>()\[\]\"'.,;:!?]", re.I)
_CONTAINERS = ("bullet_list_open", "ordered_list_open", "blockquote_open")


def web_link(url: str) -> bool:
    """The only addresses that may be clicked or opened."""
    return url.lower().startswith(("http://", "https://"))


def _anchor(url: str, label_html: str) -> str:
    return (f'<a href="{escape(url)}" style="color:{_LINK_COLOUR}">'
            f"{label_html}</a>")


def _link_open(self, tokens, i, options, env):
    url = str(tokens[i].attrGet("href") or "")
    env.setdefault("links", []).append(web_link(url))
    return (f'<a href="{escape(url)}" style="color:{_LINK_COLOUR}">'
            if env["links"][-1] else "")


def _link_close(self, tokens, i, options, env):
    return "</a>" if env["links"].pop() else ""


def _image(self, tokens, i, options, env):
    url = str(tokens[i].attrGet("src") or "")
    label = escape(tokens[i].content or "image")
    if not web_link(url) or env.get("links"):
        return label
    return _anchor(url, label)


def _text(self, tokens, i, options, env):
    text = plain_math(tokens[i].content)
    if env.get("links"):
        return escape(text)
    out, at = [], 0
    for found in _URL.finditer(text):
        out.append(escape(text[at:found.start()]))
        out.append(_anchor(found.group(0), escape(found.group(0))))
        at = found.end()
    out.append(escape(text[at:]))
    return "".join(out)


def _paragraph_open(self, tokens, i, options, env):
    return "" if tokens[i].hidden else '<p style="margin-top:0; margin-bottom:8px">'


def _heading_open(self, tokens, i, options, env):
    return '<p style="margin-top:4px; margin-bottom:8px"><b>'


def _heading_close(self, tokens, i, options, env):
    return "</b></p>"


def _table_open(self, tokens, i, options, env):
    return ('<table border="1" cellspacing="0" cellpadding="4" '
            'style="margin-top:6px; margin-bottom:6px; border-color:#3F3F46">')


def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(
        ["table", "strikethrough"])
    for name, rule in (("link_open", _link_open), ("link_close", _link_close),
                       ("image", _image), ("text", _text),
                       ("paragraph_open", _paragraph_open),
                       ("heading_open", _heading_open),
                       ("heading_close", _heading_close),
                       ("table_open", _table_open)):
        md.add_render_rule(name, rule)
    return md


_MD = _parser()


def _closer(token: Token) -> Token:
    return Token(token.type.replace("_open", "_close"), token.tag, -1, block=True)


@lru_cache(maxsize=256)
def blocks(text: str) -> "tuple[dict, ...]":
    """`{"kind": "text", "html"}` and `{"kind": "code", "code", "lang"}`.

    Code is lifted out wherever it sits, so each block of it can be copied; a
    list it interrupted carries on afterwards.
    """
    out: list[dict] = []
    pending: list[Token] = []
    open_: list[list] = []          # [container token, items seen in it]

    def _flush() -> None:
        html = _MD.renderer.render(
            pending + [_closer(t) for t, _ in reversed(open_)], _MD.options, {})
        if re.sub(r"<[^>]*>", "", html).strip():
            out.append({"kind": "text", "html": html.strip()})

    for token in _MD.parse(text):
        if token.type in ("fence", "code_block"):
            _flush()
            out.append({"kind": "code", "code": token.content.rstrip("\n"),
                        "lang": (token.info or "").split(" ")[0]})
            pending = []
            for entry in open_:
                again = entry[0].copy()
                if again.type == "ordered_list_open":
                    start = int(again.attrGet("start") or 1) + entry[1]
                    again.attrs = {"start": start}
                pending.append(again)
            continue
        if token.type in _CONTAINERS:
            open_.append([token, 0])
        elif token.type.replace("_close", "_open") in _CONTAINERS and open_:
            open_.pop()
        elif token.type == "list_item_open" and open_:
            open_[-1][1] += 1
        pending.append(token)
    _flush()
    return tuple(out)
