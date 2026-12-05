# assistant/io/overlay/host.py
"""The notch window on the desktop: loading, placing, masking, input.

`run_notch(say)` is the GUI child's main loop: it loads `qml/Notch.qml`
against a `NotchBridge`, reads protocol lines from stdin on a thread, and
hands each to the bridge on the Qt thread. `NotchUnavailable` is raised
before stdin is touched, so the caller can fall back.

What `NotchHost` holds to:

- **Clicks outside the visible shape pass through.** The window is a fixed
  transparent rectangle masked to the shell (`shellRect`), re-masked as it
  changes.
- **While TENKA acts, only Stop takes clicks.** The notch window becomes
  transparent for input (`WindowTransparentForInput`), so automation clicks
  anywhere on it reach what is underneath; Stop is a separate small window
  over its slot in the pill.
- **No focus stealing.** Both windows are `WindowDoesNotAcceptFocus`. Only
  a press in a text field lifts that, through `bridge.wantFocus`; collapsing,
  locking or the window losing activation puts it back.
- **Not in screenshots.** `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`
  on each window as it is shown, and again after a flag change.
- **On a screen.** A remembered position whose shell would sit outside
  every screen falls back to top centre; re-checked when screens change.
- **Reduced motion** follows Windows' "Animation effects" setting.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QGuiApplication, QRegion
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow  # noqa: F401  (root object is a QQuickWindow)

from .bridge import NotchBridge
from .ipc import TO_OVERLAY, parse_event

QML_DIR = Path(__file__).with_name("qml")
WINDOW_W = 560
SHELL_TOP = 10          # Notch.qml: shell.y
PILL_H = 36
_PLACES = {"top_left": "left", "top_center": "center", "top_right": "right"}

_WDA_EXCLUDEFROMCAPTURE = 0x11
_WDA_MONITOR = 0x01
_SPI_GETCLIENTAREAANIMATION = 0x1042
_MOTION_POLL_MS = 15000


class NotchUnavailable(RuntimeError):
    """The Qt notch could not start; nothing has been read from stdin."""


def _log(message: str) -> None:
    print(f"[overlay] {message}", file=sys.stderr, flush=True)


# ─── Pure helpers ────────────────────────────────────────────────────────────

def resolve_position(pref: object, screens: "list[QRect]", primary: QRect,
                     width: int = WINDOW_W) -> "tuple[int, int, str]":
    """Window (x, y) and shell place for a `prefs.position` value.

    `screens` are the full geometries of every screen; `primary` is the
    primary screen's available geometry. A preset sits at the top of the
    primary screen. A dragged `{x, y}` is the window position with the shell
    centred; if the middle of the collapsed pill would then be on no screen
    (a monitor was unplugged, the resolution changed), top centre is used.
    """
    if isinstance(pref, dict) and set(pref) == {"x", "y"}:
        x, y = pref["x"], pref["y"]
        if type(x) is int and type(y) is int:
            anchor = QPoint(x + width // 2, y + SHELL_TOP + PILL_H // 2)
            if any(s.contains(anchor) for s in screens):
                return x, y, "center"
    place = _PLACES.get(pref, "center") if isinstance(pref, str) else "center"
    if place == "left":
        x = primary.left()
    elif place == "right":
        x = primary.left() + primary.width() - width
    else:
        x = primary.left() + (primary.width() - width) // 2
    return x, primary.top(), place


def system_reduced_motion() -> bool:
    """Windows' "Animation effects" switched off."""
    if QGuiApplication.platformName() != "windows":
        return False
    try:
        on = ctypes.c_int(1)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            _SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(on), 0)
        return bool(ok) and not on.value
    except (AttributeError, OSError):
        return False


def exclude_from_capture(window) -> bool:
    """Keep `window` out of screenshots and screen recordings."""
    if QGuiApplication.platformName() != "windows":
        return False
    try:
        hwnd = int(window.winId())
        user32 = ctypes.windll.user32
        if user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE):
            return True
        # Before Windows 10 2004: shown black in captures rather than absent.
        if user32.SetWindowDisplayAffinity(hwnd, _WDA_MONITOR):
            _log("capture exclusion unsupported; window shows black in captures")
            return True
    except (AttributeError, OSError):
        pass
    _log("capture exclusion failed")
    return False


# ─── Loading ─────────────────────────────────────────────────────────────────

def load(bridge: NotchBridge) -> "tuple[QQmlApplicationEngine, object, list[str]]":
    """Load Notch.qml against `bridge`. Returns (engine, window or None,
    warnings). Warnings are QML's own (file, line, problem), never data."""
    engine = QQmlApplicationEngine()
    warnings: list[str] = []
    engine.warnings.connect(
        lambda errors: warnings.extend(e.toString() for e in errors))
    engine.rootContext().setContextProperty("notch", bridge)
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "Notch.qml")))
    roots = engine.rootObjects()
    return engine, (roots[0] if roots else None), warnings


# ─── The window host ─────────────────────────────────────────────────────────

class NotchHost(QObject):
    def __init__(self, app: QGuiApplication, bridge: NotchBridge, window) -> None:
        super().__init__()
        self.app, self.bridge, self.win = app, bridge, window
        self.stop_win = window.findChild(QQuickWindow, "stopWindow")
        self._applied_pref: object = object()   # nothing applied yet
        self._locked = False

        bridge.changed.connect(self.sync)
        bridge.focusWanted.connect(self._focus)
        bridge.dragFinished.connect(self._on_drag)
        window.shellRectChanged.connect(self.apply_mask)
        window.activeChanged.connect(self._on_active)
        window.visibleChanged.connect(lambda: self._exclude(self.win))
        self.stop_win.visibleChanged.connect(lambda: self._exclude(self.stop_win))
        app.screenAdded.connect(lambda *_: self.place(force=True))
        app.screenRemoved.connect(lambda *_: self.place(force=True))
        app.primaryScreenChanged.connect(lambda *_: self.place(force=True))
        for screen in app.screens():
            self._watch(screen)
        app.screenAdded.connect(self._watch)

        bridge.reducedMotion = system_reduced_motion()
        self._motion = QTimer(self)
        self._motion.setInterval(_MOTION_POLL_MS)
        self._motion.timeout.connect(
            lambda: setattr(bridge, "reducedMotion", system_reduced_motion()))
        self._motion.start()

    def _watch(self, screen) -> None:
        screen.geometryChanged.connect(lambda *_: self.place(force=True))
        screen.availableGeometryChanged.connect(lambda *_: self.place(force=True))

    def start(self) -> None:
        self.place(force=True)
        self.sync()
        self.apply_mask()

    # ─── State to window ─────────────────────────────────────────────────────

    def sync(self) -> None:
        bridge = self.bridge
        if bridge.position != self._applied_pref:
            self.place()
        if bridge.locked != self._locked:
            self._locked = bridge.locked
            self._set_flag(Qt.WindowTransparentForInput, self._locked)
        if bridge.locked or bridge.mode != "expanded":
            self._set_flag(Qt.WindowDoesNotAcceptFocus, True)
        if self.win.isVisible() != bridge.shown:
            self.win.setVisible(bridge.shown)

    def apply_mask(self) -> None:
        """Only the visible shape takes clicks; the rest of the window passes
        them to whatever is underneath."""
        rect = self.win.property("shellRect").toRect().adjusted(-1, -1, 1, 1)
        self.win.setMask(QRegion(rect))

    def place(self, force: bool = False) -> None:
        pref = self.bridge.position
        if not force and pref == self._applied_pref:
            return
        screens = [s.geometry() for s in self.app.screens()]
        primary = self.app.primaryScreen()
        if primary is None:
            return
        x, y, place = resolve_position(pref, screens, primary.availableGeometry(),
                                       self.win.width())
        self._applied_pref = pref
        self.bridge.place = place
        self.win.setPosition(x, y)

    def _on_drag(self, x: int, y: int) -> None:
        # The bridge sends the position; the echo in `prefs` then changes nothing.
        self._applied_pref = {"x": x, "y": y}
        self.bridge.place = "center"
        self.win.setPosition(x, y)

    def _set_flag(self, flag, on: bool) -> None:
        if bool(self.win.flags() & flag) == on:
            return
        self.win.setFlag(flag, on)
        self._exclude(self.win)        # re-applied in case the style change reset it

    def _focus(self, on: bool) -> None:
        self._set_flag(Qt.WindowDoesNotAcceptFocus, not on)
        if on:
            self.win.requestActivate()

    def _on_active(self) -> None:
        if not self.win.isActive() and self.bridge.focused:
            self.bridge.wantFocus(False)

    def _exclude(self, window) -> None:
        if window.isVisible():
            exclude_from_capture(window)


# ─── The child's main loop ───────────────────────────────────────────────────

class _Feeder(QObject):
    """Carries lines from the stdin thread to the Qt thread (queued)."""
    event = Signal(object)
    eof = Signal()


def run_notch(say: Callable[[dict], None]) -> int:
    """Run the notch until stdin closes or `cmd quit`. Raises
    `NotchUnavailable` (before reading stdin) if the window cannot load."""
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    bridge = NotchBridge()
    engine, window, warnings = load(bridge)
    if window is None:
        raise NotchUnavailable(f"the notch window did not load ({len(warnings)} QML errors)")
    for warning in warnings:
        _log(f"qml: {warning}")
    host = NotchHost(app, bridge, window)
    host.start()

    def on_event(evt: dict) -> None:
        if evt["type"] == "cmd":
            if evt.get("cmd") == "quit":
                app.quit()
            return
        bridge.apply(evt)

    feeder = _Feeder()
    feeder.event.connect(on_event)
    feeder.eof.connect(app.quit)
    bridge.outbound.connect(say)

    def read_stdin() -> None:
        sys.stdin.reconfigure(line_buffering=True)
        for line in sys.stdin:
            result = parse_event(line)
            if not result.ok:
                _log(result.error)          # never quotes the line (ipc.py)
            elif result.event["type"] not in TO_OVERLAY:
                _log("ignored a message meant for the engine")
            else:
                feeder.event.emit(result.event)
        feeder.eof.emit()

    threading.Thread(target=read_stdin, daemon=True, name="overlay-stdin").start()
    say({"type": "ready"})
    code = app.exec()
    del host, engine
    return code
