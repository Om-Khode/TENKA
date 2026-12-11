# assistant/io/overlay/host.py
"""The notch window on the desktop: loading, placing, masking, input.

`run_notch(say)` is the GUI child's main loop: it loads `qml/Notch.qml`
against a `NotchBridge`, reads protocol lines from stdin on a thread, and
hands each to the bridge on the Qt thread. `NotchUnavailable` is raised
before stdin is touched, so the caller can say so and exit cleanly.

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
- **A press elsewhere collapses it.** While expanded (and only then), the
  host polls the mouse buttons (`Win32Pointer`; no hook, nothing kept). A
  new press outside the shape and Stop collapses the notch as Esc does --
  unless the notch is being dragged or one of its own dialogs is open
  (`bridge.held`). Inside means the shape (as it is or was within
  `MASK_GRACE_S`) or any other visible window of this app.
- **Not in screenshots.** `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`
  on each window as it is shown, and again after a flag change.
- **On a screen.** A remembered position whose shell would sit outside
  every screen falls back to top centre; re-checked when screens change.
- **Reduced motion** follows Windows' "Animation effects" setting.
- **Auto-hide never hides the window.** The shape shrinks to a handle at
  the top edge (`bridge.shown` false) and the mask follows it, so the rest
  of the screen is untouched and the handle can be pointed at.
- **A full-screen window in front hides it.** Once a second
  (`FULLSCREEN_POLL_MS`; no hook) the host asks `Win32Fullscreen` whether
  the foreground window covers the notch's monitor without a title bar,
  and tells the bridge, which decides (`bridge.hidden`): never while TENKA
  acts, nor while a question or private card waits.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QGuiApplication, QRegion
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow  # noqa: F401  (root object is a QQuickWindow)

from ..foreground import (_GWL_STYLE, _MONITOR_DEFAULTTONULL, _SHELL_CLASSES,  # noqa: F401
                          _WS_CAPTION, _WS_THICKFRAME, covers_monitor)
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


_log_path: "Path | None" = None


def start_log(path: "Path | None") -> None:
    """Keep what the notch is doing in `path`, emptied now. None stops."""
    global _log_path
    _log_path = path
    if path is not None:
        try:
            path.write_text("", encoding="utf-8")
        except OSError:
            _log_path = None


def _note(message: str) -> None:
    """To the log file only. Window state, never anything that was said."""
    if _log_path is None:
        return
    try:
        with open(_log_path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except OSError:
        pass


def _log(message: str) -> None:
    print(f"[overlay] {message}", file=sys.stderr, flush=True)
    _note(message)


# ─── Pure helpers ────────────────────────────────────────────────────────────

def resolve_position(pref: object, screens: "list[QRect]", primary: QRect,
                     width: int = WINDOW_W) -> "tuple[int, int, str]":
    """Window (x, y) and shell place for a `prefs.position` value.

    `screens` are the full geometries of every screen; `primary` is the
    primary screen's available geometry. A preset sits at the top of the
    primary screen. A dragged `{x, y}` is the window position with the shell
    centred; if the middle of the collapsed pill would then be on no screen
    (a monitor was unplugged, the resolution changed), top centre is used.
    A window dragged above its screen's top edge is put back on it, so the
    shell -- the auto-hide handle at the very top included -- stays on screen.
    """
    if isinstance(pref, dict) and set(pref) == {"x", "y"}:
        x, y = pref["x"], pref["y"]
        if type(x) is int and type(y) is int:
            anchor = QPoint(x + width // 2, y + SHELL_TOP + PILL_H // 2)
            for s in screens:
                if s.contains(anchor):
                    return x, max(y, s.top()), "center"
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

class QmlWarnings(list):
    """QML warnings, bounded. Each kept entry is the full text, for tests;
    what reaches stderr is only where (file:line) -- a warning's description
    can quote a bound value, and values here are replies and notices.
    After `MAX_QML_WARNINGS`, warnings are counted, not kept or printed."""

    def __init__(self, echo: bool = False) -> None:
        super().__init__()
        self.total = 0
        self.echo = echo

    def take(self, errors) -> None:
        for error in errors:
            self.total += 1
            if len(self) >= MAX_QML_WARNINGS:
                continue
            self.append(error.toString())
            if self.echo:
                _log(f"qml warning at {Path(error.url().toLocalFile()).name}:{error.line()}")
                if len(self) == MAX_QML_WARNINGS:
                    _log("further qml warnings are counted, not shown")


MAX_QML_WARNINGS = 20


def load(bridge: NotchBridge, *, echo: bool = False, qml: "Path | None" = None
         ) -> "tuple[QQmlApplicationEngine, object, QmlWarnings]":
    """Load Notch.qml (or `qml`, for tests) against `bridge`. Returns
    (engine, window or None, warnings). `echo` prints each kept warning's
    location to stderr."""
    engine = QQmlApplicationEngine()
    # Otherwise the engine prints every warning, description and all, itself.
    engine.setOutputWarningsToStandardError(False)
    warnings = QmlWarnings(echo)
    engine.warnings.connect(warnings.take)
    engine.rootContext().setContextProperty("notch", bridge)
    engine.load(QUrl.fromLocalFile(str(qml or QML_DIR / "Notch.qml")))
    roots = engine.rootObjects()
    return engine, (roots[0] if roots else None), warnings


# ─── The window host ─────────────────────────────────────────────────────────

class Win32Foreground:
    """The foreground-window calls `NotchHost` makes, behind one seam so tests
    can substitute a fake. Inert off Windows."""

    def __init__(self) -> None:
        self._user32 = None
        if QGuiApplication.platformName() != "windows":
            return
        try:
            from ctypes import wintypes
            # A private WinDLL, so these prototypes do not change anyone
            # else's view of `ctypes.windll.user32`.
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        except (AttributeError, OSError, ImportError):
            return
        HWND, BOOL = wintypes.HWND, wintypes.BOOL
        for name, args, res in (("GetForegroundWindow", [], HWND),
                                ("GetShellWindow", [], HWND),
                                ("IsWindow", [HWND], BOOL),
                                ("SetForegroundWindow", [HWND], BOOL)):
            fn = getattr(user32, name)
            fn.argtypes, fn.restype = args, res
        self._user32 = user32

    def get_foreground(self) -> "int | None":
        if not self._user32:
            return None
        return self._user32.GetForegroundWindow() or None   # HWND: int or None

    def is_window(self, hwnd: int) -> bool:
        return bool(self._user32 and self._user32.IsWindow(hwnd))

    def set_foreground(self, hwnd: int) -> bool:
        return bool(self._user32 and self._user32.SetForegroundWindow(hwnd))

    def deactivate(self, own: int) -> None:
        """Let go of the foreground: hand it to the desktop (shell) window."""
        if self._user32:
            shell = self._user32.GetShellWindow()
            if shell and shell != own:
                self._user32.SetForegroundWindow(shell)


class Win32Pointer:
    """Mouse-button state and cursor position, behind one seam so tests can
    substitute a fake. Read only while the notch is expanded, a poll at a
    time; nothing is hooked and nothing is kept. Inert off Windows."""

    _BUTTONS = (0x01, 0x02, 0x04)       # VK_LBUTTON, VK_RBUTTON, VK_MBUTTON

    def __init__(self) -> None:
        self._user32 = None
        self._down = False
        if QGuiApplication.platformName() != "windows":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            fn = user32.GetAsyncKeyState
            fn.argtypes, fn.restype = [ctypes.c_int], ctypes.c_short
        except (AttributeError, OSError):
            return
        self._user32 = user32

    def _read(self) -> "tuple[bool, bool]":
        """(a button is down now, a button went down since the last read)."""
        down = since = False
        for vk in self._BUTTONS:
            state = self._user32.GetAsyncKeyState(vk) & 0xFFFF
            down |= bool(state & 0x8000)
            since |= bool(state & 0x0001)
        return down, since

    def reset(self) -> None:
        """Start afresh: a press already under way is not a new one."""
        if self._user32:
            self._down = self._read()[0]

    def pressed(self) -> bool:
        """A mouse button went down since the last call."""
        if not self._user32:
            return False
        down, since = self._read()
        fresh = (down and not self._down) or since
        self._down = down
        return fresh

    def position(self) -> "QPoint | None":
        from PySide6.QtGui import QCursor
        return QCursor.pos() if self._user32 else None


try:
    from ctypes import wintypes as _wt

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", _wt.DWORD), ("rcMonitor", _wt.RECT),
                    ("rcWork", _wt.RECT), ("dwFlags", _wt.DWORD)]
except (ImportError, ValueError):     # wintypes is Windows-only
    _wt = None
    _MONITORINFO = None


class Win32Fullscreen:
    """Is a full-screen window in front, on the notch's monitor? Asked on a
    timer -- no hook, nothing kept. Behind one seam so tests can substitute a
    fake, and `user32` can be a fake too. Inert (always False) off Windows."""

    def __init__(self, user32=None) -> None:
        self._user32 = user32
        if user32 is not None or _wt is None:
            return
        if QGuiApplication.platformName() != "windows":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        except (AttributeError, OSError):
            return
        HWND, BOOL, RECT = _wt.HWND, _wt.BOOL, _wt.RECT
        for name, args, res in (
                ("GetForegroundWindow", [], HWND),
                ("GetShellWindow", [], HWND),
                ("GetWindowRect", [HWND, ctypes.POINTER(RECT)], BOOL),
                ("GetWindowLongW", [HWND, ctypes.c_int], ctypes.c_long),
                ("IsZoomed", [HWND], BOOL),
                ("GetClassNameW", [HWND, _wt.LPWSTR, ctypes.c_int], ctypes.c_int),
                ("MonitorFromWindow", [HWND, _wt.DWORD], _wt.HMONITOR),
                ("GetMonitorInfoW", [_wt.HMONITOR, ctypes.POINTER(_MONITORINFO)], BOOL)):
            fn = getattr(user32, name)
            fn.argtypes, fn.restype = args, res
        self._user32 = user32

    def in_front(self, own: "int | None") -> bool:
        u = self._user32
        if not u or not own:
            return False
        try:
            fg = u.GetForegroundWindow()
            if not fg or fg == own or fg == u.GetShellWindow():
                return False
            name = ctypes.create_unicode_buffer(64)
            if u.GetClassNameW(fg, name, 64) and name.value in _SHELL_CLASSES:
                return False
            monitor = u.MonitorFromWindow(fg, _MONITOR_DEFAULTTONULL)
            if not monitor or monitor != u.MonitorFromWindow(own, _MONITOR_DEFAULTTONULL):
                return False            # full screen elsewhere is not in front of us
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(info)
            rect = _wt.RECT()
            if not (u.GetMonitorInfoW(monitor, ctypes.byref(info))
                    and u.GetWindowRect(fg, ctypes.byref(rect))):
                return False
            m = info.rcMonitor
            return covers_monitor((rect.left, rect.top, rect.right, rect.bottom),
                                  (m.left, m.top, m.right, m.bottom),
                                  u.GetWindowLongW(fg, _GWL_STYLE) & 0xFFFFFFFF,
                                  bool(u.IsZoomed(fg)))
        except (OSError, ValueError, TypeError, ctypes.ArgumentError):
            return False


_GW_HWNDPREV = 3
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x8
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_ONLY_RESTACK = 0x0001 | 0x0002 | 0x0010     # no size, no move, no focus
_MAX_WINDOWS_ABOVE = 500


class Win32Stack:
    """Where the notch sits among the windows on screen. Windows can leave a
    window marked always-on-top underneath ordinary ones, where it cannot be
    seen. Behind one seam like the others. Inert off Windows."""

    def __init__(self, user32=None) -> None:
        self._user32 = user32
        if user32 is not None or _wt is None:
            return
        if QGuiApplication.platformName() != "windows":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        except (AttributeError, OSError):
            return
        HWND, BOOL, UINT, INT = _wt.HWND, _wt.BOOL, _wt.UINT, ctypes.c_int
        for name, args, res in (
                ("GetWindow", [HWND, UINT], HWND),
                ("IsWindowVisible", [HWND], BOOL),
                ("GetWindowLongW", [HWND, INT], ctypes.c_long),
                ("GetClassNameW", [HWND, _wt.LPWSTR, INT], INT),
                ("GetWindowRect", [HWND, ctypes.POINTER(_wt.RECT)], BOOL),
                ("SetWindowPos", [HWND, HWND, INT, INT, INT, INT, UINT], BOOL)):
            fn = getattr(user32, name)
            fn.argtypes, fn.restype = args, res
        self._user32 = user32

    def _rect(self, hwnd):
        rect = _wt.RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return rect

    def above(self, own: "int | None") -> "str | None":
        """The class of an ordinary window covering `own`, or None."""
        u = self._user32
        if not u or not own:
            return None
        try:
            mine = self._rect(own)
            hwnd = u.GetWindow(own, _GW_HWNDPREV)
            for _ in range(_MAX_WINDOWS_ABOVE):
                if not hwnd or mine is None:
                    break
                if (u.IsWindowVisible(hwnd)
                        and not u.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOPMOST):
                    r = self._rect(hwnd)
                    if (r is not None and r.left < mine.right and r.right > mine.left
                            and r.top < mine.bottom and r.bottom > mine.top):
                        name = ctypes.create_unicode_buffer(64)
                        u.GetClassNameW(hwnd, name, 64)
                        return name.value or "unnamed"
                hwnd = u.GetWindow(hwnd, _GW_HWNDPREV)
        except (OSError, ValueError, TypeError, ctypes.ArgumentError):
            pass
        return None

    def raise_to_top(self, own: int) -> bool:
        """Dropped first: asking an already-marked window to be on top does
        nothing."""
        u = self._user32
        if not u:
            return False
        u.SetWindowPos(own, _HWND_NOTOPMOST, 0, 0, 0, 0, _SWP_ONLY_RESTACK)
        return bool(u.SetWindowPos(own, _HWND_TOPMOST, 0, 0, 0, 0, _SWP_ONLY_RESTACK))


OUTSIDE_POLL_MS = 40
FULLSCREEN_POLL_MS = 1000
MASK_GRACE_S = 1.0      # the shape a moment ago still counts as the notch


class NotchHost(QObject):
    def __init__(self, app: QGuiApplication, bridge: NotchBridge, window, *,
                 foreground: "Win32Foreground | None" = None,
                 pointer: "Win32Pointer | None" = None,
                 fullscreen: "Win32Fullscreen | None" = None,
                 stack: "Win32Stack | None" = None) -> None:
        super().__init__()
        self._stack = stack or Win32Stack()
        self._buried = False
        self._noted_state = ""
        self.app, self.bridge, self.win = app, bridge, window
        self.stop_win = window.findChild(QQuickWindow, "stopWindow")
        self._applied_pref: object = object()   # nothing applied yet
        self._locked = False
        self._fg = foreground or Win32Foreground()
        self._previous: "int | None" = None     # foreground before we took it
        self._pointer = pointer or Win32Pointer()
        self._held = False
        self._prev_mask = QRegion()
        self._mask_changed = 0.0
        self._outside = QTimer(self)
        self._outside.setInterval(OUTSIDE_POLL_MS)
        self._outside.timeout.connect(self._check_outside)
        window.destroyed.connect(self._outside.stop)
        self._fullscreen = fullscreen or Win32Fullscreen()
        self._covered_poll = QTimer(self)
        self._covered_poll.setInterval(FULLSCREEN_POLL_MS)
        self._covered_poll.timeout.connect(self.check_fullscreen)
        self._covered_poll.timeout.connect(self.keep_on_top)
        window.destroyed.connect(self._covered_poll.stop)

        bridge.changed.connect(self.sync)
        bridge.selectorOpened.connect(exclude_from_capture)
        bridge.heldChanged.connect(self._on_held)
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
        self._covered_poll.start()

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
        # Auto-hide draws a handle (Notch.qml), never hides the window: a
        # hidden window could not be pointed at to come back. Only a
        # full-screen window in front hides it (`bridge.hidden`), and the
        # poll brings it back when that window goes.
        want = not bridge.hidden
        if self.win.isVisible() != want:
            self.win.setVisible(want)
        self._watch_outside()
        self._note_state()

    def _note_state(self) -> None:
        b = self.bridge
        state = (f"mode={b.mode} shown={b.shown} hidden={b.hidden} locked={b.locked} "
                 f"focused={b.focused} autohide={b.autohide} "
                 f"visible={self.win.isVisible()}")
        if state != self._noted_state:
            self._noted_state = state
            _note(f"{state} at {self.win.x()},{self.win.y()}")

    def keep_on_top(self) -> None:
        own = self._own_hwnd()
        over = self._stack.above(own) if self.win.isVisible() else None
        if over:
            if not self._buried:
                _log(f"the notch was behind a '{over}' window; bringing it back")
            self._stack.raise_to_top(own)
        elif self._buried:
            _note("the notch is on top again")
        self._buried = bool(over)

    def check_fullscreen(self) -> None:
        """Ask whether a full-screen window is in front; the bridge decides
        whether that hides the notch."""
        self.bridge.set_covered(self._fullscreen.in_front(self._own_hwnd()))

    def _on_held(self) -> None:
        if self._held and not self.bridge.held:
            # A press that closed the dialog is not a press elsewhere.
            self._pointer.reset()
        self._held = self.bridge.held
        if not self._held and self.bridge.hidden:
            # A dialog kept it up over a full-screen window; it has closed.
            # Later, not from inside the QML update that closed it.
            QTimer.singleShot(0, self.sync)

    # ─── A press elsewhere collapses ─────────────────────────────────────────

    def _watching(self) -> bool:
        b = self.bridge
        return b.mode == "expanded" and not b.locked and self.win.isVisible()

    def _watch_outside(self) -> None:
        """Poll the buttons only while expanded. The notch rarely holds
        focus, so losing it is no signal; a press outside the shape is."""
        if self._watching():
            if not self._outside.isActive():
                self._pointer.reset()
                self._outside.start()
        elif self._outside.isActive():
            self._outside.stop()

    def _check_outside(self) -> None:
        if not self._watching():
            self._outside.stop()
            return
        if not self._pointer.pressed():
            return
        # A drag of the notch, or a dialog of its own, is the person using it.
        if self.win.property("dragging") or self.bridge.held:
            return
        pos = self._pointer.position()
        if pos is None or self._inside(pos):
            return
        self.bridge.collapse()          # as Esc: focus goes back the same way

    def _inside(self, pos: QPoint) -> bool:
        """`pos` (global) is on the notch: its shape -- as it is, or as it was
        a moment ago, so a press that shrank it is not outside it -- or any
        other visible window of this app (Stop, a context menu, a popup)."""
        shape = self.win.mask()
        if time.monotonic() - self._mask_changed < MASK_GRACE_S:
            shape = shape.united(self._prev_mask)
        if shape.translated(self.win.position()).contains(pos):
            return True
        for window in self.app.topLevelWindows():
            if window == self.win or not window.isVisible():
                continue
            if window.geometry().contains(pos):
                return True
        return False

    def apply_mask(self) -> None:
        """Only the visible shape takes clicks; the rest of the window passes
        them to whatever is underneath."""
        rect = self.win.property("shellRect").toRect().adjusted(-1, -1, 1, 1)
        old = self.win.mask()
        if old.boundingRect() != rect:
            # While it animates this runs every frame: keep every shape of
            # the last moment, not just the last frame's.
            now = time.monotonic()
            if now - self._mask_changed < MASK_GRACE_S:
                old = old.united(self._prev_mask)
            self._prev_mask, self._mask_changed = old, now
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
        _note(f"placed at {x},{y} ({place}); position setting {pref!r}")

    def _on_drag(self, x: int, y: int) -> None:
        # The bridge sends the position; the echo in `prefs` then changes
        # nothing. Placed as a saved one would be (on a screen).
        self._applied_pref = {"x": x, "y": y}
        _note(f"dragged to {x},{y}")
        primary = self.app.primaryScreen()
        if primary is not None:
            x, y, _ = resolve_position(self._applied_pref,
                                       [s.geometry() for s in self.app.screens()],
                                       primary.availableGeometry(), self.win.width())
        self.bridge.place = "center"
        self.win.setPosition(x, y)

    def _set_flag(self, flag, on: bool) -> None:
        if bool(self.win.flags() & flag) == on:
            return
        self.win.setFlag(flag, on)
        # Re-applied in case the style change reset them.
        self._exclude(self.win)
        self.apply_mask()

    def _focus(self, on: bool) -> None:
        """Take the keyboard for the text field, or give it back.

        Taking it remembers the window that had the foreground. Giving it
        back -- Esc, collapse, the lock -- returns the foreground to that
        window if the notch still holds it; if that window is gone, the notch
        lets go of the foreground instead. If the person has already clicked
        somewhere else, nothing is moved."""
        fg = self._fg
        own = self._own_hwnd()
        if on:
            current = fg.get_foreground()
            if current and current != own:
                self._previous = current
            self._set_flag(Qt.WindowDoesNotAcceptFocus, False)
            self.win.requestActivate()
            return
        self._set_flag(Qt.WindowDoesNotAcceptFocus, True)
        previous, self._previous = self._previous, None
        if own is None or fg.get_foreground() != own:
            return
        if previous and fg.is_window(previous) and fg.set_foreground(previous):
            return
        fg.deactivate(own)

    def _own_hwnd(self) -> "int | None":
        try:
            return int(self.win.winId())
        except (RuntimeError, TypeError, ValueError):
            return None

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


def _start_window() -> "tuple[QGuiApplication, NotchBridge, object, NotchHost]":
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    bridge = NotchBridge()
    engine, window, warnings = load(bridge, echo=True)
    if window is None:
        raise NotchUnavailable(
            f"the notch window did not load ({warnings.total} QML errors)")
    host = NotchHost(app, bridge, window)
    host.start()
    return app, bridge, engine, host


def run_notch(say: Callable[[dict], None]) -> int:
    """Run the notch until stdin closes or `cmd quit`. Raises
    `NotchUnavailable` if anything fails before stdin is first read, so the
    caller can still say so and exit with the pipe untouched."""
    start_log(Path(__file__).resolve().parents[2] / "notch.log")
    try:
        app, bridge, engine, host = _start_window()
    except NotchUnavailable:
        raise
    except Exception as e:
        raise NotchUnavailable(f"the notch failed to start ({type(e).__name__})") from e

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
