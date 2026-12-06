"""The quiet-moment gate: every closing condition, alone, and unknowns closed."""
import dataclasses

import pytest

from assistant.core.quiet_gate import QuietSignals, may_interrupt

CLEAR = QuietSignals(processing=False, speaking=False, recording=False,
                     pending_active=False, secs_since_key=60.0, fullscreen=False)


def test_all_clear_opens():
    assert may_interrupt(CLEAR) is True


@pytest.mark.parametrize("field", ["processing", "speaking", "recording",
                                   "pending_active", "fullscreen"])
def test_each_flag_alone_closes(field):
    assert may_interrupt(dataclasses.replace(CLEAR, **{field: True})) is False


def test_recent_typing_closes():
    assert may_interrupt(dataclasses.replace(CLEAR, secs_since_key=1.0)) is False


def test_typing_idle_threshold_is_tunable():
    s = dataclasses.replace(CLEAR, secs_since_key=3.0)
    assert may_interrupt(s) is False
    assert may_interrupt(s, min_typing_idle=2.0) is True


def test_unknown_signals_fail_closed():
    assert may_interrupt(dataclasses.replace(CLEAR, secs_since_key=None)) is False
    assert may_interrupt(dataclasses.replace(CLEAR, fullscreen=None)) is False


def test_covers_monitor_helper_still_shared_and_pure():
    from assistant.io.foreground import covers_monitor
    assert covers_monitor((0, 0, 10, 10), (0, 0, 10, 10), 0)
    assert not covers_monitor((0, 0, 10, 9), (0, 0, 10, 10), 0)


class _U32:
    """Fake user32: one foreground window covering its monitor."""
    def __init__(self, **kw):
        self.kw = kw
    def GetForegroundWindow(self): return self.kw.get("fg", 5)
    def GetShellWindow(self): return 1
    def GetClassNameW(self, h, buf, n):
        buf.value = self.kw.get("cls", "App"); return 1
    def MonitorFromWindow(self, h, f): return self.kw.get("mon", 7)
    def GetMonitorInfoW(self, m, ref):
        i = ref._obj; i.rcMonitor.left = i.rcMonitor.top = 0
        i.rcMonitor.right, i.rcMonitor.bottom = 100, 100; return 1
    def GetWindowRect(self, h, ref):
        r = ref._obj; r.left = r.top = 0; r.right, r.bottom = 100, 100; return 1
    def GetWindowLongW(self, h, i): return 0
    def IsZoomed(self, h): return 0


def test_foreground_covers_monitor_with_fake_user32():
    from assistant.io.foreground import foreground_covers_monitor
    assert foreground_covers_monitor(user32=_U32()) is True
    assert foreground_covers_monitor(user32=_U32(cls="Progman")) is False
    assert foreground_covers_monitor(user32=_U32(fg=0)) is False


def test_foreground_unknown_on_failure_or_no_api():
    from assistant.io.foreground import foreground_covers_monitor
    class Boom(_U32):
        def GetForegroundWindow(self): raise OSError("x")
    assert foreground_covers_monitor(user32=Boom()) is None
    assert foreground_covers_monitor(user32=False) is None


# ─── Why the gate is closed (so a silent pass can be explained) ──────────────

from assistant.core.quiet_gate import closed_reasons


def test_open_gate_has_no_reasons():
    assert closed_reasons(CLEAR) == []


@pytest.mark.parametrize("field", ["processing", "speaking", "recording",
                                   "pending_active", "fullscreen"])
def test_each_flag_names_itself(field):
    assert closed_reasons(dataclasses.replace(CLEAR, **{field: True})) == [field]


def test_typing_and_unknowns_name_themselves():
    assert closed_reasons(dataclasses.replace(CLEAR, secs_since_key=1.0)) == ["typing"]
    assert closed_reasons(dataclasses.replace(CLEAR, secs_since_key=None)) == ["no_keyboard_signal"]
    assert closed_reasons(dataclasses.replace(CLEAR, fullscreen=None)) == ["fullscreen_unknown"]


def test_may_interrupt_is_exactly_no_reasons():
    for s in (CLEAR,
              dataclasses.replace(CLEAR, speaking=True),
              dataclasses.replace(CLEAR, secs_since_key=None),
              dataclasses.replace(CLEAR, secs_since_key=3.0)):
        assert may_interrupt(s) is (closed_reasons(s) == [])
