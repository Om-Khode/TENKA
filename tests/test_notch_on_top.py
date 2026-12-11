"""The notch stays above ordinary windows, and writes down what it is doing.

Windows can leave a window that is marked always-on-top underneath ordinary
ones, where it cannot be seen. No real window is moved here: `user32` is a fake.

Run with:  py -3.11 -m pytest tests/test_notch_on_top.py -v
"""

import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import QGuiApplication

from assistant.io.overlay import host as host_mod
from assistant.io.overlay.bridge import NotchBridge

NOTCH = 1


class FakeUser32:
    """Windows stacked top to bottom: [hwnd, class, topmost, visible, rect]."""

    def __init__(self, *windows):
        self.stack = [list(w) for w in windows]

    def _row(self, hwnd):
        return next(w for w in self.stack if w[0] == hwnd)

    def GetWindow(self, hwnd, which):
        i = self.stack.index(self._row(hwnd))
        return self.stack[i - 1][0] if i else None

    def IsWindowVisible(self, hwnd):
        return self._row(hwnd)[3]

    def GetWindowLongW(self, hwnd, index):
        return 0x8 if self._row(hwnd)[2] else 0

    def GetClassNameW(self, hwnd, buffer, size):
        buffer.value = self._row(hwnd)[1]
        return len(buffer.value)

    def GetWindowRect(self, hwnd, ref):
        r = ref._obj
        r.left, r.top, r.right, r.bottom = self._row(hwnd)[4]
        return 1

    def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
        row = self._row(hwnd)
        if after == -2:                     # stop being always-on-top
            row[2] = False
        elif after == -1 and not row[2]:
            # Moves only a window that is not already marked: the marked one
            # underneath is the state this exists to repair.
            row[2] = True
            self.stack.remove(row)
            self.stack.insert(0, row)
        return 1


def ordinary(hwnd=2, visible=True, rect=(0, 0, 1920, 1080)):
    return (hwnd, "SomeAppWindow", False, visible, rect)


def notch_row():
    return (NOTCH, "Notch", True, True, (700, 0, 1260, 680))


def test_an_ordinary_window_over_the_notch_is_noticed():
    stack = host_mod.Win32Stack(FakeUser32(ordinary(), notch_row()))
    assert stack.above(NOTCH) == "SomeAppWindow"


@pytest.mark.parametrize("over", [
    (2, "Another", True, True, (0, 0, 1920, 1080)),     # also always-on-top
    ordinary(visible=False),
    ordinary(rect=(0, 800, 400, 1000)),                 # nowhere near it
])
def test_nothing_is_wrong_when_nothing_ordinary_covers_it(over):
    assert host_mod.Win32Stack(FakeUser32(over, notch_row())).above(NOTCH) is None


def test_raising_puts_a_buried_notch_back():
    stack = host_mod.Win32Stack(FakeUser32(ordinary(), notch_row()))
    stack.raise_to_top(NOTCH)
    assert stack.above(NOTCH) is None


class FakeStack:
    def __init__(self, over):
        self.over, self.raised = over, 0

    def above(self, own):
        return self.over

    def raise_to_top(self, own):
        self.raised += 1
        self.over = None


@pytest.fixture
def notch(tmp_path):
    app = QGuiApplication.instance() or QGuiApplication([])
    host_mod.start_log(tmp_path / "notch.log")
    bridge = NotchBridge()
    engine, window, _ = host_mod.load(bridge)
    stack = FakeStack(None)
    host = host_mod.NotchHost(app, bridge, window, stack=stack)
    host.start()
    yield bridge, host, stack, tmp_path / "notch.log"
    window.close()
    host.stop_win.close()
    host_mod.start_log(None)
    del host, engine


def test_the_regular_check_brings_it_back_and_says_so(notch):
    _, host, stack, log = notch
    stack.over = "SomeAppWindow"
    host._covered_poll.timeout.emit()
    assert stack.raised == 1
    assert "SomeAppWindow" in log.read_text(encoding="utf-8")


def test_it_is_left_alone_while_on_top(notch):
    _, host, stack, _ = notch
    host._covered_poll.timeout.emit()
    assert stack.raised == 0


def test_the_log_follows_state_and_never_carries_message_text(notch):
    bridge, _, _, log = notch
    bridge.apply({"type": "status", "phase": "THINKING"})
    bridge.apply({"type": "reply", "text": "zebra-secret-marker",
                  "reply_id": "r", "final": True})
    written = log.read_text(encoding="utf-8")
    assert "mode=" in written and "placed at" in written
    assert "zebra-secret-marker" not in written
