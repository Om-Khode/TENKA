"""Attaching from the notch: the pipe, the engine side, the chip and the crop.

Offscreen Qt and fakes only; nothing captures the screen or opens a dialog.
"""
import os
import queue
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

pytest.importorskip("PySide6")

from assistant import attachment
from assistant.io.overlay import bridge as bridge_mod
from assistant.io.overlay.ipc import encode, parse_event
from assistant.io.ui_bus import ui_bus
from assistant.notch_control import NotchControl
from test_notch_bridge import _item, app, bridge, ev, notch, pump  # noqa: F401


# ─── The pipe ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("event", [
    {"type": "attach", "path": "C:/a.txt"},
    {"type": "grab", "left": -1920, "top": 0, "width": 10, "height": 10},
    {"type": "detach"},
    {"type": "attachment", "state": "ready", "name": "a", "note": "b"},
])
def test_the_new_messages_parse(event):
    assert parse_event(encode(event)).ok


# ─── The engine side ─────────────────────────────────────────────────────────

class _Loop:
    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


@pytest.fixture
def control(monkeypatch):
    sent, asked, jobs = [], [], []

    def _load(path, item=None):
        asked.append(path)
        return attachment.Status("ready", "a.txt", "note")

    def _grab(left, top, width, height, item=None):
        asked.append((left, top, width, height))
        return attachment.Status("ready", "Screen area", "n")

    monkeypatch.setattr(attachment, "load_file", _load)
    monkeypatch.setattr(attachment, "grab", _grab)
    c = NotchControl(queue.Queue(), _Loop(), None, None, send=sent.append,
                     run_blocking=jobs.append)

    def run():
        while jobs:
            jobs.pop(0)()
        return [e["state"] for e in sent if e["type"] == "attachment"]

    attachment.clear()
    yield c, run, asked, jobs
    attachment.clear()


def test_attaching_is_acknowledged_then_reported_and_read_off_the_loop(control):
    c, run, asked, jobs = control
    c.handle({"type": "attach", "path": "C:/a.txt"})
    assert asked == [] and len(jobs) == 1
    assert run() == ["preparing", "ready"] and asked == ["C:/a.txt"]


def test_a_crop_is_passed_on(control):
    c, run, asked, _ = control
    c.handle({"type": "grab", "left": -5, "top": 2, "width": 30, "height": 20})
    run()
    assert asked == [(-5, 2, 30, 20)]


@pytest.mark.parametrize("message", [
    {"type": "attach", "path": ""}, {"type": "attach", "path": 5},
    {"type": "grab", "left": 0, "top": 0, "width": "9", "height": 1},
])
def test_malformed_requests_do_nothing(control, message):
    c, run, asked, _ = control
    c.handle(message)
    assert run() == [] and asked == []


def test_nothing_is_attached_while_she_is_acting_and_it_says_so(control):
    c, run, asked, _ = control
    with ui_bus.acting():
        c.handle({"type": "attach", "path": "C:/a.txt"})
    assert run() == ["failed"] and asked == []


def test_remove_drops_it_and_so_does_the_notch_dying(control):
    c, run, _, _ = control
    attachment.begin()
    c.handle({"type": "detach"})
    assert not attachment.held() and run() == ["none"]
    attachment.begin()
    c.child_gone()
    assert not attachment.held()


def test_something_removed_while_being_read_stays_removed(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("hello", encoding="utf-8")
    item = attachment.begin()
    attachment.clear()
    assert attachment.load_file(str(p), item=item) is None and not attachment.held()


# ─── The chip ────────────────────────────────────────────────────────────────

@pytest.fixture
def sent(bridge, monkeypatch):
    out = []
    monkeypatch.setattr(bridge, "_emit",
                        lambda e: False if bridge.locked else out.append(e) is None)
    return out


def test_a_dropped_file_is_asked_for_and_shown_as_preparing(bridge, sent, tmp_path):
    bridge.attachFile((tmp_path / "a.pdf").as_uri())
    assert sent[-1]["type"] == "attach" and sent[-1]["path"].endswith("a.pdf")
    assert bridge.attachment["state"] == "preparing"
    assert bridge.attachment["name"] == "a.pdf"


def test_only_a_local_file_can_be_attached(bridge, sent):
    bridge.attachFile("https://example.org/a.pdf")
    assert sent == [] and bridge.attachment["state"] == "failed"


def test_nothing_is_attached_while_locked(bridge, sent, tmp_path):
    ev(bridge, type="lock", locked=True)
    bridge.attachFile((tmp_path / "a.pdf").as_uri())
    bridge.startCrop()
    assert sent == [] and not bridge.attachment and not bridge.cropping


def test_silence_from_the_engine_shows_failed(bridge, sent, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge_mod, "ATTACH_ACK_MS", 20)
    bridge.attachFile((tmp_path / "a.pdf").as_uri())
    pump(120)
    assert bridge.attachment["state"] == "failed"


def test_the_chip_follows_the_engine_and_says_when_replaced(notch, monkeypatch):
    b, win, host, warnings = notch
    sent = []
    monkeypatch.setattr(b, "_emit", lambda e: sent.append(e) is None)
    b.open()
    chip = lambda: _item(win, "attachChip")
    ev(b, type="attachment", state="ready", name="one.txt", note="TXT")
    pump(100)
    assert chip().isVisible() and b.attachment["name"] == "one.txt"
    before = b.messages.rowCount()
    ev(b, type="attachment", state="ready", name="two.txt", note="TXT")
    assert b.messages.rowCount() == before + 1
    b.removeAttachment()
    pump(100)
    assert not chip().isVisible() and sent[-1] == {"type": "detach"}
    assert warnings == []


# ─── The crop ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("origin,ratio,drag,size,expected", [
    ((0, 0), 1.0, (10, 20, 30, 40), (1920, 1080), (10, 20, 30, 40)),
    ((0, 0), 1.5, (10, 20, 30, 40), (1280, 720), (15, 30, 45, 60)),
    ((-2560, -200), 1.25, (4, 8, 40, 80), (2048, 1152), (-2555, -190, 50, 100)),
    # Dragged past the edge of the screen it started on, or upwards and left.
    ((1920, 0), 1.0, (1900, 10, 100, 20), (1920, 1080), (3820, 10, 20, 20)),
    ((0, 0), 1.0, (50, 50, -20, -30), (1920, 1080), (30, 20, 20, 30)),
])
def test_a_drag_maps_to_physical_pixels(origin, ratio, drag, size, expected):
    assert bridge_mod.physical_rect(origin, ratio, drag, size) == expected


def test_cropping_hides_the_notch_then_asks_for_the_area_after_it_closes(bridge, sent):
    bridge.open()
    bridge.startCrop()
    assert bridge.cropping and bridge.mode == "pill"
    bridge.cropped(0, 0, 1.0, 1920, 1080, 5, 6, 100, 50)
    assert not bridge.cropping and sent == [], "asked before the selector closed"
    pump(400)
    assert sent == [{"type": "grab", "left": 5, "top": 6, "width": 100, "height": 50}]
    assert bridge.mode == "expanded"


@pytest.mark.parametrize("give_up", [
    lambda b: b.cancelCrop(), lambda b: b.cropped(0, 0, 1.0, 100, 100, 5, 5, 1, 1)])
def test_a_cancelled_or_tiny_crop_sends_nothing(bridge, sent, give_up):
    bridge.open()
    bridge.startCrop()
    give_up(bridge)
    pump(300)
    assert sent == [] and not bridge.cropping


def test_the_selector_covers_each_screen_while_cropping(notch):
    from PySide6.QtGui import QGuiApplication

    b, win, host, warnings = notch
    b.open()
    b.startCrop()
    pump(150)
    shown = [w for w in QGuiApplication.allWindows()
             if w.title() == "TENKA Selection" and w.isVisible()]
    assert len(shown) == len(QGuiApplication.screens())
    b.cancelCrop()
    pump(150)
    assert not [w for w in QGuiApplication.allWindows()
                if w.title() == "TENKA Selection" and w.isVisible()]
    assert warnings == []
