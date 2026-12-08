"""Her replies drawn as markdown, without letting the text do anything.

Offscreen Qt; links and the clipboard go to fakes.

Run with:  py -3.11 -m pytest tests/test_notch_markdown.py -v
"""
import os
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

pytest.importorskip("PySide6")

from assistant.io.overlay.markdown import blocks
from test_notch_bridge import (  # noqa: F401  (fixtures)
    _item, app, bridge, ev, notch, pump)


def _html(text):
    return "".join(b.get("html", "") for b in blocks(text))


def test_the_usual_marks_are_drawn():
    html = _html("# Head\n**bold** *it* `x`\n\n- a\n- b\n\n| h |\n|---|\n| c |")
    for tag in ("<b>Head</b>", "<strong>bold</strong>", "<em>it</em>", "<code>x</code>",
                "<ul>", "<li>a</li>", "<table", "<td>c</td>"):
        assert tag in html, tag


@pytest.mark.parametrize("text", [
    '<img src="https://evil.example/p?d=1">',
    "![pic](https://evil.example/p?d=1)",
    '<a href="file:///c:/x">x</a> <script>y</script>',
    "![a](file:///c:/windows/x.png)",
])
def test_nothing_in_a_reply_can_fetch_or_run(text):
    html = _html(text)
    assert "<img" not in html and "<script" not in html
    assert 'href="file' not in html and "src=" not in html.replace("&lt;img src=", "")


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "file:///c:/windows/system32/calc.exe",
    "ms-settings:privacy", "//evil.example/x", "C:\\Windows"])
def test_only_web_addresses_become_links(url):
    assert "<a " not in _html(f"[click]({url})")


def test_web_links_and_bare_addresses_are_clickable_once():
    html = _html("[docs](https://example.org/a) and https://example.org/b.")
    assert 'href="https://example.org/a"' in html
    assert 'href="https://example.org/b"' in html
    assert html.count("<a ") == 2
    assert _html("[https://a.example](https://b.example)").count("<a ") == 1


def test_code_is_its_own_block_even_unfinished_or_inside_a_list():
    assert blocks("```python\nprint(1)\n") == (
        {"kind": "code", "code": "print(1)", "lang": "python"},)
    parts = blocks("1. one\n\n   ```\n   x\n   ```\n\n2. two")
    assert [p["kind"] for p in parts] == ["text", "code", "text"]
    assert parts[1]["code"] == "x"
    assert 'start="2"' in parts[2]["html"] and "two" in parts[2]["html"]


def test_open_link_takes_only_web_addresses_and_not_while_locked(bridge):
    opened = []
    bridge.open_url = opened.append
    for url in ("https://example.org", "file:///c:/x", "javascript:1", ""):
        bridge.openLink(url)
    ev(bridge, type="lock", locked=True)
    bridge.openLink("https://example.org/locked")
    assert opened == ["https://example.org"]


def test_the_copy_button_copies_that_code(notch):
    b, win, host, warnings = notch
    copied = []
    b.set_clipboard = copied.append
    b.open()
    ev(b, type="reply", text="Here.\n\n```py\nprint('hi')\n```", reply_id="c",
       final=True)
    pump(120)
    button = _item(win, "copyButton")
    from test_notch_bridge import _tap
    _tap(win, button)
    assert copied == ["print('hi')"]
    assert warnings == []


def test_a_wide_line_of_code_scrolls_instead_of_widening_the_chat(notch):
    b, win, host, warnings = notch
    b.open()
    ev(b, type="reply", text="```\n" + "x" * 400 + "\n```", reply_id="w", final=True)
    pump(120)
    width = _item(win, "chatList").width()
    code = _item(win, "codeText")
    assert code.width() > width
    assert code.parentItem().parentItem().width() < width
    assert warnings == []


def test_the_small_card_shows_no_markup(bridge):
    ev(bridge, type="reply", text="**Done.** See `x`.", reply_id="p", final=True)
    assert bridge.replyText == "Done. See x."


def test_markup_in_a_reply_reaches_rich_text_only_as_words(notch):
    from test_notch_bridge import MARKUP, _texts_in_scene

    b, win, host, warnings = notch
    b.open()
    ev(b, type="reply", text=MARKUP, reply_id="m", final=True)
    pump(120)
    rich = [text for fmt, text in _texts_in_scene(win) if fmt != 0 and text]
    assert rich, "walked nothing"
    assert not any("<img" in t or "<b>bold" in t or "href='x'" in t for t in rich)


def test_a_code_box_says_when_masking_changed_it(notch):
    b, win, host, warnings = notch
    b.open()
    ev(b, type="reply", text="```py\napi_key = [REDACTED]\n```", reply_id="m1",
       final=True)
    pump(120)
    assert _item(win, "maskedNote").isVisible()
    assert warnings == []


def test_an_untouched_code_box_says_nothing(notch):
    b, win, host, warnings = notch
    b.open()
    ev(b, type="reply", text="```py\nx = 1\n```", reply_id="m2", final=True)
    pump(120)
    assert not _item(win, "maskedNote").isVisible()


def test_hovering_a_link_shows_its_address_without_moving_anything(notch):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from test_notch_bridge import _mouse

    b, win, host, warnings = notch
    b.open()
    url = "https://example.org/a-fairly-long-address"
    ev(b, type="reply", text=url, reply_id="h", final=True)
    pump(150)
    lst, text = _item(win, "chatList"), _item(win, "replyText")
    before = (lst.property("contentHeight"), lst.height(), lst.property("contentY"))
    over = text.mapToScene(QPointF(20, 8))
    _mouse(win, QEvent.MouseMove, over, Qt.NoButton)
    pump(150)
    bar = _item(win, "linkAddress")
    assert bar.isVisible() and bar.property("address") == url
    assert (lst.property("contentHeight"), lst.height(), lst.property("contentY")) == before
    # Clear of the chat, so it never covers the link being pointed at.
    assert bar.mapToScene(QPointF(0, 0)).y() >= lst.mapToScene(QPointF(0, lst.height())).y()
    _mouse(win, QEvent.MouseMove, QPointF(2, 2), Qt.NoButton)
    pump(150)
    assert not bar.isVisible()
    assert warnings == []
