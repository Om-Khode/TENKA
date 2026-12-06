# tests/test_notch_mark.py
"""The notch's mark: an open ring with a crystal in its gap, posed per phase.

Run with:  py -3.11 -m pytest tests/test_notch_mark.py -v

Offscreen with the software renderer, as tests/test_notch_bridge.py: no
window reaches the desktop, nothing takes focus, nothing is clicked.
"""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEventLoop, QObject, QPointF, QRect, QTimer
from PySide6.QtGui import QColor, QGuiApplication

from assistant.io.overlay import bridge as bridge_mod
from assistant.io.overlay.bridge import NotchBridge
from assistant.io.overlay.host import load
from assistant.io.overlay.ipc import KNOWN_PHASES

ANIMATIONS = ("ringPulse", "orbitSpin", "speakPulse", "attentionPulse")
# Which animation each phase runs with motion on; any other is a fault.
EXPECTED = {"listening": {"ringPulse"}, "thinking": {"orbitSpin"},
            "working": {"orbitSpin"}, "speaking": {"speakPulse"},
            "attention": {"attentionPulse"}}
# Every phase the pipe can announce, plus a waiting question (attention).
CASES = sorted(KNOWN_PHASES) + ["ASK"]


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def pump(ms=30):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


@pytest.fixture
def notch(app):
    """(bridge, window, warnings), collapsed to the pill. Offscreen."""
    b = NotchBridge()
    engine, win, warnings = load(b)
    assert win is not None, list(warnings)
    win.show()                                  # offscreen: nothing on screen
    pump()
    yield b, win, warnings
    win.close()
    del engine
    pump()


def drive(b, case):
    """Show `case` (a status phase, or ASK) from a clean start; returns the
    phase the notch should now draw."""
    for card_id in list(b._cards):
        b.apply(dict(type="close_card", card_id=card_id, reason="answered"))
    b.apply(dict(type="status", phase="IDLE"))
    b._end_flash()
    if case == "ASK":
        b.apply(dict(type="confirm", card_id="pending:q:1", prompt="Sure?", answers=["yes"]))
        expected = "attention"
    else:
        b.apply(dict(type="status", phase=case))
        expected = bridge_mod.PHASES[case][0]
    pump()
    assert b.phase == expected, (case, b.phase)
    return expected


def marks(win):
    found, stack = [], [win.contentItem()]
    while stack:
        item = stack.pop()
        if item.objectName() == "mark":
            found.append(item)
        stack.extend(item.childItems())
    assert len(found) == 3, "walked nothing: a mark in the pill, activity and expanded views"
    return found


def shown_mark(win):
    shown = [m for m in marks(win) if m.isVisible()]
    assert len(shown) == 1, shown
    return shown[0]


def running(mark):
    """Names of this mark's animations that are running now."""
    names = set()
    for name in ANIMATIONS:
        anims = mark.findChildren(QObject, name)
        assert len(anims) == 1, (name, anims)
        if anims[0].property("running"):
            names.add(name)
    return names


def crystal_pixels(win, mark, colours):
    """Pixels in the mark's box drawn in (near) one of `colours`."""
    img = win.grabWindow()
    dpr = img.devicePixelRatio()
    top_left = mark.mapToScene(QPointF(0, 0))
    box = QRect(int(top_left.x() * dpr), int(top_left.y() * dpr), int(16 * dpr), int(16 * dpr))
    targets = [QColor(c) for c in colours]
    hits = 0
    for x in range(box.left(), box.right() + 1):
        for y in range(box.top(), box.bottom() + 1):
            p = img.pixelColor(x, y)
            if any(abs(p.red() - t.red()) + abs(p.green() - t.green())
                   + abs(p.blue() - t.blue()) < 60 for t in targets):
                hits += 1
    return hits


# ─── Loads, and the crystal is drawn, in every phase ─────────────────────────

@pytest.mark.parametrize("motion", [True, False])
def test_every_phase_draws_the_mark_with_no_qml_warning(notch, motion):
    b, win, warnings = notch
    b.reducedMotion = not motion
    seen = set()
    for case in CASES:
        phase = drive(b, case)
        seen.add(phase)
        pump(60)
        assert warnings == [], (case, list(warnings))
    assert seen == {"ready", "listening", "thinking", "working", "speaking",
                    "done", "stopped", "attention"}, "walked fewer phases than the notch draws"


def test_the_crystal_is_drawn_in_every_phase_in_its_colour(notch):
    """Pixels, not properties: the crystal's colour must reach the screen."""
    b, win, warnings = notch
    b.reducedMotion = True                      # still poses: the crystal sits in the gap
    for case in CASES:
        phase = drive(b, case)
        pump(60)
        mark = shown_mark(win)
        crystal = mark.findChildren(QObject, "markCrystal")[0]
        assert crystal.isVisible() and crystal.property("opacity") > 0.9, phase
        light, deep = crystal.property("light"), crystal.property("deep")
        assert crystal_pixels(win, mark, [light, deep]) >= 3, f"no crystal drawn in {phase}"
        want = {"attention": "#ebb85c", "stopped": "#a1a1aa"}.get(phase, "#00d5e8")
        assert deep.name() == want, (phase, deep.name())
    assert warnings == []


# ─── Animations run only where their phase needs them ────────────────────────

def test_each_phase_runs_only_its_own_animation_and_only_in_the_shown_mark(notch):
    b, win, warnings = notch
    b.reducedMotion = False
    walked = set()
    for case in CASES:
        phase = drive(b, case)
        shown = shown_mark(win)
        assert running(shown) == EXPECTED.get(phase, set()), phase
        walked |= running(shown)
        for hidden in marks(win):
            if hidden is not shown:
                assert running(hidden) == set(), f"a hidden mark animates in {phase}"
    assert walked == set(ANIMATIONS), "an animation never ran: the check is vacuous"


@pytest.mark.parametrize("case", ["IDLE", "DONE", "STOPPED"])
def test_still_phases_run_no_animation(notch, case):
    b, win, warnings = notch
    b.reducedMotion = False
    drive(b, case)
    for mark in marks(win):
        assert running(mark) == set(), case


def test_reduced_motion_runs_no_mark_animation_in_any_phase(notch):
    b, win, warnings = notch
    b.reducedMotion = True
    for case in CASES:
        phase = drive(b, case)
        for mark in marks(win):
            assert running(mark) == set(), phase
    # And turning motion back on starts the orbit, so the check above can fail.
    drive(b, "THINKING")
    b.reducedMotion = False
    pump()
    assert running(shown_mark(win)) == {"orbitSpin"}


def cyan_by_quadrant(win, mark):
    """Cyan pixels in each 8x8 quarter of the mark: where the crystal is."""
    img = win.grabWindow()
    top_left = mark.mapToScene(QPointF(0, 0))
    found = {}
    for name, (qx, qy) in {"TR": (8, 0), "BR": (8, 8), "BL": (0, 8), "TL": (0, 0)}.items():
        found[name] = sum(
            1 for x in range(8) for y in range(8)
            if (p := img.pixelColor(int(top_left.x()) + qx + x, int(top_left.y()) + qy + y)).blue() > 150
            and p.red() < 120)
    return found


def test_after_orbiting_the_crystal_is_back_in_the_gap(notch):
    b, win, warnings = notch
    b.reducedMotion = False
    drive(b, "THINKING")
    mark = shown_mark(win)                      # held: the orbit is its child
    left_the_gap = False
    for _ in range(4):                          # a turn is 1000ms
        pump(150)
        q = cyan_by_quadrant(win, mark)
        left_the_gap |= q["TR"] == 0 and sum(q.values()) > 0
    assert left_the_gap, "the crystal never left the gap: no orbit to stop"
    b.apply(dict(type="status", phase="IDLE"))
    pump()
    assert b.phase == "done"
    q = cyan_by_quadrant(win, mark)
    assert q["TR"] > 0 and q["BR"] == q["BL"] == q["TL"] == 0, q
    assert mark.findChildren(QObject, "markOrbit")[0].property("rotation") == 0
