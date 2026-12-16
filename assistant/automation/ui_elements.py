"""ui_elements.py — the named controls of a window, and pressing one of them.

Windows UI Automation already knows what a window's buttons, links and fields
are called, where they are, and (for some) whether they are on. Reading that
costs a fraction of a second and no model, so a click can name a control instead
of guessing pixels, and its state can be read instead of seen.

A `snapshot` numbers the controls. Numbers are never reused, so one from an
older snapshot matches nothing. `press` checks the control is still what the
list said before touching it. Names only are read, never what a field holds.

Nothing here knows any application. A window that exposes nothing gives an empty
list, and callers carry on as they did without one.
"""
from __future__ import annotations

import ctypes
import itertools
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from ctypes import wintypes

logger = logging.getLogger("ui_elements")

LIMIT = 150            # controls in one list
_NAME_CHARS = 60
_HIT_SECS = 1.0        # most time spent checking controls flagged off-screen
CHANGED = "ELEMENT_CHANGED:"

_ids = itertools.count(1)


@dataclass(frozen=True)
class Raw:
    """One control as the driver reads it."""
    kind: str
    name: str
    rect: "tuple[int, int, int, int]"
    handle: object
    offscreen: bool = False
    enabled: bool = True
    state: str = ""       # "on"/"off"/"selected"/"expanded"/"collapsed", or unknown


@dataclass(frozen=True)
class Element:
    id: int
    kind: str
    name: str
    x: int                # centre, percent of the screen
    y: int
    state: str
    handle: object
    container: str = ""


@dataclass(frozen=True)
class Snapshot:
    hwnd: int
    elements: "tuple[Element, ...]" = ()


@dataclass(frozen=True)
class PressResult:
    ok: bool
    text: str
    confirmed: bool = False   # a state was read back and changed


def _clean(name: str) -> str:
    """One line, no quotes: this is another program's text going into a prompt."""
    return " ".join((name or "").replace('"', "'").split())[:_NAME_CHARS]


def _centre(rect) -> "tuple[int, int]":
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def _overlaps(rect, area) -> bool:
    return (rect[2] > rect[0] and rect[3] > rect[1]
            and rect[0] < area[2] and rect[2] > area[0]
            and rect[1] < area[3] and rect[3] > area[1])


def snapshot(hwnd: int, driver=None) -> Snapshot:
    """The visible, enabled, named controls of `hwnd`; empty on any failure."""
    started = time.perf_counter()
    try:
        driver = driver or _driver()
        area, raws = driver.read(hwnd)
        width, height = driver.screen_size()
        found: list[tuple[Raw, str]] = []
        checked = 0.0
        for raw in raws:
            if len(found) >= LIMIT:
                break
            name = _clean(raw.name)
            if not (name and raw.enabled and _overlaps(raw.rect, area)):
                continue
            if raw.offscreen:
                # Browsers report this for controls that are plainly there, so
                # ask what is at the spot rather than trust the flag or the box.
                if checked >= _HIT_SECS:
                    continue
                t = time.perf_counter()
                try:
                    there = driver.hit(*_centre(raw.rect), raw.handle)
                except Exception:
                    there = False
                checked += time.perf_counter() - t
                if not there:
                    continue
            found.append((raw, name))

        shared = {n for n, c in Counter(n.casefold() for _, n in found).items() if c > 1}
        elements = []
        for raw, name in found:
            x, y = _centre(raw.rect)
            box = _clean(driver.container(raw.handle)) if name.casefold() in shared else ""
            elements.append(Element(
                id=next(_ids), kind=raw.kind, name=name, state=raw.state,
                x=round(100 * x / width), y=round(100 * y / height),
                handle=raw.handle, container=box))
    except Exception as e:
        logger.warning(f"[elements] could not read the window: {type(e).__name__}: {e}")
        return Snapshot(hwnd)
    logger.info(f"[elements] {len(elements)} controls of {len(raws)} nodes in "
                f"{(time.perf_counter() - started) * 1000:.0f} ms")
    return Snapshot(hwnd, tuple(elements))


def render(snap: Snapshot) -> str:
    """One control per line. No state mark means the state is not known."""
    lines = []
    for e in snap.elements:
        line = f'#{e.id} {e.kind} "{e.name}" @{e.x},{e.y}'
        if e.state:
            line += f" [{e.state}]"
        if e.container:
            line += f' (in "{e.container}")'
        lines.append(line)
    return "\n".join(lines)


def find(snap: Snapshot, text: str) -> "Element | None":
    """The one control `text` names: by its whole name, else by whole words in
    it. Two or more candidates are not guessed between."""
    wanted = _clean(text).casefold()
    if not wanted:
        return None
    exact = [e for e in snap.elements if e.name.casefold() == wanted]
    if exact:
        return exact[0] if len(exact) == 1 else None
    words = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
    partial = [e for e in snap.elements if words.search(e.name.casefold())]
    return partial[0] if len(partial) == 1 else None


def press(snap: Snapshot, element_id: int, name: str, driver=None) -> PressResult:
    """Press control `element_id` of `snap`, if it is still the one called `name`."""
    element = next((e for e in snap.elements if e.id == element_id), None)
    if element is None:
        return PressResult(False, f"{CHANGED} there is no #{element_id} in the current list")
    if _clean(name).casefold() != element.name.casefold():
        return PressResult(False, f'{CHANGED} #{element_id} is "{element.name}", not "{_clean(name)}"')
    label = f"{element.kind} '{element.name}'"
    try:
        driver = driver or _driver()
        now = driver.current(element.handle)
        if (now is None or _clean(now.name).casefold() != element.name.casefold()
                or not now.enabled):
            return PressResult(False, f"{CHANGED} the {label} is no longer there")
        how = driver.activate(element.handle)
        if not how:
            driver.click(*_centre(now.rect))
            return PressResult(True, f"Clicked the {label}")
        after = driver.current(element.handle)
    except Exception as e:
        logger.warning(f"[elements] press failed: {type(e).__name__}: {e}")
        return PressResult(False, f"Failed: could not press the {label}")
    if after and after.state and after.state != now.state:
        return PressResult(True, f"Pressed the {label}, it is now {after.state}", True)
    return PressResult(True, f"Pressed the {label}")


# ─── UI Automation ───────────────────────────────────────────────────────────

_KINDS = {50000: "button", 50002: "checkbox", 50003: "combo", 50004: "edit",
          50005: "link", 50007: "item", 50011: "menu item", 50013: "radio",
          50019: "tab", 50031: "button"}
_P_TYPE, _P_NAME, _P_ENABLED, _P_OFFSCREEN = 30003, 30005, 30010, 30022
_P_HAS_EXPAND, _P_HAS_SELECT, _P_HAS_TOGGLE = 30028, 30036, 30041
_P_EXPAND, _P_SELECTED, _P_TOGGLE = 30070, 30079, 30086
_PROPS = (_P_TYPE, _P_NAME, _P_ENABLED, _P_OFFSCREEN, _P_HAS_EXPAND, _P_HAS_SELECT,
          _P_HAS_TOGGLE, _P_EXPAND, _P_SELECTED, _P_TOGGLE, 30001)
_PATTERN_INVOKE, _PATTERN_EXPAND, _PATTERN_SELECT, _PATTERN_TOGGLE = 10000, 10005, 10010, 10015


class _UIA:
    def __init__(self) -> None:
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as api
        self.api = api
        self.uia = comtypes.client.CreateObject(api.CUIAutomation, interface=api.IUIAutomation)
        self.cache = self.uia.CreateCacheRequest()
        for prop in _PROPS:
            self.cache.AddProperty(prop)

    def _state(self, el) -> str:
        value = el.GetCachedPropertyValue
        if value(_P_HAS_TOGGLE):
            return {0: "off", 1: "on"}.get(value(_P_TOGGLE), "")
        if value(_P_HAS_SELECT) and value(_P_SELECTED):
            return "selected"
        if value(_P_HAS_EXPAND):
            return {0: "collapsed", 1: "expanded"}.get(value(_P_EXPAND), "")
        return ""

    def _raw(self, el) -> "Raw | None":
        kind = _KINDS.get(el.GetCachedPropertyValue(_P_TYPE))
        if not kind:
            return None
        box = el.CachedBoundingRectangle
        return Raw(kind=kind, name=el.GetCachedPropertyValue(_P_NAME) or "",
                   rect=(box.left, box.top, box.right, box.bottom), handle=el,
                   offscreen=bool(el.GetCachedPropertyValue(_P_OFFSCREEN)),
                   enabled=bool(el.GetCachedPropertyValue(_P_ENABLED)),
                   state=self._state(el))

    def read(self, hwnd: int):
        box = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(box))
        found = self.uia.ElementFromHandle(hwnd).FindAllBuildCache(
            self.api.TreeScope_Subtree, self.uia.ControlViewCondition, self.cache)
        raws = [self._raw(found.GetElement(i)) for i in range(found.Length)]
        return (box.left, box.top, box.right, box.bottom), [r for r in raws if r]

    def screen_size(self):
        metrics = ctypes.windll.user32.GetSystemMetrics
        return metrics(0) or 1, metrics(1) or 1

    def hit(self, x: int, y: int, handle) -> bool:
        point = self.api.tagPOINT(x, y)
        node = self.uia.ElementFromPoint(point)
        walker = self.uia.ControlViewWalker
        for _ in range(5):        # the spot is often the text inside a control
            if not node:          # comtypes: a null pointer, not None
                return False
            if self.uia.CompareElements(node, handle):
                return True
            node = walker.GetParentElement(node)
        return False

    def container(self, handle) -> str:
        walker = self.uia.ControlViewWalker
        node = walker.GetParentElement(handle)
        for _ in range(4):
            if not node:
                break
            if node.CurrentName:
                return node.CurrentName
            node = walker.GetParentElement(node)
        return ""

    def current(self, handle) -> "Raw | None":
        try:
            return self._raw(handle.BuildUpdatedCache(self.cache))
        except Exception:         # the control is gone
            return None

    def activate(self, handle) -> str:
        """Press through the first pattern offered; "" if none is."""
        for pattern, interface, method in (
            (_PATTERN_TOGGLE, "IUIAutomationTogglePattern", "Toggle"),
            (_PATTERN_SELECT, "IUIAutomationSelectionItemPattern", "Select"),
            (_PATTERN_INVOKE, "IUIAutomationInvokePattern", "Invoke"),
            (_PATTERN_EXPAND, "IUIAutomationExpandCollapsePattern", "Expand"),
        ):
            unknown = handle.GetCurrentPattern(pattern)
            if unknown:
                getattr(unknown.QueryInterface(getattr(self.api, interface)), method)()
                return method.lower()
        return ""

    def click(self, x: int, y: int) -> None:
        from .vision.agent import mouse_click
        mouse_click(x, y)


def _driver() -> _UIA:
    return _UIA()
