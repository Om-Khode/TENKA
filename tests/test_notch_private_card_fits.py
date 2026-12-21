"""A private card fits the notch, however long it is.

The notch is a fixed 560 x 680 window. A private card that grew without a
bound drew past its bottom edge: of a card of 400-character pieces, three
fit, and from the fifth on, the rest of the text and the Close button were
out of reach. What a yes sends must all be readable first.

Pinned here:

- a card of any length keeps the notch inside its window; its text scrolls,
  and from the top of the scroll to the bottom every line of it can be
  brought into view; its buttons are always inside the visible shape;
- the other private cards -- recovery words, a QR code, a hidden input, a
  token with Copy -- draw as before: nothing scrolls, every control is
  inside the shape, no QML warning.

Nothing here reaches the desktop, the mouse, the keyboard or the clipboard:
Qt runs on its offscreen platform (checked before the window is shown to
it), the clipboard writer is a fake, and no host (which would watch the
mouse buttons) is started.

Run with:  py -3.11 -m pytest tests/test_notch_private_card_fits.py -v
"""
import os

os.environ["DEBUG_LOG"] = "false"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import pathlib  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

pytest.importorskip("PySide6")
from PySide6.QtCore import QEventLoop, QPointF, QRectF, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402

from assistant.io.overlay.bridge import NotchBridge  # noqa: E402
from assistant.io.overlay.host import load  # noqa: E402

PHRASE = ("abandon ability able about above absent "
          "absorb abstract absurd abuse access accident")


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def pump(ms=40):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class _NoClipboard:
    def __call__(self, text):
        return False


@pytest.fixture
def notch(app):
    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    b.write_clipboard = _NoClipboard()
    b.reducedMotion = True              # no height animation to wait out
    engine, win, warnings = load(b)
    assert win is not None, warnings
    # Shown only to the offscreen platform -- positioners lay out when a
    # window renders -- so nothing reaches the real desktop.
    assert QGuiApplication.platformName() == "offscreen"
    win.show()
    pump()
    yield b, win, warnings
    win.close()
    del engine
    pump()


# ─── Geometry ────────────────────────────────────────────────────────────────

def _item(win, name) -> QQuickItem:
    item = win.findChild(QQuickItem, name)
    assert item is not None, f"no item named {name!r}"
    return item


def _rect(item: QQuickItem, win) -> QRectF:
    """`item` in window coordinates."""
    top_left = item.mapToItem(win.contentItem(), QPointF(0, 0))
    return QRectF(top_left.x(), top_left.y(), item.width(), item.height())


def _inside(inner: QRectF, outer: QRectF, slack=0.5) -> bool:
    return (inner.left() >= outer.left() - slack and inner.top() >= outer.top() - slack
            and inner.right() <= outer.right() + slack
            and inner.bottom() <= outer.bottom() + slack)


def _window(win) -> QRectF:
    return QRectF(0, 0, win.width(), win.height())


def _assert_shape_fits(win):
    shell = _rect(_item(win, "shell"), win)
    assert _inside(shell, _window(win)), (
        f"the notch {shell} runs past its window {_window(win)}")
    return shell


def _assert_reachable(win, shell, *names):
    for name in names:
        item = _item(win, name)
        assert item.isVisible(), f"{name} is not shown"
        r = _rect(item, win)
        assert r.height() > 0 and _inside(r, shell), (
            f"{name} at {r} is outside the visible shape {shell}")


def _pieces(n: int) -> str:
    """A pieces card as `_places_card` writes it: n pieces of 400 chars."""
    rows = []
    for i in range(n):
        text = (f"piece{i}-" + "abcdefghij" * 40)[:400]
        rows.append(f"column 3  -- needs your yes: the file isn't public\n"
                    f"file: app.js, line {i + 1}\n{text}")
    return "\n\n".join(rows)


def _show(b, **card):
    card.setdefault("forbidden_dirs", [])
    b.apply({"type": "secret", **card})
    b.openPrivate()
    pump()


# ─── A long card ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("n", [1, 3, 5, 10, 40])
def test_every_line_and_every_button_of_a_long_card_can_be_reached(notch, n):
    b, win, warnings = notch
    _show(b, card_id="webintel_snippets", kind="web_intelligence",
          title="Web Intelligence: send this to the model?", body=_pieces(n))
    assert b.tab == "private" and b.mode == "expanded"

    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "finishSecret")

    flick = _item(win, "privateScroll")
    view = _rect(flick, win)
    assert view.height() > 0 and _inside(view, shell)
    body = _item(win, "secretBody")
    # The whole text is laid out (none cut), inside what scrolls.
    assert _item(win, "secretBodyText").property("lineCount") >= 1
    assert body.height() > 0

    flick.setProperty("contentY", 0)
    pump()
    top = _rect(body, win)
    assert top.top() >= view.top() - 0.5, "the start of the text is out of view"

    content_h = flick.property("contentHeight")
    flick.setProperty("contentY", max(0.0, content_h - flick.height()))
    pump()
    end = _rect(body, win)
    assert end.bottom() <= view.bottom() + 0.5, (
        f"the end of the text ({end.bottom()}) cannot be scrolled into view "
        f"({view.bottom()})")
    # Scrolling moved the text, not the buttons: Close is still in reach.
    _assert_reachable(win, shell, "finishSecret")
    assert warnings == [], warnings


def test_a_long_card_scrolls_back_to_its_top_when_another_replaces_it(notch):
    b, win, _ = notch
    _show(b, card_id="webintel_snippets", kind="web_intelligence",
          title="Pieces", body=_pieces(10))
    flick = _item(win, "privateScroll")
    flick.setProperty("contentY", 200)
    pump()
    _show(b, card_id="webintel_explanation", kind="web_intelligence",
          title="Explanation", body=_pieces(10).replace("piece", "other"))
    assert flick.property("contentY") == 0


# ─── A question beside a private card ────────────────────────────────────────
#
# The pieces card arrives while TENKA is acting (the notch is locked), and the
# reply then asks a yes or no, whose card ranks above it. The person must be
# able to open the private card while the question waits, without answering.

def _question_beside_pieces(b):
    b.apply({"type": "lock", "locked": True})
    b.apply({"type": "secret", "card_id": "webintel_snippets",
             "kind": "web_intelligence", "title": "Send this to the model?",
             "body": _pieces(5), "forbidden_dirs": []})
    b.apply({"type": "reply", "text": "Some of it isn't public. Send it?",
             "reply_id": "r1"})
    b.apply({"type": "confirm", "card_id": "pending:web_snippet:1",
             "prompt": "Some of it isn't public. Send it?", "answers": ["yes", "no"],
             "private": "webintel_snippets"})
    pump()


def test_a_question_beside_a_private_card_offers_the_card_once_unlocked(notch):
    from PySide6.QtCore import QMetaObject
    b, win, warnings = notch
    _question_beside_pieces(b)
    see = _item(win, "showPrivate")
    assert not see.property("enabled"), "usable while TENKA is acting"
    b.apply({"type": "lock", "locked": False})
    b.open()                                  # the pill, tapped
    b.collapse()
    b.apply({"type": "reply", "text": "Some of it isn't public. Send it?",
             "reply_id": "r1"})               # the activity card again
    pump()
    assert b.mode == "activity" and b.card["kind"] == "confirm"
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "showPrivate")
    assert see.property("enabled")

    QMetaObject.invokeMethod(see, "click")    # a press, without the mouse
    pump()
    assert b.mode == "expanded" and b.tab == "private"
    assert b.privateCard["card_id"] == "webintel_snippets"
    assert b.sent == [], "opening the card answered the question"
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "finishSecret")
    assert warnings == [], warnings


def test_a_question_with_no_private_card_offers_none(notch):
    b, win, _ = notch
    b.apply({"type": "reply", "text": "Delete it?", "reply_id": "r1"})
    b.apply({"type": "confirm", "card_id": "pending:x:1", "prompt": "Delete it?",
             "answers": ["yes", "no"]})
    pump()
    assert b.mode == "activity" and b.card["kind"] == "confirm"
    assert not _item(win, "showPrivate").isVisible()


def test_an_unrelated_question_never_offers_a_private_card(notch):
    """A token is open; a "delete?" question with no card of its own must not
    become a way to put the token on screen."""
    b, win, _ = notch
    b.apply({"type": "secret", "card_id": "studio_token", "kind": "studio_token",
             "title": "Studio device token", "body": "tk_" + "x" * 40,
             "forbidden_dirs": []})
    b.apply({"type": "reply", "text": "Delete it?", "reply_id": "r1"})
    b.apply({"type": "confirm", "card_id": "pending:x:1", "prompt": "Delete it?",
             "answers": ["yes", "no"]})
    pump()
    assert b.card["kind"] == "confirm"
    assert not _item(win, "showPrivate").isVisible()
    b.openPrivateCard("studio_token")                # not this question's card
    b.openPrivateCard("")
    assert b.mode == "activity", "a question opened a card that is not its own"


def test_a_question_whose_card_is_covered_offers_nothing(notch):
    """Its own card under a newer one: the tab would show the newer one, so
    the question offers neither."""
    b, win, _ = notch
    _question_beside_pieces(b)
    b.apply({"type": "lock", "locked": False})
    b.apply({"type": "secret", "card_id": "studio_token", "kind": "studio_token",
             "title": "Studio device token", "body": "tk_" + "x" * 40,
             "forbidden_dirs": []})
    b.apply({"type": "reply", "text": "Send it?", "reply_id": "r1"})
    pump()
    assert b.card["kind"] == "confirm"
    assert not _item(win, "showPrivate").isVisible()
    b.openPrivateCard("webintel_snippets")
    assert b.mode != "expanded"


def test_a_card_shown_again_with_new_text_starts_at_its_top(notch):
    b, win, _ = notch
    _show(b, card_id="webintel_explanation", kind="web_intelligence",
          title="Explanation", body=_pieces(10))
    flick = _item(win, "privateScroll")
    flick.setProperty("contentY", 300)
    pump()
    b.apply({"type": "secret", "card_id": "webintel_explanation",
             "kind": "web_intelligence", "title": "Explanation",
             "body": _pieces(12).replace("piece", "again"), "forbidden_dirs": []})
    pump()
    assert flick.property("contentY") == 0
    flick.setProperty("contentY", 300)               # the same text again: kept
    pump()
    b.apply({"type": "card_refused", "card_id": "webintel_explanation"})
    pump()                                           # a message, not new text
    assert b.privateCard["message"], "control: the message changed"
    assert flick.property("contentY") == 300


@pytest.mark.parametrize("change", [{"title": "Another"}, {"note": "Read it first."}])
def test_the_same_card_with_a_new_title_or_note_starts_at_its_top(notch, change):
    """New content, though the body is the same: it is read from the top."""
    b, win, _ = notch
    card = dict(card_id="webintel_snippets", kind="web_intelligence", title="One",
                body=_pieces(10))
    _show(b, **card)
    flick = _item(win, "privateScroll")
    flick.setProperty("contentY", 200)
    pump()
    assert flick.property("contentY") == 200, "control: the card did not scroll"
    b.apply({"type": "secret", "forbidden_dirs": [], **card, **change})
    pump()
    assert flick.property("contentY") == 0


def test_a_long_card_is_clipped_to_its_scroll_area(notch):
    """Unclipped, the text scrolled out of view still draws over the rest of
    the notch."""
    b, win, _ = notch
    _show(b, card_id="webintel_snippets", kind="web_intelligence",
          title="Pieces", body=_pieces(10))
    flick = _item(win, "privateScroll")
    assert flick.property("contentHeight") > flick.height(), "nothing to clip"
    assert flick.property("clip") is True


# ─── The other private cards, as before ──────────────────────────────────────

def test_recovery_words_fit_without_scrolling(notch, tmp_path):
    b, win, warnings = notch
    _show(b, card_id="pending:backup_confirm_phrase:1", kind="recovery_phrase",
          title="Your recovery key", body=PHRASE,
          forbidden_dirs=[str(tmp_path)], done_text="saved it")
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "keyWords", "saveFile", "copySecret", "finishSecret")
    flick = _item(win, "privateScroll")
    assert flick.property("contentHeight") <= flick.height() + 0.5
    assert warnings == [], warnings


def test_a_qr_code_draws_at_its_size_without_scrolling(notch):
    b, win, warnings = notch
    _show(b, card_id="pairing:studio", kind="pairing", title="Pair a device",
          body="AB12CD34E", note="Scan the code with the new device.",
          qr="http://127.0.0.1:8765/pair#AB12CD34E")
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "qrCode", "finishSecret")
    qr = _item(win, "qrCode")
    rows = len(b.privateCard["qr"])
    assert qr.width() == qr.height() == max(2, 200 // rows) * rows
    flick = _item(win, "privateScroll")
    assert flick.property("contentHeight") <= flick.height() + 0.5
    assert warnings == [], warnings


def test_a_hidden_input_and_its_buttons_are_in_reach(notch):
    b, win, warnings = notch
    b.apply({"type": "ask_secret", "card_id": "a:1", "title": "Unlock backup",
             "note": "Type the 12 words, or load your recovery file."})
    b.openPrivate()
    pump()
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "secretEntry", "loadFile", "submitSecret")
    assert not _item(win, "finishSecret").isVisible()
    assert warnings == [], warnings


def test_a_token_with_a_message_keeps_copy_and_close_in_reach(notch):
    b, win, warnings = notch
    _show(b, card_id="studio_token", kind="studio_token",
          title="Studio device token", body="tk_" + "x" * 40, note="Shown once.")
    b.copySecret("studio_token")                      # fails: a message appears
    pump()
    assert b.privateCard["message"]
    shell = _assert_shape_fits(win)
    _assert_reachable(win, shell, "secretBody", "copySecret", "finishSecret",
                      "privateMessage")
    assert warnings == [], warnings
