# tests/test_notch_settings.py
"""The notch's Settings tab, "All settings", and auto-hide.

Run with:  py -3.11 -m pytest tests/test_notch_settings.py -v

Pinned here:

- rows are drawn from `settings` events alone: a setting registered only in
  this test appears, with its own control, and saves through the real
  `QuickSettings` -- no notch code names it;
- a row that needs a restart says so; one that does not, does not;
- a changed control shows the new value only until TENKA answers: a refused
  save, or no answer at all, puts back the value TENKA reported and says it
  was not saved; a saved one is not put back in between;
- a new value re-reads the controls without rebuilding them (a slider is not
  destroyed under a drag);
- "All settings" with Studio not serving opens nothing and shows the steps;
  with it serving, opens exactly the bare loopback root -- no token, no code;
- while TENKA is acting, neither the controls nor "All settings" do anything;
- auto-hide shrinks the notch to a handle it can be pointed back from; the
  window itself stays up.

Everything runs on Qt's offscreen platform with the software renderer. No
browser is opened: the opener is a fake. Nothing is clicked on the desktop.
"""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")
os.environ["DEBUG_LOG"] = "false"

import queue

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEventLoop, QMetaObject, QTimer
from PySide6.QtGui import QGuiApplication

from assistant import config, notch_control, personality, settings
from assistant.core import runtime_config
from assistant.core.runtime_config import QuickSpec
from assistant.io.overlay import bridge as bridge_mod
from assistant.io.overlay import host as host_mod
from assistant.io.overlay.bridge import NotchBridge
from assistant.io.overlay.host import NotchHost, load
from assistant.io.ui_bus import ui_bus
from assistant.notch_control import NotchControl, StudioStatus
from assistant.personalities import get_active_personality_id, set_active_personality
from assistant.quick_settings import QuickSettings
from assistant.storage.db import _reset_for_testing, init_db

MARKUP = "<b>bold</b><a href='x'>link</a>"


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def pump(ms=30):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class FakeForeground:
    def get_foreground(self): return None
    def is_window(self, hwnd): return False
    def set_foreground(self, hwnd): return False
    def deactivate(self, own): pass


class FakePointer:
    def reset(self): pass
    def pressed(self): return False
    def position(self): return None


@pytest.fixture
def notch(app):
    """A loaded notch, expanded on Settings: (bridge, window, host, warnings)."""
    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    engine, win, warnings = load(b)
    assert win is not None, list(warnings)
    host = NotchHost(app, b, win, foreground=FakeForeground(), pointer=FakePointer())
    b.reducedMotion = True
    host.start()
    b.open()
    b.selectTab("settings")
    pump()
    assert b.sent == [{"type": "want_settings"}], "opening the tab asks for fresh rows"
    b.sent.clear()
    yield b, win, host, warnings
    win.close()
    host.stop_win.close()
    del host, engine
    pump()


def _items(win, name):
    found, stack = [], [win.contentItem()]
    while stack:
        item = stack.pop()
        if item.objectName() == name:
            found.append(item)
        stack.extend(item.childItems())
    return found


def _row_item(win, key):
    rows = [r for r in _items(win, "settingRow") if r.property("key") == key]
    assert len(rows) == 1, f"{key}: {len(rows)} rows"
    return rows[0]


def _within(item, name):
    found, stack = [], [item]
    while stack:
        it = stack.pop()
        if it.objectName() == name:
            found.append(it)
        stack.extend(it.childItems())
    assert len(found) == 1, (name, len(found))
    return found[0]


def _texts(item):
    out, stack = [], [item]
    while stack:
        it = stack.pop()
        if it.metaObject().indexOfProperty("textFormat") >= 0 and it.isVisible():
            out.append(it.property("text"))
        stack.extend(it.childItems())
    return out


def _click(button):
    QMetaObject.invokeMethod(button, "clicked")
    pump()


ROWS = [
    {"key": "zz_made_up", "label": "Made-up switch", "hint": "Only this test knows it.",
     "group": "Invented", "control": "toggle", "value": False, "minimum": None,
     "maximum": None, "step": None, "choices": [], "needs_restart": False, "order": 1},
    {"key": "zz_restart", "label": "Needs a restart", "hint": "",
     "group": "Invented", "control": "toggle", "value": True, "minimum": None,
     "maximum": None, "step": None, "choices": [], "needs_restart": True, "order": 2},
    {"key": "zz_off_live", "label": "Off is live", "hint": "",
     "group": "Invented", "control": "toggle", "value": False, "minimum": None,
     "maximum": None, "step": None, "choices": [], "needs_restart": True,
     "live_values": [False], "order": 2},
    {"key": "zz_level", "label": "Level", "hint": "", "group": "Other",
     "control": "slider", "value": 1.0, "minimum": 0.5, "maximum": 2.0, "step": 0.05,
     "choices": [], "needs_restart": False, "order": 3},
    {"key": "zz_mode", "label": "Mode", "hint": "", "group": "Other",
     "control": "choice", "value": "first_one", "minimum": None, "maximum": None,
     "step": None, "choices": ["first_one", "second"], "needs_restart": False, "order": 4},
]


def _with(rows, key, **change):
    return [dict(r, **change) if r["key"] == key else r for r in rows]


# ─── Rows are data ───────────────────────────────────────────────────────────

def test_rows_render_purely_from_the_settings_event(notch):
    b, win, host, warnings = notch
    assert _items(win, "settingRow") == []
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    assert [r.property("key") for r in _items(win, "settingRow")] != []
    toggle = _within(_row_item(win, "zz_made_up"), "settingToggle")
    assert toggle.property("on") is False
    assert "Made-up switch" in _texts(_row_item(win, "zz_made_up"))
    slider = _within(_row_item(win, "zz_level"), "settingSlider")
    assert slider.property("value") == pytest.approx(1.0)
    assert (slider.property("from"), slider.property("to")) == (0.5, 2.0)
    choice = _within(_row_item(win, "zz_mode"), "settingChoice")
    assert choice.property("current") == "first_one"
    assert "Second" in _texts(choice), "a choice is shown by a readable name"
    titles = [g["title"] for g in b.settingGroups]
    assert titles == ["Invented", "Other"]
    assert warnings == []


def test_restart_rows_say_so_and_others_do_not(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    note = _within(_row_item(win, "zz_restart"), "settingNote")
    assert note.isVisible() and note.property("text") == bridge_mod.RESTART_NOTE
    assert not _within(_row_item(win, "zz_made_up"), "settingNote").isVisible()
    # Only one way round: off applies at once, so only turning it on waits.
    assert (_within(_row_item(win, "zz_off_live"), "settingNote").property("text")
            == "Turning it on applies after TENKA restarts.")
    # And after a save that needs one.
    b.setValue("zz_made_up", True)
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)          # sent: the answer is to it
    b.apply({"type": "save_result", "key": "zz_made_up", "saved": True,
             "reason": "", "needs_restart": True})
    b.apply({"type": "settings", "rows": _with(ROWS, "zz_made_up", value=True)})
    pump()
    note = _within(_row_item(win, "zz_made_up"), "settingNote")
    assert note.property("text") == "Saved. " + bridge_mod.RESTART_NOTE


def test_a_row_whose_stored_value_waits_says_so_and_shows_the_running_one(notch):
    """`waiting` is data: a value stored elsewhere but not applied. The
    control shows the running value; the note says another one is waiting."""
    b, win, host, warnings = notch
    b.apply({"type": "settings",
             "rows": _with(ROWS, "zz_made_up", waiting=True)})
    pump()
    note = _within(_row_item(win, "zz_made_up"), "settingNote")
    assert note.isVisible() and note.property("text") == bridge_mod.WAITING_NOTE
    assert _within(_row_item(win, "zz_made_up"), "settingToggle").property("on") is False
    b.apply({"type": "settings", "rows": ROWS})      # applied since
    pump()
    assert not _within(_row_item(win, "zz_made_up"), "settingNote").isVisible()


def test_text_in_the_tab_is_plain(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": _with(ROWS, "zz_made_up", label=MARKUP, hint=MARKUP)})
    b.apply({"type": "open_settings_result", "opened": False, "text": MARKUP})
    pump()
    from PySide6.QtQml import QQmlEngine, QQmlExpression
    seen = 0
    stack = [_items(win, "settingsList")[0]]
    while stack:
        it = stack.pop()
        if it.metaObject().indexOfProperty("textFormat") >= 0 and "<b>" in (it.property("text") or ""):
            expr = QQmlExpression(QQmlEngine.contextForObject(it), it,
                                  "textFormat === Text.PlainText")
            assert expr.evaluate()[0] is True
            seen += 1
        stack.extend(it.childItems())
    assert seen == 3, "label, hint and the Studio note"


# ─── A control shows the real value ──────────────────────────────────────────

def test_a_refused_save_puts_the_control_back_and_says_why(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    toggle = _within(_row_item(win, "zz_made_up"), "settingToggle")
    _click(toggle)
    assert toggle.property("on") is True, "the press shows at once"
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    assert [(e["type"], e["key"], e["value"]) for e in b.sent] == [("set", "zz_made_up", True)]
    b.apply({"type": "save_result", "key": "zz_made_up", "saved": False,
             "reason": "could not apply", "needs_restart": False,
             "seq": b.sent[0]["seq"]})
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    assert toggle.property("on") is False, "the control must show the real value"
    note = _within(_row_item(win, "zz_made_up"), "settingNote")
    assert note.property("text") == "Not saved: could not apply."


def test_a_refused_save_is_put_back_even_before_the_rows_arrive(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    b.setValue("zz_mode", "second")
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    assert _within(_row_item(win, "zz_mode"), "settingChoice").property("current") == "second"
    b.apply({"type": "save_result", "key": "zz_mode", "saved": False,
             "reason": "not one of the choices", "needs_restart": False})
    pump()
    assert _within(_row_item(win, "zz_mode"), "settingChoice").property("current") == "first_one"


def test_no_answer_puts_the_control_back(notch, monkeypatch):
    b, win, host, warnings = notch
    monkeypatch.setattr(bridge_mod, "SAVE_WAIT_MS", 120)
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    b.setValue("zz_level", 1.5)          # a set dropped as too many gets no answer
    pump(40)
    slider = _within(_row_item(win, "zz_level"), "settingSlider")
    assert slider.property("value") == pytest.approx(1.5)
    pump(250)
    assert slider.property("value") == pytest.approx(1.0)
    note = _within(_row_item(win, "zz_level"), "settingNote")
    assert note.property("text") == bridge_mod.NO_ANSWER_NOTE
    assert "Not saved" not in note.property("text"), "no answer is not a refusal"
    # The answer was only late: it still counts.
    b.apply({"type": "save_result", "key": "zz_level", "saved": True,
             "reason": "", "needs_restart": False, "seq": b._sent_seq["zz_level"]})
    b.apply({"type": "settings", "rows": _with(ROWS, "zz_level", value=1.5)})
    pump()
    assert slider.property("value") == pytest.approx(1.5)
    assert not note.isVisible()


def test_an_older_answer_never_undoes_a_newer_change(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    b.setValue("zz_mode", "second")
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    first = b.sent[-1]["seq"]
    b.setValue("zz_mode", "first_one")
    b.setValue("zz_mode", "second")         # back again, sent as a new change
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    second = b.sent[-1]["seq"]
    assert second != first
    b.apply({"type": "save_result", "key": "zz_mode", "saved": False,
             "reason": "too slow", "needs_restart": False, "seq": first})
    pump()
    assert b.settingValue("zz_mode") == "second", "the older answer was applied"
    assert b.settingNote("zz_mode")["text"] == ""
    b.apply({"type": "save_result", "key": "zz_mode", "saved": False,
             "reason": "refused", "needs_restart": False, "seq": second})
    assert b.settingValue("zz_mode") == "first_one"


def test_a_saved_change_is_not_put_back_while_the_rows_are_on_their_way(notch, monkeypatch):
    b, win, host, warnings = notch
    monkeypatch.setattr(bridge_mod, "SAVE_WAIT_MS", 300)
    b.apply({"type": "settings", "rows": ROWS})
    b.setValue("zz_made_up", True)
    pump(bridge_mod.SET_DEBOUNCE_MS + 30)
    b.apply({"type": "save_result", "key": "zz_made_up", "saved": True,
             "reason": "", "needs_restart": False})
    pump(400)                            # past the wait: the answer came
    toggle = _within(_row_item(win, "zz_made_up"), "settingToggle")
    assert toggle.property("on") is True
    b.apply({"type": "settings", "rows": _with(ROWS, "zz_made_up", value=True)})
    pump()
    assert toggle.property("on") is True
    assert not _within(_row_item(win, "zz_made_up"), "settingNote").isVisible()


def test_new_values_do_not_rebuild_the_controls(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    slider = _within(_row_item(win, "zz_level"), "settingSlider")
    layouts = []
    b.layoutChanged.connect(lambda: layouts.append(1))
    for v in (1.1, 1.2, 1.3):
        b.setValue("zz_level", v)
        b.apply({"type": "status", "phase": "THINKING"})
        pump(5)
    b.apply({"type": "save_result", "key": "zz_level", "saved": True,
             "reason": "", "needs_restart": False})
    b.apply({"type": "settings", "rows": _with(ROWS, "zz_level", value=1.3)})
    pump()
    assert layouts == []
    assert _within(_row_item(win, "zz_level"), "settingSlider") is slider
    assert slider.property("value") == pytest.approx(1.3)
    b.apply({"type": "settings", "rows": ROWS + [dict(ROWS[0], key="zz_more")]})
    assert layouts == [1], "a new row does change the layout"


def test_while_locked_nothing_in_the_tab_works(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    pump()
    b.apply({"type": "lock", "locked": True})
    pump()
    toggle = _within(_row_item(win, "zz_made_up"), "settingToggle")
    assert not toggle.isEnabled()
    assert not _items(win, "allSettings")[0].isEnabled()
    b.setValue("zz_made_up", True)
    b.openSettings()
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    assert b.sent == []
    assert toggle.property("on") is False


def test_locking_puts_back_a_change_not_yet_sent(notch):
    b, win, host, warnings = notch
    b.apply({"type": "settings", "rows": ROWS})
    b.setValue("zz_made_up", True)
    b.apply({"type": "lock", "locked": True})
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    assert b.sent == []
    assert b.settingValue("zz_made_up") is False
    assert b.settingNote("zz_made_up")["kind"] == "error"


# ─── End to end: a new setting needs no notch code ───────────────────────────

class FakeLoop:
    def __init__(self):
        self.pending = []
        self.later = []

    def call_later(self, delay, fn, *args):
        self.later.append((delay, fn, args))

    def call_soon_threadsafe(self, fn, *args):
        self.pending.append((fn, args))

    def run(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)


@pytest.fixture
def db(tmp_path):
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    active = get_active_personality_id()
    init_db(tmp_path / "t.db")
    settings.init_settings_db()
    config.reload_runtime_settings()
    yield
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    set_active_personality(active)
    config.reload_runtime_settings()


@pytest.fixture(autouse=True)
def _not_acting():
    ui_bus._acting = 0
    yield
    ui_bus._acting = 0


def test_a_new_quick_setting_appears_and_saves_with_no_notch_change(notch, db, monkeypatch):
    b, win, host, warnings = notch
    monkeypatch.setitem(runtime_config.REGISTRY, "zz_registered_here", {})
    runtime_config.setting(
        "zz_registered_here", False, cast=bool,
        quick=QuickSpec("Registered here", "Exists only in this test.", "Elsewhere",
                        "toggle", order=999))
    loop = FakeLoop()
    control = NotchControl(queue.Queue(), loop, None,
                           QuickSettings(), send=b.apply)
    b.outbound.connect(control.handle)
    control.handle({"type": "ready"})
    loop.run()
    pump()
    row = _row_item(win, "zz_registered_here")
    assert "Registered here" in _texts(row)
    toggle = _within(row, "settingToggle")
    _click(toggle)
    pump(bridge_mod.SET_DEBOUNCE_MS + 80)
    loop.run()
    pump()
    assert runtime_config.resolve("zz_registered_here") is True
    assert toggle.property("on") is True
    assert b.lastSave == {"key": "zz_registered_here", "saved": True,
                          "reason": "", "needs_restart": False}


# ─── All settings ────────────────────────────────────────────────────────────

class Studio:
    """`running`: serving at `bound` (the port the daemon really bound,
    deliberately not the configured one)."""

    def __init__(self, running=False, opens=True, pages=True, bound=8801):
        self.running, self.opens, self.pages, self.bound = running, opens, pages, bound
        self.opened = []

    def status(self):
        if not self.running:
            return None
        return StudioStatus(url=f"http://127.0.0.1:{self.bound}/", pages=self.pages)

    def open_url(self, url):
        self.opened.append(url)
        return self.opens


def _control(studio, sent):
    loop = FakeLoop()
    control = NotchControl(queue.Queue(), loop, None, None, send=sent.append,
                           studio_status=studio.status,
                           open_url=studio.open_url, run_blocking=lambda fn: fn())
    return control, loop


@pytest.mark.parametrize("enabled", [False, True])
def test_studio_not_serving_shows_the_steps_and_opens_nothing(monkeypatch, enabled):
    monkeypatch.setattr(config, "STUDIO_API_ENABLED", enabled)
    monkeypatch.setattr(config, "STUDIO_API_PORT", 8799)
    studio, sent = Studio(running=False), []
    control, loop = _control(studio, sent)
    control.handle({"type": "open_settings"})
    loop.run()
    assert studio.opened == []
    assert len(sent) == 1 and sent[0]["type"] == "open_settings_result"
    assert sent[0]["opened"] is False
    text = sent[0]["text"]
    if enabled:
        assert "restart TENKA" in text
    else:
        for step in ("/set studio_api_enabled true", "Restart TENKA", "/studio pair",
                     "http://127.0.0.1:8799/pair"):
            assert step in text, step


@pytest.mark.parametrize("opens", [True, False])
def test_studio_serving_opens_the_bare_loopback_root(monkeypatch, opens):
    monkeypatch.setattr(config, "STUDIO_API_ENABLED", True)
    monkeypatch.setattr(config, "STUDIO_API_PORT", 8799)
    studio, sent = Studio(running=True, opens=opens), []
    control, loop = _control(studio, sent)
    control.handle({"type": "open_settings"})
    loop.run()
    assert studio.opened == ["http://127.0.0.1:8801/"], \
        "the bound port, bare: no token, no code, no query"
    assert sent[0]["opened"] is opens
    assert "http://127.0.0.1:8801/" in sent[0]["text"]


def test_studio_without_pages_opens_nothing_and_says_so(monkeypatch):
    studio, sent = Studio(running=True, pages=False), []
    control, loop = _control(studio, sent)
    control.handle({"type": "open_settings"})
    loop.run()
    assert studio.opened == []
    assert sent[0]["opened"] is False and "no Studio pages" in sent[0]["text"]


def test_no_credential_reaches_the_url_or_the_text(monkeypatch):
    """Whatever the vault holds, the hand-off carries only the address."""
    monkeypatch.setattr(config, "STUDIO_API_ENABLED", True)
    for running in (True, False):
        studio, sent = Studio(running=running), []
        control, loop = _control(studio, sent)
        control.handle({"type": "open_settings"})
        loop.run()
        for url in studio.opened:
            assert "?" not in url and "#" not in url
        for text in [m["text"] for m in sent] + studio.opened:
            assert "token=" not in text and "#" not in text


def test_all_settings_is_dropped_while_acting(monkeypatch):
    studio, sent = Studio(running=True), []
    control, loop = _control(studio, sent)
    ui_bus._acting = 1
    control.handle({"type": "open_settings"})
    loop.run()
    assert studio.opened == [] and sent == []


def test_all_settings_is_rechecked_against_the_lock_on_the_loop():
    studio, sent = Studio(running=True), []
    control, loop = _control(studio, sent)
    control.handle({"type": "open_settings"})
    ui_bus._acting = 1                   # came on after `handle`
    loop.run()
    assert studio.opened == [] and sent == []


def test_all_settings_is_rate_limited():
    studio, sent = Studio(running=True), []
    control, loop = _control(studio, sent)
    for _ in range(20):
        control.handle({"type": "open_settings"})
    loop.run()
    assert 1 <= len(studio.opened) <= notch_control.RATE_LIMITS["open_settings"][1]


def test_the_button_asks_and_the_answer_is_shown(notch):
    b, win, host, warnings = notch
    _click(_items(win, "allSettings")[0])
    assert b.sent == [{"type": "open_settings"}]
    b.apply({"type": "open_settings_result", "opened": False, "text": "Studio is off."})
    pump()
    note = _items(win, "studioNote")[0]
    assert note.isVisible() and "Studio is off." in _texts(note)
    b.collapse()
    assert b.studioNote == ""


def test_the_studio_reply_is_scrolled_into_view_below_many_rows(notch):
    b, win, host, warnings = notch
    many = [dict(ROWS[0], key=f"zz_row_{i}", label=f"Row {i}", order=i) for i in range(20)]
    b.apply({"type": "settings", "rows": many})
    pump()
    flick = _items(win, "settingsList")[0]
    assert flick.property("contentHeight") > 2 * flick.height(), "the rows must overflow"
    assert flick.property("contentY") == 0
    b.apply({"type": "open_settings_result", "opened": False, "text": "Studio is off. Steps."})
    pump(60)
    note = _items(win, "studioNote")[0]
    top = note.mapToItem(flick, 0, 0).y()
    assert 0 <= top and top + note.height() <= flick.height() + 1, (top, note.height())


def test_want_settings_is_answered_with_rows_and_prefs_even_while_acting():
    sent, loop = [], FakeLoop()

    class Rows:
        def rows(self):
            return [{"key": "zz"}]

    control = NotchControl(queue.Queue(), loop, None, Rows(), send=sent.append)
    ui_bus._acting = 1                   # outbound only: no state changes
    control.handle({"type": "want_settings"})
    loop.run()
    assert [m["type"] for m in sent] == ["settings", "prefs"]


def test_changes_made_elsewhere_reach_the_notch(monkeypatch):
    sent, loop = [], FakeLoop()
    rows = [[{"key": "zz", "value": False}]]

    class Rows:
        def rows(self):
            return rows[0]

    control = NotchControl(queue.Queue(), loop, None, Rows(), send=sent.append,
                           child_ready=lambda: True)
    control.watch()                      # nothing sent yet: nothing to compare
    assert sent == [] and loop.later[-1][0] == notch_control.WATCH_SECS
    control.handle({"type": "ready"})
    loop.run()
    sent.clear()
    loop.later.pop()[1]()                # unchanged: nothing
    assert sent == []
    rows[0] = [{"key": "zz", "value": True}]          # a /set, Studio or voice
    loop.later.pop()[1]()
    assert sent[0] == {"type": "settings", "rows": rows[0]}
    sent.clear()
    monkeypatch.setattr(config, "NOTCH_AUTOHIDE", not config.NOTCH_AUTOHIDE)
    loop.later.pop()[1]()
    assert [m["type"] for m in sent] == ["settings", "prefs"]
    assert sent[1]["autohide"] is config.NOTCH_AUTOHIDE


def test_the_watch_skips_while_no_notch_is_ready():
    sent, loop, ready = [], FakeLoop(), [True]
    rows = [[{"key": "zz", "value": False}]]

    class Rows:
        def rows(self):
            return rows[0]

    control = NotchControl(queue.Queue(), loop, None, Rows(), send=sent.append,
                           child_ready=lambda: ready[0])
    control.handle({"type": "ready"})
    loop.run()
    sent.clear()
    ready[0] = False                     # the child died; none is up yet
    rows[0] = [{"key": "zz", "value": True}]
    control.watch()
    assert sent == []
    assert loop.later[-1][0] == notch_control.WATCH_SECS, "still watching"
    ready[0] = True
    loop.later.pop()[1]()
    assert sent[0] == {"type": "settings", "rows": rows[0]}


def test_a_set_carries_a_seq_that_its_answer_echoes():
    sent, loop = [], FakeLoop()

    class Saves:
        def save(self, key, value):
            return {"saved": True, "reason": "", "needs_restart": False}

        def rows(self):
            return []

    control = NotchControl(queue.Queue(), loop, None, Saves(), send=sent.append)
    control.handle({"type": "set", "key": "zz", "value": 1, "seq": 41})
    control.handle({"type": "set", "key": "zz", "value": 1, "seq": True})  # not a seq
    loop.run()
    answers = [m for m in sent if m["type"] == "save_result"]
    assert answers[0]["seq"] == 41 and "seq" not in answers[1]


# ─── Position ────────────────────────────────────────────────────────────────

def test_a_window_dragged_above_the_screen_is_kept_on_it(notch):
    b, win, host, warnings = notch
    screen = QGuiApplication.primaryScreen().geometry()
    x, y, _ = host_mod.resolve_position({"x": 40, "y": screen.top() - 10},
                                        [screen], screen, win.width())
    assert (x, y) == (40, screen.top())
    b.collapse()
    b.apply({"type": "prefs", "position": "top_center", "autohide": True})
    b.dragged(40, screen.top() - 10)
    pump()
    assert win.y() == screen.top()
    assert b.sent[-1]["value"] == {"x": 40, "y": screen.top() - 10}
    b.apply({"type": "prefs", "position": {"x": 40, "y": screen.top() - 10}, "autohide": True})
    pump()
    assert win.y() == screen.top()
    shell = win.property("shellRect").toRect().translated(win.position())
    assert shell.top() >= screen.top(), "the handle is on the screen"


# ─── Auto-hide ───────────────────────────────────────────────────────────────

def _move(win, local):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import Qt as _Qt
    pos = QPointF(local)
    QGuiApplication.sendEvent(win, QMouseEvent(
        QEvent.MouseMove, pos, QPointF(win.mapToGlobal(pos.toPoint())),
        _Qt.NoButton, _Qt.NoButton, _Qt.NoModifier))


def test_autohide_handle_is_pointed_back_by_real_hover_events(notch):
    """Mouse moves delivered to the offscreen window, not `peek()` calls."""
    b, win, host, warnings = notch
    b._peek_timer.setInterval(60)
    b.collapse()
    b.apply({"type": "prefs", "position": "top_center", "autohide": True})
    pump()
    assert not b.shown
    assert win.isVisible(), "a hidden window could not be pointed at"
    handle = win.property("shellRect").toRect()
    assert handle.height() <= 8 and handle.y() == 0, "a thin handle on the top edge"
    assert win.mask().boundingRect() == handle.adjusted(-1, -1, 1, 1)
    _move(win, handle.center())
    pump(40)
    assert b.shown, "pointing at the handle shows the pill"
    pill = win.property("shellRect").toRect()
    assert pill.height() == host_mod.PILL_H and pill.y() == 0
    assert pill.contains(handle.center()), "the pointer stays on it as it grows"
    _move(win, pill.center())
    pump(100)
    assert b.shown, "still pointed at"
    _move(win, pill.bottomRight() + pill.bottomRight() - pill.center())   # off the shape
    pump(20)
    assert b.shown, "not at once"
    pump(150)
    assert not b.shown
    assert warnings == []


def test_a_notch_being_dragged_is_not_tucked_away(notch):
    b, win, host, warnings = notch
    b._peek_timer.setInterval(40)
    b.collapse()
    b.apply({"type": "prefs", "position": "top_center", "autohide": True})
    b.peek(True)
    pump()
    win.setProperty("dragging", True)
    b.peek(False)                        # the system move took the hover away
    pump(120)
    assert win.property("shellRect").toRect().height() == host_mod.PILL_H
    win.setProperty("dragging", False)
    pump(120)
    assert win.property("shellRect").toRect().height() <= 8, "tucked once let go"
