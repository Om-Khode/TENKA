"""The focused-control reader, against fake elements. Never touches UI Automation."""
import pytest

from assistant.automation import focus_reader
from assistant.automation.focus_reader import read_element, read_focused_control

UIA = focus_reader._Constants


class Span:
    """A caret range over `before` (outside the control) + `own` (inside it)."""
    def __init__(self, own, before="", clamp_fails=False):
        self.own, self.before, self.clamp_fails = own, before, clamp_fails
        self.outside = False
        self.moved = None

    def Clone(self):
        return self

    def MoveEndpointByUnit(self, endpoint, unit, count):
        self.moved = (endpoint, unit, count)
        self.outside = bool(self.before)

    def CompareEndpoints(self, *_):
        if self.clamp_fails:
            raise OSError("no")
        return -1 if self.outside else 0

    def MoveEndpointByRange(self, *_):
        self.outside = False

    def GetText(self, _):
        return (self.before if self.outside else "") + self.own


class Pattern:
    DocumentRange = object()

    def __init__(self, span, length=1):
        self.span, self.length = span, length

    def GetSelection(self):
        pattern = self

        class Selection:
            Length = pattern.length

            def GetElement(self, _):
                return pattern.span
        return Selection()

    def QueryInterface(self, _):
        return self


class Element:
    """Exposes only what a focused-control read needs. Anything else -- a tree
    walk, a value pattern -- raises AttributeError."""
    __slots__ = ("password", "pattern", "asked", "CurrentProcessId")

    def __init__(self, pattern=None, password=0, pid=7):
        self.pattern, self.password, self.asked = pattern, password, []
        self.CurrentProcessId = pid

    @property
    def CurrentIsPassword(self):
        if self.password is None:
            raise OSError("unknown")
        return self.password

    def GetCurrentPattern(self, pattern_id):
        self.asked.append(pattern_id)
        return self.pattern


def element(text="hello", **span):
    return Element(Pattern(Span(text, **span)))


def read(el, limit=100):
    return read_element(el, limit=limit, uia=UIA)


def test_reads_text_before_the_caret():
    el = element("typed words")
    assert read(el, limit=50) == ("ok", "typed words")
    assert el.pattern.span.moved == (UIA.TextPatternRangeEndpoint_Start,
                                     UIA.TextUnit_Character, -50)
    assert el.asked == [UIA.UIA_TextPatternId]


def test_keeps_only_the_last_limit_characters():
    assert read(element("abcdefghij"), limit=4) == ("ok", "ghij")


@pytest.mark.parametrize("password,status", [(1, "protected"), (None, "protection_unknown")])
def test_protected_or_unknown_never_asks_for_a_pattern(password, status):
    el = Element(Pattern(Span("secret")), password=password)
    assert read(el) == (status, "")
    assert el.asked == []


def test_text_outside_the_control_is_cut():
    assert read(element("mine", before="OTHER TAB TITLES ")) == ("ok", "mine")


def test_failing_bound_reads_nothing():
    status, text = read(element("mine", before="x", clamp_fails=True))
    assert text == "" and status.startswith("error:")


@pytest.mark.parametrize("pattern,status", [
    (None, "no_text_pattern"),
    (Pattern(Span("x"), length=0), "no_caret"),
])
def test_missing_pattern_or_caret(pattern, status):
    assert read(Element(pattern)) == (status, "")


def test_whitespace_is_collapsed_and_blank_is_empty():
    # Line breaks are kept (blank lines dropped): a secret on a line of its
    # own must still be recognisable as one.
    assert read(element("a    \r\n\n   b  ")) == ("ok", "a\nb")
    assert read(element("   \r\n   ")) == ("empty", "")


def focused(el, allowed, window="someapp"):
    return read_focused_control(limit=100, allowed=allowed,
                                get_focused=lambda: (el, UIA),
                                foreground_name=lambda: window,
                                process_name=lambda pid: {7: "someapp"}.get(pid, ""))


def test_policy_follows_the_process_of_the_element_read():
    asked = []
    got = focused(element("words"), lambda app: asked.append(app) or True)
    assert (got.app, got.status, got.text) == ("someapp", "ok", "words")
    assert asked == ["someapp", "someapp"]  # element, then window


def test_disallowed_app_is_never_read():
    el = element("words")
    got = focused(el, lambda app: False)
    assert (got.status, got.text) == ("not_allowed", "") and el.asked == []


def test_unnamed_process_is_never_read():
    el = Element(Pattern(Span("words")), pid=99)
    assert focused(el, lambda app: True).status == "not_allowed" and el.asked == []


def test_no_focused_element_reads_nothing():
    def boom():
        raise OSError("elevated window")
    got = read_focused_control(limit=10, allowed=lambda a: True, get_focused=boom)
    assert got.text == "" and got.status == "error:OSError"


# A host process can own the focused element of another app's window.
def test_the_window_app_must_be_allowed_too():
    el = element("words")
    got = focused(el, lambda app: app != "outerapp", window="outerapp")
    assert got.status == "not_allowed" and el.asked == []


def test_the_window_app_is_reported():
    got = focused(element("words"), lambda app: True, window="outerapp")
    assert (got.app, got.window_app, got.status) == ("someapp", "outerapp", "ok")


def test_unnamed_window_is_never_read():
    el = element("words")
    assert focused(el, lambda app: True, window="").status == "not_allowed"
    assert el.asked == []


def test_a_skipped_process_is_refused_before_anything_is_asked():
    el, named = element("words"), []
    got = read_focused_control(limit=100, allowed=lambda a: True,
                               get_focused=lambda: (el, UIA),
                               foreground_name=lambda: "someapp",
                               process_name=lambda pid: named.append(pid) or "someapp",
                               skip_pid=lambda pid: pid == 7)
    assert (got.status, got.text) == ("own_process", "")
    assert el.asked == [] and named == []
    other = Element(Pattern(Span("words")), pid=8)
    got = read_focused_control(limit=100, allowed=lambda a: True,
                               get_focused=lambda: (other, UIA),
                               foreground_name=lambda: "someapp",
                               process_name=lambda pid: "someapp",
                               skip_pid=lambda pid: pid == 7)
    assert (got.status, got.text) == ("ok", "words"), "control: others are read"
