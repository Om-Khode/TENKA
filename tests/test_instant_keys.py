"""test_instant_keys.py — plain key commands skip the vision loop.

All-stub: no key is ever sent and no window is focused. The one test that reads
the real window list only reads it.

Run: py -3.11 -m pytest tests/test_instant_keys.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from assistant import regex_router as rr
from assistant.automation import quick_keys as qk

# ─── The phrases ─────────────────────────────────────────────────────────────

ACCEPTED = [
    ("scroll down", "pagedown"),
    ("scroll down on this page", "pagedown"),
    ("scroll down a bit", "pagedown"),
    ("can you scroll down please", "pagedown"),
    ("page down", "pagedown"),
    ("scroll up", "pageup"),
    ("scroll the page up", "pageup"),
    ("scroll to the top", "ctrl+home"),
    ("scroll top", "ctrl+home"),
    ("scroll bottom", "ctrl+end"),
    ("go to the bottom of the page", "ctrl+end"),
    ("next tab", "ctrl+tab"),
    ("switch to the previous tab", "ctrl+shift+tab"),
    ("new tab", "ctrl+t"),
    ("open a new tab", "ctrl+t"),
    ("close tab", "ctrl+w"),
    ("close this tab", "ctrl+w"),
    ("go back", "alt+left"),
    ("go forward", "alt+right"),
    ("refresh the page", "f5"),
    ("reload", "f5"),
    ("zoom in", "ctrl+="),
    ("zoom out", "ctrl+-"),
    ("press enter", "enter"),
    ("press the escape key", "escape"),
    ("press tab", "tab"),
    ("press spacebar", "space"),
]

REJECTED = [
    "scroll down and click login",
    "scroll down until you see the price",
    "scroll down in the settings window",
    "close the youtube tab",
    "close all tabs",
    "open a new tab for github",
    "go back to the previous track",
    "refresh my memory",
    "press the red button",
    "press enter and send it",
    "don't scroll down",
    "scroll",
    "next",
    "tab",
]


@pytest.mark.parametrize("text,keys", ACCEPTED)
def test_a_plain_key_phrase_is_recognised(text, keys):
    assert rr.key_command(text) == keys


@pytest.mark.parametrize("text", REJECTED)
def test_anything_with_more_to_it_is_left_alone(text):
    assert rr.key_command(text) is None


@pytest.mark.parametrize("text", ["scroll down on this page", "open a new tab", "go back"])
def test_pre_route_sends_it_to_computer_task_without_a_model(text):
    result = rr.pre_route(text)
    assert result.intent == "computer_task" and result.params["goal"] == text


def test_no_intent_was_added_and_the_capability_is_unchanged():
    from assistant import config
    from assistant.core.capabilities import Capability
    from assistant.core.intent_capabilities import REQUIRED_CAPABILITY
    assert len(config.INTENTS) == 41
    assert REQUIRED_CAPABILITY["computer_task"] == Capability.EXECUTE


# ─── Which window gets the keys ──────────────────────────────────────────────


def win(hwnd, **kw):
    return qk.Window(hwnd, **{"title": "zz", "cls": "zzclass", **kw})


def test_the_window_in_front_is_used_when_it_is_not_ours():
    assert qk.pick_target([win(1), win(2, topmost=True)], foreground=2).hwnd == 2


def test_with_our_own_window_in_front_the_next_real_one_is_used():
    windows = [
        win(1, own=True, topmost=True),       # the notch, where it was typed
        win(2, visible=False),
        win(3, minimized=True),
        win(4, cloaked=True),
        win(5, topmost=True),                 # an overlay or the taskbar
        win(6, tool=True),
        win(7, title=""),
        win(8, cls="Progman"),                # the desktop
        win(9),
        win(10),
    ]
    assert qk.pick_target(windows, foreground=1).hwnd == 9


def test_no_suitable_window_is_none():
    assert qk.pick_target([win(1, own=True)], foreground=1) is None


def test_the_real_window_list_can_be_read():
    windows, _ = qk.list_windows()
    assert windows, "walked nothing"
    assert all(isinstance(w, qk.Window) for w in windows)


# ─── Sending ─────────────────────────────────────────────────────────────────


def send(keys="pagedown", target=True, focused=True, aborted=False, dialog=None, sent="ok"):
    calls = []

    async def focus(hwnd):
        calls.append(("focus", hwnd))
        return focused

    def press(k):
        calls.append(("press", k))
        return "Failed: zz" if sent != "ok" else f"Pressed key: {k}"

    windows = ([win(7, exe="firefox.exe")] if target else [], 7)
    with patch.object(qk, "list_windows", lambda: windows), \
            patch.object(qk, "bring_to_front", focus), \
            patch.object(qk, "_press", press), \
            patch.object(qk, "_aborted", lambda: aborted), \
            patch.object(qk, "waiting_dialog", lambda: dialog):
        return asyncio.run(qk.run(keys)), calls


def test_the_keys_are_pressed_once_in_the_focused_window():
    reply, calls = send("ctrl+shift+tab")
    assert calls == [("focus", 7), ("press", "ctrl+shift+tab")]
    assert reply == "Pressed Ctrl+Shift+Tab."


@pytest.mark.parametrize("kwargs", [{"target": False}, {"focused": False}, {"aborted": True}])
def test_nothing_is_pressed_without_a_focused_window_or_after_abort(kwargs):
    reply, calls = send(**kwargs)
    assert not [c for c in calls if c[0] == "press"]
    assert not reply.startswith("Pressed")


@pytest.mark.parametrize("kwargs", [{"target": False}, {"focused": False}, {"sent": "no"}])
def test_a_failure_reads_as_one_to_the_planner(kwargs):
    from assistant.actions.planner.planner import _step_failed
    assert _step_failed(send(**kwargs)[0])


def test_finding_no_window_logs_why_each_one_was_passed_over(caplog):
    with caplog.at_level("INFO", logger="quick_keys"), \
            patch.object(qk, "list_windows", lambda: ([win(1, own=True, title="secret")], 1)):
        asyncio.run(qk.run("f5"))
    assert "own" in caplog.text and "zzclass" in caplog.text
    assert "secret" not in caplog.text          # titles stay out of the log


def test_a_dialog_left_open_is_reported():
    from assistant.automation import outcome
    reply, _ = send("ctrl+w", dialog="Save changes?")
    assert outcome.waiting_on(reply) == "Save changes?"


# ─── The handler ─────────────────────────────────────────────────────────────


def handle(goal):
    from assistant.actions import da_handlers
    from assistant.automation import vision
    seen = []

    async def fake_keys(keys):
        seen.append(("keys", keys))
        return "Pressed."

    async def fake_vision(**kw):
        seen.append(("vision", kw["goal"]))
        return "vision"

    with patch.object(qk, "run", fake_keys), \
            patch.object(vision, "run_computer_task", fake_vision):
        reply = asyncio.run(da_handlers.handle_computer_task({"goal": goal}, ""))
    return reply, seen


def test_a_key_command_never_reaches_the_vision_loop():
    assert handle("scroll down") == ("Pressed.", [("keys", "pagedown")])


def test_a_longer_goal_still_reaches_the_vision_loop():
    _, seen = handle("scroll down and click login")
    assert seen == [("vision", "scroll down and click login")]


@pytest.mark.parametrize("keys_reply", ["Pressed Page Down.",
                                        "I couldn't find a window to send that to."])
def test_the_reply_is_spoken(keys_reply):
    """main.py leaves computer_task replies to the handler to speak."""
    from assistant.actions import da_handlers
    from assistant.io.audio import tts
    spoken = []

    class Bridge:
        def __getattr__(self, name):
            async def noop(*a, **k):
                return None
            return noop

    async def fake_keys(keys):
        return keys_reply

    async def fake_speak(text, bridge=None, *a, **k):
        spoken.append(text)

    with patch.object(qk, "run", fake_keys), patch.object(tts, "speak", fake_speak):
        asyncio.run(da_handlers.handle_computer_task({"goal": "scroll down"}, "", bridge=Bridge()))
    assert spoken == [keys_reply]


# ─── Which window is TENKA's own console ─────────────────────────────────────


def windows_seen(console):
    """`list_windows` over two fake windows: an editor (222) and a console
    window (333). `console` is what Windows hands back as TENKA's console."""
    class User32:
        def EnumWindows(self, callback, _):
            for h in (222, 333):
                callback(h, 0)
            return 1

        def GetAncestor(self, hwnd, _flag):
            return 222 if hwnd == 111 else hwnd     # 111: a terminal's hidden stand-in

        def GetWindowThreadProcessId(self, hwnd, pid):
            pid._obj.value = hwnd
            return 1

        def GetWindowTextW(self, hwnd, buffer, _n):
            buffer.value = "zz"

        GetClassNameW = GetWindowTextW
        IsWindowVisible = lambda self, h: True
        IsIconic = lambda self, h: False
        GetWindowLongW = lambda self, h, i: 0
        GetForegroundWindow = lambda self: 222

    with patch.object(qk, "_console_window", lambda: console), \
            patch.object(qk, "_own_process", lambda pid: False), \
            patch.object(qk, "_cloaked", lambda h: 0), \
            patch.object(qk, "_exe", lambda u, h: ""):
        windows, _ = qk.list_windows(User32())
    return {w.hwnd: w.own for w in windows}


def test_a_terminal_inside_an_editor_does_not_make_the_editor_ours():
    assert windows_seen(console=111) == {222: False, 333: False}


def test_a_console_window_of_her_own_is_never_a_target():
    assert windows_seen(console=333) == {222: False, 333: True}


# ─── Tab commands belong to the browser ──────────────────────────────────────

TAB_KEYS = ["ctrl+t", "ctrl+w", "ctrl+tab", "ctrl+shift+tab"]


def target_of(keys, windows, foreground):
    focused = []

    async def focus(hwnd):
        focused.append(hwnd)
        return True

    with patch.object(qk, "list_windows", lambda: (windows, foreground)), \
            patch.object(qk, "bring_to_front", focus), \
            patch.object(qk, "_press", lambda k: "ok"), \
            patch.object(qk, "waiting_dialog", lambda: None):
        reply = asyncio.run(qk.run(keys))
    return reply, focused


EDITOR, BROWSER = win(1, exe="zzeditor.exe"), win(2, exe="firefox.exe")


@pytest.mark.parametrize("keys", TAB_KEYS)
def test_a_tab_command_goes_to_the_browser_even_behind_another_window(keys):
    assert target_of(keys, [EDITOR, BROWSER], foreground=1)[1] == [2]


@pytest.mark.parametrize("keys", ["pagedown", "enter", "ctrl+home", "alt+left", "ctrl+="])
def test_every_other_command_stays_with_the_window_in_front(keys):
    assert target_of(keys, [EDITOR, BROWSER], foreground=1)[1] == [1]


def test_the_browser_in_front_wins_over_one_higher_in_the_list():
    other = win(3, exe="chrome.exe")
    assert target_of("ctrl+t", [other, BROWSER], foreground=2)[1] == [2]


def test_a_tab_command_with_no_browser_presses_nothing_and_says_so():
    reply, focused = target_of("ctrl+t", [EDITOR], foreground=1)
    assert focused == [] and reply == "I couldn't find a browser window."


def test_which_programs_are_browsers_is_data():
    from assistant.core.known_apps import APP_FACTS, KNOWN_APPS, AppEntry, AppFacts
    odd = win(4, exe="zzsurf.exe")
    with patch.dict(KNOWN_APPS, {"zzsurf": AppEntry("browser", [])}), \
            patch.dict(APP_FACTS, {"zzsurf": AppFacts(exe="zzsurf.exe")}):
        assert target_of("ctrl+t", [EDITOR, odd], foreground=1)[1] == [4]
    assert target_of("ctrl+t", [EDITOR, odd], foreground=1)[1] == []


def test_every_listed_browser_says_which_program_it_is():
    from assistant.core.known_apps import APP_FACTS, get_apps_by_category
    browsers = get_apps_by_category("browser")
    assert browsers and all(APP_FACTS[n].exe for n in browsers)
