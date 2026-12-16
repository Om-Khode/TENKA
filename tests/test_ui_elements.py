"""test_ui_elements.py — the numbered list of controls in a window, and pressing one.

All-stub: a fake driver stands in for UI Automation. Nothing is read from the
screen, clicked or typed.

Run: py -3.11 -m pytest tests/test_ui_elements.py -q
"""

from __future__ import annotations

from assistant.automation import ui_elements as ui

AREA = (0, 0, 1000, 1000)


def raw(name, kind="button", rect=(100, 100, 200, 140), **kw):
    return ui.Raw(kind=kind, name=name, rect=rect, handle=kw.pop("handle", name), **kw)


class Driver:
    def __init__(self, raws, hits=(), containers=None, after=None, how="invoke", gone=()):
        self.raws, self.hits, self.containers = list(raws), set(hits), containers or {}
        self.after, self.how, self.gone = after or {}, how, set(gone)
        self.acted, self.clicked, self.asked = [], [], []

    def read(self, hwnd):
        return AREA, list(self.raws)

    def screen_size(self):
        return 1000, 1000

    def hit(self, x, y, handle):
        return handle in self.hits

    def container(self, handle):
        self.asked.append(handle)
        return self.containers.get(handle, "")

    def current(self, handle):
        if handle in self.gone:
            return None
        for r in self.raws:
            if r.handle == handle:
                changed = self.after.get(handle)
                return changed if changed and self.acted else r
        return None

    def activate(self, handle):
        if self.how:
            self.acted.append(handle)
        return self.how

    def click(self, x, y):
        self.clicked.append((x, y))
        self.acted.append("click")


def names(snapshot):
    return [e.name for e in snapshot.elements]


# ─── What is listed ──────────────────────────────────────────────────────────


def test_only_named_enabled_controls_inside_the_window_are_listed():
    d = Driver([
        raw("ok"),
        raw(""),                                   # unnamed
        raw("off", enabled=False),
        raw("elsewhere", rect=(2000, 2000, 2100, 2040)),
        raw("empty", rect=(0, 0, 0, 0)),
    ])
    assert names(ui.snapshot(1, d)) == ["ok"]


def test_a_control_flagged_off_screen_is_listed_only_if_it_is_really_there():
    d = Driver([raw("seen", offscreen=True), raw("hidden", offscreen=True)], hits={"seen"})
    assert names(ui.snapshot(1, d)) == ["seen"]


def test_the_list_is_capped():
    d = Driver([raw(f"b{i}") for i in range(ui.LIMIT + 40)])
    assert len(ui.snapshot(1, d).elements) == ui.LIMIT


def test_ids_are_never_reused_between_snapshots():
    d = Driver([raw("a"), raw("b")])
    first, second = ui.snapshot(1, d), ui.snapshot(1, d)
    assert not {e.id for e in first.elements} & {e.id for e in second.elements}


def test_a_failure_to_read_gives_an_empty_list():
    class Broken(Driver):
        def read(self, hwnd):
            raise OSError("zz")
    assert ui.snapshot(1, Broken([])).elements == ()


def test_a_container_is_named_only_where_two_controls_share_a_name():
    d = Driver([raw("Close", handle="c1"), raw("Close", handle="c2"), raw("Save")],
               containers={"c1": "Editor", "c2": "Terminal", "Save": "Bar"})
    by_handle = {e.handle: e for e in ui.snapshot(1, d).elements}
    assert (by_handle["c1"].container, by_handle["c2"].container) == ("Editor", "Terminal")
    assert by_handle["Save"].container == "" and d.asked == ["c1", "c2"]


def test_each_line_says_kind_name_position_and_only_a_reported_state():
    d = Driver([raw("Mute", state="on"), raw("Play", rect=(400, 800, 600, 900))])
    lines = ui.render(ui.snapshot(1, d)).splitlines()
    assert lines[0].endswith('button "Mute" @15,12 [on]')
    assert lines[1].endswith('button "Play" @50,85')


def test_a_name_cannot_break_out_of_its_line():
    d = Driver([raw('x"\n#99 button "fake')])
    assert len(ui.render(ui.snapshot(1, d)).splitlines()) == 1


# ─── Finding one by name ─────────────────────────────────────────────────────


def test_find_prefers_the_exact_name_and_refuses_to_guess():
    s = ui.snapshot(1, Driver([raw("File"), raw("New File"), raw("Open Recent File"),
                               raw("Go", handle="g1"), raw("Go", handle="g2")]))
    assert ui.find(s, "file").name == "File"
    assert ui.find(s, "new file").name == "New File"
    assert ui.find(s, "recent").name == "Open Recent File"
    assert ui.find(s, "go") is None            # two of them
    assert ui.find(s, "ile") is None           # part of a word
    assert ui.find(s, "") is None


# ─── Pressing ────────────────────────────────────────────────────────────────


def press(driver, element_name=None, element_id=None):
    s = ui.snapshot(1, driver)
    e = s.elements[0]
    return ui.press(s, e.id if element_id is None else element_id,
                    e.name if element_name is None else element_name, driver)


def test_a_control_is_pressed_through_its_pattern_without_the_mouse():
    d = Driver([raw("Go")])
    r = press(d)
    assert r.ok and d.acted == ["Go"] and d.clicked == []
    assert not r.confirmed                     # a press says nothing about its effect


def test_a_control_with_no_pattern_is_clicked_at_its_centre():
    d = Driver([raw("Go")], how="")
    r = press(d)
    assert r.ok and d.clicked == [(150, 120)] and not r.confirmed


def test_a_state_read_back_and_changed_confirms_the_press():
    d = Driver([raw("Mute", state="off")], how="toggle", after={"Mute": raw("Mute", state="on")})
    r = press(d)
    assert r.confirmed and "now on" in r.text


def test_a_state_that_did_not_change_does_not_confirm():
    d = Driver([raw("Mute", state="off")], how="toggle")
    assert not press(d).confirmed


def test_stale_ids_and_changed_names_are_never_pressed():
    for kwargs in ({"element_id": 10_000_000}, {"element_name": "Something else"}):
        d = Driver([raw("Go")])
        r = press(d, **kwargs)
        assert not r.ok and r.text.startswith(ui.CHANGED) and d.acted == []


def test_a_control_that_changed_since_the_list_is_not_pressed():
    d = Driver([raw("Pause")])
    s = ui.snapshot(1, d)
    d.raws = [raw("Play", handle="Pause")]
    r = ui.press(s, s.elements[0].id, "Pause", d)
    assert not r.ok and d.acted == []


def test_a_control_that_vanished_is_not_pressed():
    d = Driver([raw("Go")])
    s = ui.snapshot(1, d)
    d.gone = {"Go"}
    assert not ui.press(s, s.elements[0].id, "Go", d).ok and d.acted == []


# ─── The real driver's own logic, over a fake UI Automation ──────────────────


class Null:
    """What comtypes returns for "no element": not None, only false."""

    def __bool__(self):
        return False

    @property
    def CurrentName(self):
        raise OSError("invalid pointer")


class Walker:
    def GetParentElement(self, node):
        return Null()


class FakeAutomation:
    ControlViewWalker = Walker()

    def __init__(self, at_point):
        self.at_point = at_point

    def ElementFromPoint(self, point):
        return self.at_point

    def CompareElements(self, a, b):
        if not a:
            raise OSError("invalid pointer")
        return a is b


def real_driver(at_point):
    d = object.__new__(ui._UIA)
    d.uia = FakeAutomation(at_point)
    d.api = type("Api", (), {"tagPOINT": staticmethod(lambda x, y: (x, y))})
    return d


def test_reaching_the_top_of_the_tree_is_not_an_error():
    other, wanted = type("Node", (), {"CurrentName": ""})(), object()
    assert real_driver(other).hit(1, 1, wanted) is False
    assert real_driver(Null()).hit(1, 1, wanted) is False
    assert real_driver(other).container(other) == ""


def test_one_control_that_cannot_be_checked_does_not_empty_the_list():
    class Flaky(Driver):
        def hit(self, x, y, handle):
            raise OSError("zz")
    d = Flaky([raw("seen"), raw("flagged", offscreen=True)])
    assert names(ui.snapshot(1, d)) == ["seen"]
