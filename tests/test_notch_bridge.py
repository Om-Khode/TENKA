# tests/test_notch_bridge.py
"""The Qt notch: its bridge, its QML and its window rules.

Run with:  py -3.11 -m pytest tests/test_notch_bridge.py -v

Everything runs on Qt's offscreen platform with the software renderer: no
window reaches the desktop, nothing takes focus, nothing is clicked. The one
child process started here runs offscreen too.
"""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

import shiboken6
from PySide6.QtCore import QEventLoop, QObject, QRect, Qt, QTimer, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent

from assistant.io.overlay import bridge as bridge_mod
from assistant.io.overlay import host as host_mod
from assistant.io.overlay.bridge import MAX_MESSAGES, NotchBridge
from assistant.io.overlay.host import NotchHost, load, resolve_position
from assistant.io.overlay.ipc import encode, parse_event

MARKER = "MARKER-7f3a-hunter2"


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def pump(ms=30):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


@pytest.fixture
def bridge(app):
    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    return b


class FakeForeground:
    """Stands in for the Win32 foreground calls: no real window is touched."""

    def __init__(self):
        self.current = None
        self.alive = set()
        self.calls = []

    def get_foreground(self):
        return self.current

    def is_window(self, hwnd):
        return hwnd in self.alive

    def set_foreground(self, hwnd):
        self.calls.append(("set", hwnd))
        self.current = hwnd
        return True

    def deactivate(self, own):
        self.calls.append(("deactivate", own))
        self.current = None


class FakePointer:
    """Stands in for the mouse-button poll: the real mouse is never read."""

    def __init__(self):
        self.presses = []           # positions of presses not yet polled
        self.pos = None
        self.polls = 0
        self.resets = 0

    def press(self, pos):
        self.presses.append(pos)

    def reset(self):
        """As the real one: a press already made is not a new one."""
        self.resets += 1
        self.presses.clear()

    def pressed(self):
        self.polls += 1
        if self.presses:
            self.pos = self.presses.pop(0)
            return True
        return False

    def position(self):
        return self.pos


@pytest.fixture
def notch(app):
    """A loaded notch: (bridge, window, host, warnings). Offscreen."""
    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    engine, win, warnings = load(b)
    assert win is not None, warnings
    host = NotchHost(host_mod.QGuiApplication.instance(), b, win,
                     foreground=FakeForeground(), pointer=FakePointer())
    b.reducedMotion = True          # no animations: geometry settles at once
    host.start()
    pump()
    yield b, win, host, warnings
    win.close()
    host.stop_win.close()
    del host, engine
    pump()


def ev(b, **e):
    b.apply(e)


def qml_state(b) -> str:
    """Everything the bridge hands QML, as one string."""
    return json.dumps({
        "rows": b.chat_rows(), "cards": b.cards, "card": b.card,
        "confirm": b.confirmCard, "reply": b.replyText,
        "transcript": b.transcript, "status": b.statusText, "detail": b.detail,
    }, default=str)


# ─── Incoming events ─────────────────────────────────────────────────────────

def test_status_sets_phase_label_and_progress(bridge):
    ev(bridge, type="status", phase="CLICKING", detail="Send", step=[2, 5])
    assert bridge.phase == "working"
    assert bridge.statusText == "Clicking · Send · 40%"
    assert bridge.progress == 40
    ev(bridge, type="status", phase="LISTENING", detail="", step=None)
    assert (bridge.phase, bridge.progress) == ("listening", -1)
    ev(bridge, type="status", phase="SOMETHING_NEW")
    assert bridge.phase == "working", "an unknown phase is shown as work"


def test_every_status_phase_is_known_to_the_pipe_and_drawn_by_the_notch():
    """Parity with the old pill: each phase TENKA can announce has its own
    look in the notch, and the pipe accepts it without a warning."""
    from assistant.io.overlay.ipc import KNOWN_PHASES
    from assistant.io.status_broadcaster import StatusPhase
    phases = {p.value for p in StatusPhase}
    assert phases == KNOWN_PHASES
    assert phases == set(bridge_mod.PHASES)
    for phase in phases:
        assert parse_event(encode({"type": "status", "phase": phase})).warning is None


def test_idle_after_work_flashes_done_and_stopped_suppresses_it(bridge):
    ev(bridge, type="status", phase="CLICKING")
    ev(bridge, type="status", phase="IDLE")
    assert bridge.phase == "done"
    bridge._end_flash()
    assert bridge.phase == "ready"

    ev(bridge, type="status", phase="TYPING")
    ev(bridge, type="status", phase="STOPPED")
    ev(bridge, type="status", phase="IDLE")
    assert bridge.phase == "stopped", "an IDLE after Stop must not become Done"
    bridge._end_flash()
    assert bridge.phase == "ready"

    ev(bridge, type="status", phase="SPEAKING")
    ev(bridge, type="status", phase="IDLE")
    assert bridge.phase == "ready", "speech is not a task: no Done flash"


def test_user_said_adds_my_row_and_opens_the_activity_card(bridge):
    ev(bridge, type="user_said", text="hello there")
    assert bridge.chat_rows()[-1]["who"] == "me"
    assert bridge.chat_rows()[-1]["body"] == "hello there"
    assert bridge.mode == "activity" and bridge.transcript == "hello there"


def test_reply_pieces_build_one_message_and_the_final_replaces_them(bridge):
    ev(bridge, type="reply", text="First sentence.", reply_id="r1", final=False)
    ev(bridge, type="reply", text="Second one.", reply_id="r1", final=False)
    rows = [r for r in bridge.chat_rows() if r["who"] == "tenka"]
    assert [r["body"] for r in rows] == ["First sentence. Second one."]
    assert bridge.replyText == "First sentence. Second one."
    ev(bridge, type="reply", text="First sentence. Second one, final.",
       reply_id="r1", final=True)
    rows = [r for r in bridge.chat_rows() if r["who"] == "tenka"]
    assert [r["body"] for r in rows] == ["First sentence. Second one, final."]
    ev(bridge, type="reply", text="Another.", reply_id="r2", final=True)
    assert len([r for r in bridge.chat_rows() if r["who"] == "tenka"]) == 2


def test_lock_collapses_and_gives_up_the_keyboard(bridge):
    wanted = []
    bridge.focusWanted.connect(wanted.append)
    bridge.open()
    bridge.wantFocus(True)
    assert bridge.mode == "expanded" and wanted == [True]
    ev(bridge, type="lock", locked=True)
    assert bridge.locked and bridge.mode == "pill"
    assert wanted == [True, False]
    bridge.open()
    assert bridge.mode == "pill", "a locked notch does not open"
    ev(bridge, type="user_said", text="x")
    assert bridge.mode == "pill"
    ev(bridge, type="lock", locked=False)
    assert not bridge.locked


def test_secrets_never_reach_chat_or_cards(bridge):
    ev(bridge, type="secret", card_id="secret:1", kind="recovery_phrase",
       title="Your recovery key", body=MARKER, forbidden_dirs=["C:/x"])
    ev(bridge, type="ask_secret", card_id="ask:1", title="Recovery phrase")
    assert bridge.privateCount == 2
    assert MARKER not in qml_state(bridge)
    assert bridge.chat_rows() == []
    # Only a bodiless way in; the secret itself is the private tab's alone.
    assert {c["kind"] for c in bridge.cards} == {"private"}
    assert {c["body"] for c in bridge.cards} == {bridge_mod.PRIVATE_HINT}
    assert bridge.private_cards()["secret:1"]["body"] == MARKER
    ev(bridge, type="close_card", card_id="secret:1", reason="done")
    ev(bridge, type="close_card", card_id="ask:1", reason="done")
    assert bridge.privateCount == 0


def test_confirm_card_shows_only_its_declared_answers(bridge):
    ev(bridge, type="confirm", card_id="pending:destructive:1",
       prompt="Delete it?", answers=["confirm", "cancel"])
    card = bridge.card
    assert card["kind"] == "confirm" and card["title"] == "Delete it?"
    assert [a["text"] for a in card["answers"]] == ["confirm", "cancel"]
    assert bridge.phase == "attention"
    ev(bridge, type="confirm", card_id="pending:x:1", prompt="?", answers=[])
    assert "pending:x:1" not in [c["card_id"] for c in bridge.cards], \
        "a question with no answers gets no buttons"
    ev(bridge, type="close_card", card_id="pending:destructive:1", reason="answered")
    assert bridge.card == {} and bridge.phase == "ready"


def test_notice_becomes_a_card_and_a_chat_row(bridge):
    ev(bridge, type="notice", kind="attention", title="Voice unavailable",
       body="Speech could not start.")
    assert bridge.card["title"] == "Voice unavailable"
    assert bridge.phase == "attention" and bridge.mode == "activity"
    assert bridge.chat_rows()[-1]["who"] == "notice"
    bridge.dismiss(bridge.card["card_id"])
    assert bridge.card == {} and bridge.mode == "pill"


@pytest.mark.parametrize("notice_first", [True, False])
def test_a_notice_and_a_reply_with_the_same_text_show_once(bridge, notice_first):
    notice = dict(type="notice", kind="reminder", title="Reminder", body="Call  Mira.")
    reply = dict(type="reply", text="call mira.", reply_id="r9", final=True)
    for e in ((notice, reply) if notice_first else (reply, notice)):
        bridge.apply(e)
    rows = bridge.chat_rows()
    assert len(rows) == 1, rows
    assert rows[0]["who"] == "notice" and rows[0]["title"] == "Reminder"
    assert len(bridge.cards) == 1


def test_different_texts_are_both_shown(bridge):
    ev(bridge, type="notice", kind="reminder", title="Reminder", body="Call Mira.")
    ev(bridge, type="reply", text="Something else.", reply_id="r", final=True)
    assert len(bridge.chat_rows()) == 2


def test_settings_prefs_mic_and_save_results_are_kept_as_data(bridge):
    rows = [{"key": "made_up_key", "label": "Made up", "control": "toggle",
             "value": True}]
    ev(bridge, type="settings", rows=rows)
    assert bridge.settings == rows
    ev(bridge, type="save_result", key="made_up_key", saved=False,
       reason="no", needs_restart=False)
    assert bridge.lastSave["saved"] is False
    ev(bridge, type="prefs", position={"x": 5, "y": 6}, autohide=True)
    assert bridge.position == {"x": 5, "y": 6} and bridge.autohide
    ev(bridge, type="mic_state", on=True)
    assert bridge.micOn


def test_unknown_and_cmd_events_change_nothing(bridge):
    before = qml_state(bridge)
    ev(bridge, type="cmd", cmd="ping")
    ev(bridge, type="no_such_type")
    assert qml_state(bridge) == before


def test_message_history_is_capped(bridge):
    for i in range(MAX_MESSAGES + 50):
        ev(bridge, type="user_said", text=f"m{i}")
    rows = bridge.chat_rows()
    assert len(rows) == MAX_MESSAGES
    assert rows[-1]["body"] == f"m{MAX_MESSAGES + 49}" and rows[0]["body"] == "m50"


def test_autohide_hides_only_an_idle_empty_pill(bridge):
    assert bridge.shown
    ev(bridge, type="prefs", position="top_center", autohide=True)
    assert not bridge.shown
    ev(bridge, type="status", phase="THINKING")
    assert bridge.shown
    ev(bridge, type="status", phase="IDLE")
    bridge._end_flash()
    assert not bridge.shown
    ev(bridge, type="lock", locked=True)
    assert bridge.shown, "Stop must stay reachable while locked"


# ─── Outgoing ────────────────────────────────────────────────────────────────

def test_typed_text_goes_out_as_plain_chat(bridge):
    bridge.sendChat("  hello  ")
    bridge.sendChat("   ")
    assert bridge.sent == [{"type": "chat", "text": "hello"}]


def test_a_card_button_sends_its_exact_answer_and_card_id_once(bridge):
    ev(bridge, type="confirm", card_id="pending:destructive:3",
       prompt="Delete?", answers=["confirm", "cancel"])
    bridge.answer("pending:destructive:3", "yes")          # not declared
    bridge.answer("pending:other:1", "confirm")            # not this card
    assert bridge.sent == []
    bridge.answer("pending:destructive:3", "confirm")
    bridge.answer("pending:destructive:3", "cancel")       # already answered
    assert bridge.sent == [{"type": "chat", "text": "confirm",
                            "card_id": "pending:destructive:3"}]
    # Re-asked in place: the buttons work again.
    ev(bridge, type="confirm", card_id="pending:destructive:3",
       prompt="Which one?", answers=["confirm", "cancel"])
    bridge.answer("pending:destructive:3", "cancel")
    assert bridge.sent[-1]["text"] == "cancel"


def test_locked_blocks_everything_but_stop(bridge, app):
    ev(bridge, type="confirm", card_id="pending:q:1", prompt="?", answers=["yes"])
    ev(bridge, type="lock", locked=True)
    bridge.sendChat("hi")
    bridge.toggleMic()                       # would open the mic
    bridge.answer("pending:q:1", "yes")
    bridge.setValue("some_key", 1)
    bridge.dragged(10, 10)
    pump(bridge_mod.SET_DEBOUNCE_MS + 100)
    assert bridge.sent == []
    bridge.stop()
    assert bridge.sent == [{"type": "stop"}]
    # Closing a microphone is always allowed.
    ev(bridge, type="mic_state", on=True)
    bridge.toggleMic()
    assert bridge.sent[-1] == {"type": "mic", "on": False}


def test_unlocked_the_same_actions_go_out(bridge, app):
    ev(bridge, type="confirm", card_id="pending:q:1", prompt="?", answers=["yes"])
    bridge.sendChat("hi")
    bridge.toggleMic()
    bridge.answer("pending:q:1", "yes")
    bridge.setValue("some_key", 1)
    bridge.dragged(10, 20)
    pump(bridge_mod.SET_DEBOUNCE_MS + 100)
    assert [e["type"] for e in bridge.sent] == ["chat", "mic", "chat",
                                                "set_position", "set"]


def test_mic_button_follows_mic_state_not_the_press(bridge):
    bridge.toggleMic()
    bridge.toggleMic()
    assert bridge.sent == [{"type": "mic", "on": True}] * 2
    assert not bridge.micOn
    ev(bridge, type="mic_state", on=True)
    bridge.toggleMic()
    assert bridge.sent[-1] == {"type": "mic", "on": False}


def test_a_dragged_slider_is_debounced_to_its_latest_value(bridge, app):
    for v in range(20):
        bridge.setValue("speed", v / 10)
    assert bridge.sent == []
    pump(bridge_mod.SET_DEBOUNCE_MS + 100)
    assert bridge.sent == [{"type": "set", "key": "speed", "value": 1.9, "seq": 1}]


# ─── QML ─────────────────────────────────────────────────────────────────────

QML_FILES = sorted((Path(host_mod.QML_DIR)).glob("*.qml"))


def test_every_qml_file_compiles_without_errors(notch):
    b, win, host, warnings = notch
    assert QML_FILES, "walked nothing"
    engine = host_mod.QQmlApplicationEngine()
    engine.rootContext().setContextProperty("notch", b)
    for path in QML_FILES:
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
        assert component.status() == QQmlComponent.Ready, \
            (path.name, [e.toString() for e in component.errors()])
    assert warnings == []


def _drive_every_state(b):
    steps = [
        dict(type="status", phase="LISTENING"),
        dict(type="user_said", text="remind me"),
        dict(type="status", phase="THINKING", detail="checking"),
        dict(type="reply", text="Sure.", reply_id="a", final=False),
        dict(type="status", phase="SPEAKING"),
        dict(type="reply", text="Sure thing.", reply_id="a", final=True),
        dict(type="notice", kind="done", title="Done", body="It finished."),
        dict(type="confirm", card_id="pending:q:1", prompt="Sure?", answers=["yes", "no"]),
        dict(type="status", phase="CLICKING", detail="Send", step=[1, 3]),
        dict(type="lock", locked=True),
        dict(type="lock", locked=False),
        dict(type="mic_state", on=True),
        dict(type="close_card", card_id="pending:q:1", reason="answered"),
        dict(type="status", phase="IDLE"),
    ]
    for e in steps:
        b.apply(e)
        pump(5)
    b.open()
    pump(5)
    b.apply(dict(type="status", phase="THINKING"))
    b.apply(dict(type="confirm", card_id="pending:q:2", prompt="Again?", answers=["yes"]))
    pump(5)
    b.collapse()
    pump(5)


def test_driving_every_state_raises_no_qml_warning(notch):
    b, win, host, warnings = notch
    _drive_every_state(b)
    assert warnings == []


def test_the_mask_is_the_visible_shape(notch):
    b, win, host, _ = notch
    for action in (lambda: None, b.open,
                   lambda: b.apply(dict(type="user_said", text="x")), b.collapse):
        action()
        pump()
        shell = win.property("shellRect").toRect()
        assert shell.width() > 0
        assert win.mask().boundingRect() == shell.adjusted(-1, -1, 1, 1)
        assert win.mask().rectCount() == 1


def test_while_locked_only_the_stop_button_takes_clicks(notch):
    b, win, host, _ = notch
    stop_win = host.stop_win
    assert not (win.flags() & Qt.WindowTransparentForInput)
    assert not stop_win.isVisible()
    b.apply(dict(type="status", phase="CLICKING"))
    b.apply(dict(type="lock", locked=True))
    pump()
    assert b.mode == "pill"
    assert win.flags() & Qt.WindowTransparentForInput, \
        "the notch must let automation clicks through while locked"
    assert stop_win.isVisible()
    assert not (stop_win.flags() & Qt.WindowTransparentForInput)
    stop = win.property("stopRect").toRect()
    assert stop.size().width() == 58 and stop.size().height() == 24
    assert stop_win.geometry() == QRect(win.position() + stop.topLeft(), stop.size())
    shell = win.property("shellRect").toRect()
    assert shell.contains(stop), "Stop sits inside the collapsed pill"
    b.apply(dict(type="lock", locked=False))
    pump()
    assert not (win.flags() & Qt.WindowTransparentForInput)
    assert not stop_win.isVisible()


def test_the_window_takes_focus_only_for_a_text_field(notch):
    b, win, host, _ = notch
    assert win.flags() & Qt.WindowDoesNotAcceptFocus
    assert host.stop_win.flags() & Qt.WindowDoesNotAcceptFocus
    b.wantFocus(True)                     # collapsed: no text field to type in
    assert win.flags() & Qt.WindowDoesNotAcceptFocus
    b.open()
    b.wantFocus(True)
    assert not (win.flags() & Qt.WindowDoesNotAcceptFocus)
    b.collapse()
    assert win.flags() & Qt.WindowDoesNotAcceptFocus
    b.open()
    b.wantFocus(True)
    b.apply(dict(type="lock", locked=True))
    assert win.flags() & Qt.WindowDoesNotAcceptFocus


def _find_in_scene(win, name):
    """Objects named `name` under any item of the scene. Delegates have a
    visual parent but often no QObject parent, so `findChildren` on the
    window alone misses them."""
    found, stack, seen = [], [win.contentItem()], []
    while stack:
        item = stack.pop()
        seen.append(item)
        found += [o for o in item.findChildren(QObject, name)
                  if shiboken6.isValid(o) and o not in found]
        stack.extend(item.childItems())
    return [(o.property("running"), o) for o in found]


def test_reduced_motion_stops_the_thinking_dots(notch):
    b, win, host, _ = notch
    b.open()
    b.apply(dict(type="status", phase="THINKING"))
    pump()
    anims = _find_in_scene(win, "dotAnim")
    assert len(anims) == 3, "walked nothing"
    assert not any(running for running, _ in anims)
    b.reducedMotion = False
    pump()
    anims = _find_in_scene(win, "dotAnim")
    assert len(anims) == 3 and all(running for running, _ in anims)


# ─── Position ────────────────────────────────────────────────────────────────

PRIMARY = QRect(0, 0, 1920, 1040)
SCREENS = [QRect(0, 0, 1920, 1080)]


def test_presets_sit_at_the_top_of_the_primary_screen():
    assert resolve_position("top_left", SCREENS, PRIMARY, 560) == (0, 0, "left")
    assert resolve_position("top_center", SCREENS, PRIMARY, 560) == (680, 0, "center")
    assert resolve_position("top_right", SCREENS, PRIMARY, 560) == (1360, 0, "right")
    assert resolve_position("nonsense", SCREENS, PRIMARY, 560) == (680, 0, "center")


def test_a_dragged_position_on_a_screen_is_kept():
    assert resolve_position({"x": 100, "y": 300}, SCREENS, PRIMARY, 560) == (100, 300, "center")
    second = SCREENS + [QRect(-1280, 0, 1280, 1024)]
    assert resolve_position({"x": -900, "y": 0}, second, PRIMARY, 560) == (-900, 0, "center")


def test_a_saved_position_outside_every_screen_falls_back_to_top_centre():
    for pref in ({"x": -900, "y": 0}, {"x": 5000, "y": 10}, {"x": 100, "y": 2000}):
        assert resolve_position(pref, SCREENS, PRIMARY, 560) == (680, 0, "center")


def test_the_host_applies_prefs_and_off_screen_returns_to_top_centre(notch):
    b, win, host, _ = notch
    avail = QGuiApplication.primaryScreen().availableGeometry()
    centre_x = avail.left() + (avail.width() - win.width()) // 2
    b.apply(dict(type="prefs", position={"x": 99999 // 4, "y": 20000}, autohide=False))
    pump()
    assert (win.x(), win.y()) == (centre_x, avail.top())
    b.apply(dict(type="prefs", position="top_left", autohide=False))
    pump()
    assert win.x() == avail.left() and b.place == "left"


def test_a_drag_saves_the_position_and_the_echo_changes_nothing(notch):
    b, win, host, _ = notch
    b.dragged(40, 30)
    pump()
    assert b.sent[-1] == {"type": "set_position", "value": {"x": 40, "y": 30}}
    assert (win.x(), win.y()) == (40, 30) and b.place == "center"
    b.apply(dict(type="prefs", position={"x": 40, "y": 30}, autohide=False))
    pump()
    assert (win.x(), win.y()) == (40, 30)


# ─── The child process ───────────────────────────────────────────────────────

def test_the_qt_child_says_ready_draws_offscreen_and_quits(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
               DEBUG_LOG="false")
    proc = subprocess.Popen([sys.executable, "-m", "assistant.io.overlay"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    try:
        first = proc.stdout.readline()
        assert parse_event(first).event == {"v": 3, "type": "ready"}
        for e in ({"type": "status", "phase": "THINKING"},
                  {"type": "reply", "text": MARKER, "reply_id": "r", "final": True},
                  {"type": "secret", "card_id": "c", "kind": "k", "title": MARKER,
                   "body": MARKER, "forbidden_dirs": []},
                  {"type": "cmd", "cmd": "quit"}):
            proc.stdin.write(encode(e))
        proc.stdin.flush()
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    assert "cannot start" not in err, "the Qt notch did not start"
    assert MARKER not in out and MARKER not in err
    for line in out.splitlines():
        assert parse_event(line).ok, "stdout carries protocol lines only"


def test_without_qt_the_child_says_so_and_exits_unavailable(monkeypatch, capsys):
    import assistant.io.overlay.__main__ as child
    from assistant.io.overlay.ipc import EXIT_UNAVAILABLE
    monkeypatch.setitem(sys.modules, "assistant.io.overlay.host", None)
    said = []
    monkeypatch.setattr(child, "_say", said.append)
    assert child._run_gui() == EXIT_UNAVAILABLE
    err = capsys.readouterr().err
    assert "The notch cannot start" in err and "TENKA keeps running" in err
    assert "PySide6-Essentials" in err, "a missing Qt says what to install"
    assert said == [], "nothing is said on the pipe: no `ready`"


def test_a_window_that_will_not_load_says_why_and_exits_unavailable(monkeypatch, capsys):
    import assistant.io.overlay.__main__ as child
    from assistant.io.overlay.ipc import EXIT_UNAVAILABLE

    def broken(say):
        raise host_mod.NotchUnavailable("the notch window did not load (1 QML errors)")
    monkeypatch.setattr(host_mod, "run_notch", broken)
    assert child._run_gui() == EXIT_UNAVAILABLE
    err = capsys.readouterr().err
    assert "did not load" in err and "TENKA keeps running" in err
    assert "PySide6" not in err and "install" not in err, (
        "Qt is installed: installing it is not the advice")


def test_the_tk_pill_is_gone():
    """The notch replaced it; nothing may fall back to, or import, it."""
    import importlib.util
    import assistant.io.overlay.__main__ as child
    for name in ("windows", "theme"):
        assert importlib.util.find_spec(f"assistant.io.overlay.{name}") is None
    assert not hasattr(child, "_run_tk")


# ─── Review round 1 ──────────────────────────────────────────────────────────

MARKUP = "<b>bold</b><img src='http://127.0.0.1:9/x.png'><a href='x'>link</a>"


def _texts_in_scene(win):
    """(textFormat, text) of every item with a `textFormat` property."""
    found, stack, seen = [], [win.contentItem()], []
    while stack:
        item = stack.pop()
        seen.append(item)
        meta = item.metaObject()
        if meta.indexOfProperty("textFormat") >= 0:
            # The enum has no Python converter; ask QML in the item's scope.
            from PySide6.QtQml import QQmlEngine, QQmlExpression
            expr = QQmlExpression(QQmlEngine.contextForObject(item), item,
                                  "textFormat === Text.PlainText ? 0 : textFormat")
            fmt = expr.evaluate()[0]
            assert not expr.hasError(), expr.error().toString()
            found.append((fmt, item.property("text") or ""))
        stack.extend(item.childItems())
    return found


def test_message_text_is_never_parsed_as_markup(notch):
    b, win, host, _ = notch
    b.apply(dict(type="status", phase="CLICKING", detail=MARKUP))
    b.apply(dict(type="user_said", text=MARKUP))
    b.apply(dict(type="reply", text=MARKUP, reply_id="r", final=True))
    b.apply(dict(type="notice", kind="attention", title=MARKUP, body=MARKUP + " again"))
    pump()
    shown = [(fmt, text) for fmt, text in _texts_in_scene(win) if "<b>" in text]
    b.open()
    b.apply(dict(type="confirm", card_id="pending:q:1", prompt=MARKUP + "?", answers=["yes"]))
    pump()
    shown += [(fmt, text) for fmt, text in _texts_in_scene(win) if "<b>" in text]
    assert len(shown) >= 4, "walked nothing"
    assert all(fmt == 0 for fmt, _ in shown), \
        "markup in a message must render literally (Text.PlainText)"


def test_letting_go_of_the_keyboard_gives_the_foreground_back(notch):
    b, win, host, _ = notch
    fg = host._fg
    own = int(win.winId())
    for release in (b.collapse, lambda: b.apply(dict(type="lock", locked=True))):
        b.apply(dict(type="lock", locked=False))
        fg.calls.clear()
        fg.current, fg.alive = 111, {111}
        b.open()
        b.wantFocus(True)
        fg.current = own                        # the notch got the foreground
        release()
        assert fg.calls == [("set", 111)]


def test_the_foreground_is_left_alone_if_the_person_moved_on(notch):
    b, win, host, _ = notch
    fg = host._fg
    fg.current, fg.alive = 111, {111, 222}
    b.open()
    b.wantFocus(True)
    fg.current = 222                            # they clicked somewhere else
    b.collapse()
    assert fg.calls == []


def test_without_a_window_to_return_to_the_notch_lets_go(notch):
    b, win, host, _ = notch
    fg = host._fg
    own = int(win.winId())
    fg.current, fg.alive = 111, set()           # 111 closes meanwhile
    b.open()
    b.wantFocus(True)
    fg.current = own
    b.collapse()
    assert fg.calls == [("deactivate", own)]


def test_anything_failing_before_stdin_is_read_falls_back(monkeypatch):
    said = []

    def boom(*a, **k):
        raise RuntimeError("no GPU")
    monkeypatch.setattr(host_mod, "load", boom)
    with pytest.raises(host_mod.NotchUnavailable):
        host_mod.run_notch(said.append)
    assert said == [], "nothing may be said before the window is up"


def test_the_mask_is_reapplied_after_a_flag_change(notch):
    b, win, host, _ = notch
    # Already showing Stop, so locking does not change the shell's shape:
    # only the flag change can re-apply the mask.
    b.apply(dict(type="status", phase="CLICKING"))
    pump()
    shell = win.property("shellRect")
    calls = []
    host.apply_mask = lambda: calls.append(1)
    b.apply(dict(type="lock", locked=True))
    pump()
    assert win.property("shellRect") == shell
    assert win.flags() & Qt.WindowTransparentForInput
    assert calls, "a style change must be followed by the mask again"


def test_a_drag_that_never_moves_ends_and_saves_nothing(notch):
    from PySide6.QtCore import QMetaObject
    b, win, host, _ = notch
    QMetaObject.invokeMethod(win, "beginDrag")
    assert win.property("dragging")
    pump(3400)
    assert not win.property("dragging")
    win.setPosition(win.x() + 40, win.y())      # a later programmatic move
    pump(400)
    assert not any(e["type"] == "set_position" for e in b.sent)


def test_qml_warnings_are_bounded_and_print_only_where(capsys):
    from PySide6.QtQml import QQmlError
    log = host_mod.QmlWarnings(echo=True)
    errors = []
    for i in range(50):
        e = QQmlError()
        e.setUrl(QUrl.fromLocalFile("C:/x/Notch.qml"))
        e.setLine(i)
        e.setDescription(f"Unable to assign {MARKER}")
        errors.append(e)
    log.take(errors)
    assert len(log) == host_mod.MAX_QML_WARNINGS and log.total == 50
    err = capsys.readouterr().err
    assert MARKER not in err and "Notch.qml:0" in err


def test_a_real_engine_warning_reaches_stderr_only_as_a_location(app, tmp_path, capfd):
    """Through a real QQmlEngine: the engine must not print the warning
    itself (its description can quote a bound value); only file:line is."""
    bad = tmp_path / "Bad.qml"
    bad.write_text("import QtQuick\nItem {\n    property int n: secretIdentifierXYZ + 1\n}\n",
                   encoding="utf-8")
    from PySide6.QtCore import qInstallMessageHandler
    b = NotchBridge()
    # Qt sends the engine's own output through its message handler (stderr
    # with a console, the debugger channel without one), so catch it there.
    qt_messages = []
    previous = qInstallMessageHandler(lambda kind, ctx, msg: qt_messages.append(msg))
    try:
        capfd.readouterr()
        engine, root, warnings = load(b, echo=True, qml=bad)
        pump()
    finally:
        qInstallMessageHandler(previous)
    err = capfd.readouterr().err + "\n".join(qt_messages)
    assert root is not None
    assert warnings.total >= 1 and "secretIdentifierXYZ" in warnings[0], "no warning raised"
    assert "secretIdentifierXYZ" not in err, "the engine printed a warning's description"
    assert "Bad.qml:3" in err
    del engine


# ─── Live test round 1: scrolling, a press elsewhere, the copy message ───────

from PySide6.QtCore import QEvent, QMetaObject, QPoint, QPointF  # noqa: E402
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent  # noqa: E402


def _item(win, name):
    stack = [win.contentItem()]
    while stack:
        item = stack.pop()
        if item.objectName() == name:
            return item
        stack.extend(item.childItems())
    raise AssertionError(f"no {name} in the scene")


def _fill_chat(b, n=40):
    for i in range(n):
        b.apply(dict(type="reply", text=f"line {i} " * (1 + i % 7),
                     reply_id=f"r{i}", final=True))


def _end_y(lst):
    return lst.property("originY") + lst.property("contentHeight") - lst.property("height")


def _wheel(win, item, dy, *, trackpad=False):
    """A real wheel (or trackpad) event, delivered to the offscreen window."""
    centre = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
    glob = QPointF(win.mapToGlobal(centre.toPoint()))
    # A Windows precision touchpad arrives as many small wheel steps, with
    # pixel deltas where the driver gives them; a mouse wheel as notches.
    steps = [(QPoint(0, 20), QPoint(0, 20))] * (dy // 20) if trackpad         else [(QPoint(0, 0), QPoint(0, dy))]
    for pixel, angle in steps:
        event = QWheelEvent(centre, glob, pixel, angle, Qt.NoButton,
                            Qt.NoModifier, Qt.NoScrollPhase, False)
        _clock[0] += 16                         # Flickable reads the timing
        event.setTimestamp(_clock[0])
        QGuiApplication.sendEvent(win, event)
        pump(5)
    pump(500)                                   # let any smooth scroll finish


_clock = [100000]


def _mouse(win, kind, pos, buttons):
    button = Qt.LeftButton if kind != QEvent.MouseMove else Qt.NoButton
    QGuiApplication.sendEvent(win, QMouseEvent(
        kind, pos, QPointF(win.mapToGlobal(pos.toPoint())), button, buttons,
        Qt.NoModifier))


@pytest.fixture
def chat(notch):
    """An expanded notch with a chat taller than the list, at its end."""
    b, win, host, warnings = notch
    b.open()
    _fill_chat(b)
    pump(120)
    lst = _item(win, "chatList")
    assert lst.property("contentHeight") > 3 * lst.property("height"), "no scrolling"
    assert lst.property("atEnd") and lst.property("contentY") == pytest.approx(_end_y(lst), abs=1)
    return b, win, host, lst, warnings


_ARRIVALS = [
    dict(type="reply", text="A new message.", reply_id="new", final=True),
    dict(type="reply", text="A piece", reply_id="stream", final=False),
    dict(type="reply", text="and another piece.", reply_id="stream", final=False),
    dict(type="status", phase="THINKING", detail="checking"),
    dict(type="status", phase="CLICKING", detail="Send", step=[1, 3]),
    dict(type="status", phase="IDLE"),
    dict(type="confirm", card_id="pending:q:9", prompt="Sure?", answers=["yes", "no"]),
    dict(type="notice", kind="attention", title="Heads up", body="Something happened."),
    dict(type="close_card", card_id="pending:q:9", reason="answered"),
]


def test_a_scrolled_up_chat_stays_put_while_things_arrive(chat):
    b, win, host, lst, warnings = chat
    _wheel(win, lst, 480)                       # up, by a real wheel
    y = lst.property("contentY")
    assert y < _end_y(lst) - 100, "the wheel did not scroll"
    assert not lst.property("follow")
    for e in _ARRIVALS:
        b.apply(e)
        pump(40)
        assert lst.property("contentY") == y, f"moved by {e['type']}"
    assert warnings == []


def test_at_the_bottom_new_content_is_followed(chat):
    b, win, host, lst, warnings = chat
    for e in _ARRIVALS:
        b.apply(e)
        pump(40)
        assert lst.property("contentY") == pytest.approx(_end_y(lst), abs=1), e["type"]


def test_a_trackpad_and_the_scrollbar_scroll_and_stay(chat):
    b, win, host, lst, warnings = chat
    _wheel(win, lst, 1200, trackpad=True)
    y = lst.property("contentY")
    assert y < _end_y(lst) - 30, "the trackpad did not scroll"
    b.apply(dict(type="reply", text="x", reply_id="t1", final=True))
    pump(40)
    assert lst.property("contentY") == y

    # Drag the scrollbar's thumb from where it is to the top.
    bar = _item(win, "chatScrollBar")
    pos, size, h = bar.property("position"), bar.property("size"), bar.height()
    start = bar.mapToScene(QPointF(bar.width() / 2, h * (pos + size / 2)))
    top = bar.mapToScene(QPointF(bar.width() / 2, h * size / 2 - 40))
    _mouse(win, QEvent.MouseButtonPress, start, Qt.LeftButton)
    for k in range(1, 9):
        _mouse(win, QEvent.MouseMove, start + (top - start) * (k / 8), Qt.LeftButton)
    _mouse(win, QEvent.MouseButtonRelease, top, Qt.NoButton)
    pump(60)
    y = lst.property("contentY")
    assert y <= lst.property("originY"), "the scrollbar drag did not reach the top"
    b.apply(dict(type="status", phase="THINKING"))
    b.apply(dict(type="reply", text="y", reply_id="t2", final=False))
    pump(40)
    assert lst.property("contentY") == y


def test_sending_a_message_returns_to_the_bottom(chat):
    b, win, host, lst, warnings = chat
    _wheel(win, lst, 480)
    assert lst.property("contentY") < _end_y(lst) - 100
    entry = _item(win, "chatEntry")
    entry.setProperty("text", "hello")
    QMetaObject.invokeMethod(entry, "accepted")
    pump(40)
    assert b.sent[-1] == {"type": "chat", "text": "hello"}
    assert lst.property("contentY") == pytest.approx(_end_y(lst), abs=1)
    b.apply(dict(type="user_said", text="hello"))   # the echo is followed
    pump(40)
    assert lst.property("contentY") == pytest.approx(_end_y(lst), abs=1)
    assert warnings == []


def _outside(win):
    p = win.position() + QPoint(2, 2)           # the window's corner, off the shape
    assert not win.mask().translated(win.position()).contains(p), "not outside"
    return p


def _inside(win):
    return win.position() + win.property("shellRect").toRect().center()


def _settle_poll():
    pump(host_mod.OUTSIDE_POLL_MS * 4)


def test_a_press_outside_collapses_like_esc_and_keeps_what_was_typed(notch):
    b, win, host, _ = notch
    fg, ptr = host._fg, host._pointer
    own = int(win.winId())
    b.apply(dict(type="user_said", text="earlier"))
    fg.current, fg.alive = 111, {111}
    b.open()
    b.wantFocus(True)
    fg.current = own                            # the notch had the keyboard
    entry = _item(win, "chatEntry")
    entry.setProperty("text", "half typed")
    pump()
    ptr.press(_outside(win))
    _settle_poll()
    assert b.mode == "pill"
    assert fg.calls == [("set", 111)], "focus goes back as it does on Esc"
    assert entry.property("text") == "half typed"
    assert [r["body"] for r in b.chat_rows()] == ["earlier"]


def test_the_buttons_are_polled_only_while_expanded(notch):
    b, win, host, _ = notch
    ptr = host._pointer
    _settle_poll()
    assert ptr.polls == 0
    ptr.press(_outside(win))                    # collapsed: nothing to collapse
    b.apply(dict(type="user_said", text="x"))   # activity card
    _settle_poll()
    assert ptr.polls == 0 and b.mode == "activity"
    ptr.presses.clear()
    b.open()
    _settle_poll()
    assert ptr.polls > 0 and ptr.resets == 1
    b.apply(dict(type="lock", locked=True))
    _settle_poll()
    polls = ptr.polls
    _settle_poll()
    assert ptr.polls == polls, "locked: TENKA is acting, nothing is read"


def test_presses_that_do_not_collapse(notch, tmp_path):
    b, win, host, warnings = notch
    ptr = host._pointer
    b.open()
    pump()
    ptr.press(_inside(win))
    _settle_poll()
    assert b.mode == "expanded", "a press on the notch itself"

    win.setProperty("dragging", True)
    ptr.press(_outside(win))
    _settle_poll()
    assert b.mode == "expanded", "a drag of the notch"
    win.setProperty("dragging", False)

    b.apply(dict(type="secret", card_id="pending:k:1", kind="recovery_phrase",
                 title="Your recovery key", body="alpha beta gamma",
                 forbidden_dirs=[str(tmp_path)]))
    b.openPrivate()
    pump()
    dialog = win.findChild(QObject, "saveDialog")
    QMetaObject.invokeMethod(dialog, "open")    # offscreen: nothing on screen
    pump(40)
    assert b.held
    ptr.press(_outside(win))
    _settle_poll()
    assert b.mode == "expanded", "a press in the notch's own Save dialog"
    QMetaObject.invokeMethod(dialog, "close")
    pump(40)
    assert not b.held
    ptr.press(_outside(win))
    _settle_poll()
    assert b.mode == "pill"
    assert warnings == []


def test_after_a_press_outside_a_waiting_question_still_shows(notch):
    b, win, host, _ = notch
    b.apply(dict(type="confirm", card_id="pending:q:1", prompt="Sure?", answers=["yes"]))
    b.open()
    pump()
    host._pointer.press(_outside(win))
    _settle_poll()
    assert b.mode == "pill" and b.phase == "attention"
    assert b.confirmCard["card_id"] == "pending:q:1"


def test_a_private_card_put_away_by_a_press_outside_is_one_click_back(notch):
    b, win, host, _ = notch
    b.apply(dict(type="secret", card_id="studio_token", kind="studio_token",
                 title="Studio device token", body="tk_" + "x" * 40, forbidden_dirs=[]))
    b.openPrivate()
    pump()
    host._pointer.press(_outside(win))
    _settle_poll()
    assert b.mode == "pill" and b.phase == "attention" and b.privateCount == 1
    b.open()                                    # the pill, clicked
    assert b.tab == "private" and b.privateCard["card_id"] == "studio_token"


def test_the_real_pointer_is_inert_off_windows(app):
    ptr = host_mod.Win32Pointer()
    assert QGuiApplication.platformName() == "offscreen"
    ptr.reset()
    assert ptr._user32 is None and not ptr.pressed() and ptr.position() is None


@pytest.mark.parametrize("kind, label", [("recovery_phrase", "Done"),
                                         ("studio_token", "Close")])
def test_copied_says_to_paste_before_done_empties_the_clipboard(bridge, kind, label):
    bridge.write_clipboard = lambda text: True
    bridge.apply(dict(type="secret", card_id="c:1", kind=kind, title="t",
                      body="some secret words", forbidden_dirs=[]))
    bridge.copySecret("c:1")
    message = bridge.privateCard["message"]
    assert bridge.privateCard["doneLabel"] == label
    assert f"before you press {label}" in message and "empties the clipboard" in message



# ─── Review round 1 (6f) ─────────────────────────────────────────────────────

def test_a_press_on_another_window_of_ours_is_inside(notch):
    """A text field's context menu, a popup, Stop: separate windows."""
    from PySide6.QtGui import QWindow
    b, win, host, _ = notch
    b.open()
    pump()
    popup = QWindow()
    popup.setFlags(Qt.Tool | Qt.FramelessWindowHint)
    popup.setGeometry(QRect(win.position() + QPoint(2, 2), win.position() + QPoint(60, 60)))
    popup.show()                                # offscreen: nothing on screen
    pump()
    try:
        point = _outside(win)
        assert popup.geometry().contains(point)
        host._pointer.press(point)
        _settle_poll()
        assert b.mode == "expanded", "a press in our own popup window"
        popup.hide()
        pump()
        host._pointer.press(point)
        _settle_poll()
        assert b.mode == "pill"
    finally:
        popup.destroy()


def test_a_press_that_closed_a_dialog_does_not_collapse_after_it(notch):
    b, win, host, _ = notch
    b.open()
    pump()
    b.holdOpen("saveDialog", True)
    host._pointer.press(_outside(win))          # e.g. on the dialog's Save
    b.holdOpen("saveDialog", False)             # ...which closed it, before a poll
    _settle_poll()
    assert b.mode == "expanded"
    host._pointer.press(_outside(win))          # a later press elsewhere
    _settle_poll()
    assert b.mode == "pill"


def test_a_press_that_shrank_the_panel_is_not_outside_it(notch, monkeypatch):
    b, win, host, _ = notch
    b.apply(dict(type="user_said", text="hi"))
    b.apply(dict(type="confirm", card_id="pending:q:1", prompt="Sure?", answers=["yes"]))
    b.open()
    pump()
    old = win.property("shellRect").toRect()
    point = win.position() + QPoint(old.center().x(), old.bottom() - 4)
    b.apply(dict(type="close_card", card_id="pending:q:1", reason="answered"))
    pump()
    assert win.property("shellRect").toRect().height() < old.height(), "did not shrink"
    assert not win.mask().translated(win.position()).contains(point)
    host._pointer.press(point)
    _settle_poll()
    assert b.mode == "expanded", "the press landed where the shape just was"

    monkeypatch.setattr(host_mod, "MASK_GRACE_S", 0.2)
    pump(300)
    host._pointer.press(point)
    _settle_poll()
    assert b.mode == "pill", "a moment later it is outside"


def test_an_answer_button_returns_the_chat_to_the_bottom(chat):
    b, win, host, lst, warnings = chat
    b.apply(dict(type="confirm", card_id="pending:q:5", prompt="Sure?", answers=["yes"]))
    pump(60)
    _wheel(win, lst, 480)
    assert lst.property("contentY") < _end_y(lst) - 100
    QMetaObject.invokeMethod(_item(win, "answerButton"), "clicked")
    pump(40)
    assert b.sent[-1] == {"type": "chat", "text": "yes", "card_id": "pending:q:5"}
    assert lst.property("contentY") == pytest.approx(_end_y(lst), abs=1)
    assert warnings == []


def _top_row(lst, b):
    """The message at the top of the view, and how far down the view it sits."""
    from PySide6.QtQml import QQmlEngine, QQmlExpression
    ctx = QQmlEngine.contextForObject(lst)
    i = QQmlExpression(ctx, lst, "indexAt(20, contentY + 30)").evaluate()[0]
    y = QQmlExpression(ctx, lst, f"itemAtIndex({i}).y - contentY").evaluate()[0]
    return b.chat_rows()[int(i)]["body"], y


def test_at_the_message_cap_scrolled_up_stays_and_the_bottom_follows(notch):
    b, win, host, _ = notch
    b.open()
    _fill_chat(b, MAX_MESSAGES + 5)
    pump(150)
    lst = _item(win, "chatList")
    assert len(b.chat_rows()) == MAX_MESSAGES
    for i in range(5):                          # each drops the oldest row
        b.apply(dict(type="reply", text=f"end {i}", reply_id=f"e{i}", final=True))
        pump(40)
        assert lst.property("contentY") == pytest.approx(_end_y(lst), abs=1)

    _wheel(win, lst, 480)
    assert lst.property("contentY") < _end_y(lst) - 100
    shown = _top_row(lst, b)
    for i in range(5):
        b.apply(dict(type="reply", text=f"more {i}", reply_id=f"m{i}", final=True))
        pump(40)
        body, y = _top_row(lst, b)
        assert body == shown[0] and y == pytest.approx(shown[1], abs=1), i
    assert len(b.chat_rows()) == MAX_MESSAGES


def _private_then_collapse(bridge, body="tk_1"):
    bridge.apply(dict(type="secret", card_id="studio_token", kind="studio_token",
                      title="Token", body=body, forbidden_dirs=[]))
    bridge.openPrivate()
    bridge.collapse()


def test_reopening_is_private_only_for_the_same_card_shown_at_collapse(bridge):
    _private_then_collapse(bridge)
    bridge.open()
    assert bridge.tab == "private", "the same card, left on its tab"

    bridge.selectTab("chat")
    bridge.collapse()
    bridge.open()
    assert bridge.tab == "chat", "collapsed on Chat"

    _private_then_collapse(bridge)
    bridge.apply(dict(type="secret", card_id="studio_token", kind="studio_token",
                      title="Token", body="tk_2", forbidden_dirs=[]))
    bridge.open()
    assert bridge.tab == "chat", "a new secret under the same card"

    _private_then_collapse(bridge, "tk_3")
    bridge.apply(dict(type="confirm", card_id="pending:q:1", prompt="?", answers=["yes"]))
    bridge.open()
    assert bridge.tab == "chat", "a waiting question is answered in Chat"

    bridge.apply(dict(type="close_card", card_id="pending:q:1", reason="answered"))
    _private_then_collapse(bridge, "tk_4")
    bridge.open()
    bridge.collapse()                           # collapsed on private again...
    bridge.selectTab("chat")
    bridge.open()
    assert bridge.tab == "private"
    bridge.collapse()
    bridge.open()                               # ...each reopen is judged afresh
    assert bridge.tab == "private"


class FakeUser32:
    """GetAsyncKeyState as Windows answers it: a SHORT, high bit = down now,
    low bit = went down since the last call (cleared by reading)."""

    def __init__(self):
        self.down, self.since = set(), set()

    def press(self, vk):
        self.down.add(vk)
        self.since.add(vk)

    def release(self, vk):
        self.down.discard(vk)

    def GetAsyncKeyState(self, vk):  # noqa: N802 (Win32 name)
        value = (0x8000 if vk in self.down else 0) | (1 if vk in self.since else 0)
        self.since.discard(vk)
        return value - 0x10000 if value & 0x8000 else value   # signed SHORT


def test_the_win32_pointer_reports_each_new_press_once():
    ptr = host_mod.Win32Pointer()
    ptr._user32 = u = FakeUser32()
    u.press(0x01)                               # held when watching starts
    ptr.reset()
    assert not ptr.pressed(), "a press already under way is not new"
    assert not ptr.pressed()
    u.release(0x01)
    assert not ptr.pressed()
    u.press(0x01)
    assert ptr.pressed() and not ptr.pressed(), "a new press, reported once"
    u.release(0x01)
    assert not ptr.pressed()
    u.press(0x02)
    u.release(0x02)                             # down and up between two polls
    assert ptr.pressed()
    u.press(0x04)
    assert ptr.pressed()                        # middle button
    u.release(0x04)
    u.press(0x05)                               # an X button is not a click
    assert not ptr.pressed()


# ─── Review round 2 (6f) ─────────────────────────────────────────────────────

def test_a_press_that_shrank_the_panel_is_inside_while_it_animates(notch):
    """With motion on the shape changes every frame; the shape of a moment
    ago is every frame's, not only the last one's."""
    b, win, host, _ = notch
    b.reducedMotion = False
    b.apply(dict(type="user_said", text="hi"))
    b.apply(dict(type="confirm", card_id="pending:q:1", prompt="Sure?", answers=["yes"]))
    b.open()
    pump(700)                                   # the open animation finishes
    old = win.property("shellRect").toRect()
    point = win.position() + QPoint(old.center().x(), old.bottom() - 4)
    b.apply(dict(type="close_card", card_id="pending:q:1", reason="answered"))
    pump(150)                                   # mid-animation
    host._pointer.press(point)
    _settle_poll()
    assert b.mode == "expanded", "mid-animation"
    pump(400)                                   # settled, still within the grace
    assert win.property("shellRect").toRect().height() < old.height() - 20
    assert not win.mask().translated(win.position()).contains(point)
    host._pointer.press(point)
    _settle_poll()
    assert b.mode == "expanded", "after the animation"


def test_locking_with_a_dialog_open_closes_it_without_a_binding_loop(notch):
    b, win, host, warnings = notch
    b.apply(dict(type="ask_secret", card_id="a:1", title="Unlock"))
    b.openPrivate()
    pump(40)
    dialog = win.findChild(QObject, "openDialog")
    QMetaObject.invokeMethod(dialog, "open")    # offscreen: nothing on screen
    pump(40)
    assert b.held
    b.apply(dict(type="lock", locked=True))
    assert not dialog.property("visible"), "closed at once, not later"
    pump(40)
    assert not b.held
    assert warnings == []


# ─── Out of the way of a full-screen window ──────────────────────────────────

class FakeFullscreen:
    """Stands in for the foreground-window check: no real window is read."""

    def __init__(self):
        self.on = False
        self.asked = []

    def in_front(self, own):
        self.asked.append(own)
        return self.on


def _covered(host, on=True):
    fake = host._fullscreen if isinstance(host._fullscreen, FakeFullscreen) else FakeFullscreen()
    host._fullscreen = fake
    fake.on = on
    host.check_fullscreen()
    pump()


def test_a_full_screen_window_in_front_hides_the_notch_and_its_going_shows_it(notch):
    b, win, host, _ = notch
    assert win.isVisible()
    _covered(host)
    assert b.hidden and not win.isVisible(), "hidden, not shrunk to a handle"
    assert host._fullscreen.asked == [host._own_hwnd()], "asked about our own monitor"
    _covered(host, False)
    assert not b.hidden and win.isVisible()


def test_while_acting_the_notch_and_stop_stay_over_a_full_screen_window(notch):
    b, win, host, _ = notch
    _covered(host)
    b.apply(dict(type="status", phase="CLICKING"))
    b.apply(dict(type="lock", locked=True))
    pump()
    assert not b.hidden and win.isVisible()
    assert host.stop_win.isVisible(), "Stop must stay in reach"
    b.apply(dict(type="lock", locked=False))
    b.apply(dict(type="status", phase="IDLE"))
    pump()
    assert not win.isVisible(), "the lock is off: out of the way again"


@pytest.mark.parametrize("event", [
    dict(type="confirm", card_id="pending:q:1", prompt="Delete it?", answers=["yes", "no"]),
    dict(type="secret", card_id="s:1", kind="studio_token", title="Token", body="x",
         forbidden_dirs=[]),
    dict(type="ask_secret", card_id="a:1", title="Unlock"),
])
def test_a_waiting_question_or_private_card_keeps_it_up(notch, event):
    b, win, host, _ = notch
    _covered(host)
    assert not win.isVisible()
    b.apply(event)
    pump()
    assert win.isVisible(), "a waiting card shows over the full-screen window"
    b.apply(dict(type="close_card", card_id=event["card_id"], reason="answered"))
    pump()
    assert not win.isVisible()


def test_a_notch_in_use_is_not_hidden(notch):
    b, win, host, _ = notch
    b.open()
    _covered(host)
    assert win.isVisible(), "expanded: the person is using it"
    b.collapse()
    pump()
    assert not win.isVisible()


def test_full_screen_means_the_whole_monitor_and_no_title_bar():
    screen = (0, 0, 1920, 1080)
    caption = host_mod._WS_CAPTION
    assert host_mod.covers_monitor((0, 0, 1920, 1080), screen, 0)
    assert host_mod.covers_monitor((-8, -8, 1928, 1088), screen, 0)
    assert not host_mod.covers_monitor((-8, -8, 1928, 1088), screen, caption), "maximised"
    assert not host_mod.covers_monitor((0, 0, 1920, 1040), screen, 0), "leaves the taskbar"
    assert not host_mod.covers_monitor((1920, 0, 3840, 1080), screen, 0), "another monitor"


def test_the_real_full_screen_check_is_inert_off_windows(app):
    assert host_mod.Win32Fullscreen().in_front(1234) is False


def test_an_open_mic_keeps_it_up_over_a_full_screen_window(notch):
    b, win, host, _ = notch
    _covered(host)
    assert not win.isVisible()
    b.apply(dict(type="mic_state", on=True))
    pump()
    assert win.isVisible(), "an open mic must be seen, and closable"
    b.apply(dict(type="mic_state", on=False))
    pump()
    assert not win.isVisible()


def test_a_maximised_window_drawing_its_own_title_bar_is_not_full_screen():
    """With the taskbar auto-hidden, a maximised app with a custom title bar
    covers the screen and has no WS_CAPTION -- but keeps its sizing frame."""
    screen = (0, 0, 1920, 1080)
    frame = host_mod._WS_THICKFRAME
    assert not host_mod.covers_monitor((-8, -8, 1928, 1088), screen, frame, zoomed=True)
    assert host_mod.covers_monitor((0, 0, 1920, 1080), screen, frame, zoomed=False), (
        "a borderless full-screen window that is not maximised still counts")
    assert host_mod.covers_monitor((0, 0, 1920, 1080), screen, 0, zoomed=True), (
        "maximised with no frame at all is full screen")


# ─── The real probe, against a fake user32 ───────────────────────────────────

class FakeDisplayUser32:
    """The Win32 calls `Win32Fullscreen` makes, answered from plain data. No
    real window is read."""

    OWN, APP, SHELL = 1, 10, 5

    def __init__(self, **kw):
        self.fg = kw.get("fg", self.APP)
        self.cls = kw.get("cls", "AppWindow")
        self.monitors = kw.get("monitors", {self.APP: 100, self.OWN: 100})
        self.rect = kw.get("rect", (0, 0, 1920, 1080))
        self.monitor_rect = (0, 0, 1920, 1080)
        self.style = kw.get("style", 0)
        self.zoomed = kw.get("zoomed", False)

    def GetForegroundWindow(self): return self.fg
    def GetShellWindow(self): return self.SHELL
    def GetWindowLongW(self, hwnd, index): return self.style
    def IsZoomed(self, hwnd): return self.zoomed

    def GetClassNameW(self, hwnd, buf, size):
        buf.value = self.cls
        return len(self.cls)

    def MonitorFromWindow(self, hwnd, flags):
        return self.monitors.get(hwnd, 0)

    @staticmethod
    def _fill(rect, values):
        rect.left, rect.top, rect.right, rect.bottom = values

    def GetMonitorInfoW(self, monitor, ref):
        self._fill(ref._obj.rcMonitor, self.monitor_rect)
        return 1

    def GetWindowRect(self, hwnd, ref):
        self._fill(ref._obj, self.rect)
        return 1


def _probe(**kw):
    return host_mod.Win32Fullscreen(user32=FakeDisplayUser32(**kw)).in_front(FakeDisplayUser32.OWN)


def test_the_probe_sees_a_full_screen_app_on_our_monitor():
    assert _probe() is True


@pytest.mark.parametrize("case, kw", [
    ("our own window", dict(fg=FakeDisplayUser32.OWN)),
    # On our monitor, with an ordinary class: only the shell check refuses it.
    ("the shell window", dict(fg=FakeDisplayUser32.SHELL, monitors={
        FakeDisplayUser32.SHELL: 100, FakeDisplayUser32.OWN: 100})),
    ("the desktop (Progman)", dict(cls="Progman")),
    ("the desktop (WorkerW)", dict(cls="WorkerW")),
    ("another monitor", dict(monitors={FakeDisplayUser32.APP: 200, FakeDisplayUser32.OWN: 100})),
    ("a maximised custom-frame app", dict(style=host_mod._WS_THICKFRAME, zoomed=True)),
    ("a window with a title bar", dict(style=host_mod._WS_CAPTION)),
    ("a window smaller than the screen", dict(rect=(0, 0, 1920, 1040))),
    ("no foreground window", dict(fg=0)),
])
def test_the_probe_ignores(case, kw):
    assert _probe(**kw) is False, case


# ─── Input row ───────────────────────────────────────────────────────────────

def _key(win, key, mods=Qt.NoModifier, text=""):
    for kind in (QEvent.KeyPress, QEvent.KeyRelease):
        QGuiApplication.sendEvent(win, QKeyEvent(kind, key, mods, text))
    pump()


def _tap(win, item):
    pos = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
    _mouse(win, QEvent.MouseButtonPress, pos, Qt.LeftButton)
    _mouse(win, QEvent.MouseButtonRelease, pos, Qt.NoButton)
    pump()


def _typing(notch, text=""):
    b, win, host, warnings = notch
    b.open()
    pump()
    entry = _item(win, "chatEntry")
    entry.forceActiveFocus()
    entry.setProperty("text", text)
    entry.setProperty("cursorPosition", len(text))
    pump()
    b.sent.clear()
    return b, win, entry


def _chats(b):
    return [e["text"] for e in b.sent if e["type"] == "chat"]


@pytest.mark.parametrize("key", [Qt.Key_Return, Qt.Key_Enter])
def test_enter_sends_and_clears(notch, key):
    b, win, entry = _typing(notch, "hello")
    _key(win, key, text="\r")
    assert _chats(b) == ["hello"]
    assert entry.property("text") == ""


def test_shift_enter_makes_a_new_line_instead(notch):
    b, win, entry = _typing(notch, "hello")
    _key(win, Qt.Key_Return, Qt.ShiftModifier, "\r")
    assert _chats(b) == []
    assert entry.property("text").startswith("hello")
    assert len(entry.property("text")) == 6


def test_the_input_grows_with_the_text_and_then_stops(notch):
    b, win, entry = _typing(notch)
    box = _item(win, "chatBox")
    one = box.height()
    entry.setProperty("text", "word " * 30)
    pump()
    some = box.height()
    entry.setProperty("text", "word " * 600)
    pump()
    assert one == 40 and some > one
    assert some < box.height() <= 130


@pytest.mark.parametrize("phase", ["THINKING", "SPEAKING", "CLICKING"])
def test_busy_and_nothing_typed_makes_the_button_stop(notch, phase):
    b, win, entry = _typing(notch)
    b.apply(dict(type="status", phase=phase))
    pump()
    _tap(win, _item(win, "sendButton"))
    assert [e["type"] for e in b.sent if e["type"] in ("stop", "chat")] == ["stop"]


def test_busy_with_text_typed_still_sends(notch):
    b, win, entry = _typing(notch, "yes")
    b.apply(dict(type="status", phase="SPEAKING"))
    pump()
    _tap(win, _item(win, "sendButton"))
    assert _chats(b) == ["yes"]
    assert not [e for e in b.sent if e["type"] == "stop"]


def test_idle_the_button_sends_and_does_nothing_when_empty(notch):
    b, win, entry = _typing(notch)
    _tap(win, _item(win, "sendButton"))
    assert [e for e in b.sent if e["type"] in ("stop", "chat")] == []
    entry.setProperty("text", "hi")
    _tap(win, _item(win, "sendButton"))
    assert _chats(b) == ["hi"]


def test_mic_sits_left_of_send_and_still_toggles(notch):
    b, win, entry = _typing(notch)
    mic, send = _item(win, "micButton"), _item(win, "sendButton")
    assert mic.mapToScene(QPointF(0, 0)).x() < send.mapToScene(QPointF(0, 0)).x()
    _tap(win, mic)
    assert [e for e in b.sent if e["type"] == "mic"] == [{"type": "mic", "on": True}]


def test_a_long_unbroken_message_wraps_inside_its_bubble(notch):
    b, win, host, warnings = notch
    b.open()
    b.apply(dict(type="user_said", text="a" * 300))
    pump(80)
    width = _item(win, "chatList").width()
    bubble = _item(win, "bubbleText")     # walked by childItems: stays alive
    assert bubble.property("contentWidth") <= width
    assert bubble.property("lineCount") > 1


# ─── Speaker button ──────────────────────────────────────────────────────────

def _muted_row(value):
    return dict(type="settings", rows=[dict(
        key="tts_muted", label="Mute voice", help="", group="Voice",
        control="toggle", value=value, writable=True)])


def test_the_speaker_button_flips_mute_and_draws_the_stored_value(notch):
    b, win, host, warnings = notch
    b.apply(_muted_row(False))
    b.open()
    pump()
    button = _item(win, "speakerButton")
    assert button.property("muted") is False
    _tap(win, button)
    pump(bridge_mod.SET_DEBOUNCE_MS * 3)
    sets = [e for e in b.sent if e["type"] == "set"]
    assert [(e["key"], e["value"]) for e in sets] == [("tts_muted", True)]
    b.apply(_muted_row(True))
    pump()
    assert button.property("muted") is True
    assert warnings == []


def test_the_speaker_button_does_nothing_while_locked(notch):
    b, win, host, warnings = notch
    b.apply(_muted_row(False))
    b.open()
    pump()
    button = _item(win, "speakerButton")
    b.apply(dict(type="lock", locked=True))
    b.sent.clear()
    _tap(win, button)
    pump(bridge_mod.SET_DEBOUNCE_MS * 3)
    assert [e for e in b.sent if e["type"] == "set"] == []
