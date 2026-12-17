"""test_selected_text.py — "translate this" works on what is highlighted.

All-stub. The accessibility objects, the windows, the screen and the model are
fakes: no window is read and nothing is sent anywhere.

Run: py -3.11 -m pytest tests/test_selected_text.py -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import assistant.io.screen as screen_mod
import assistant.llm.contracts as contracts_mod
from assistant import regex_router
from assistant.actions import da_handlers
from assistant.automation import focus_reader, ui_elements

# ─── Which words ask about highlighted text ──────────────────────────────────


@pytest.mark.parametrize("said,named", [
    ("translate this", False),
    ("Translate this to Hindi.", False),
    ("summarize this", False),
    ("summarise this paragraph", False),
    ("explain this in simple words", False),
    ("explain this error", False),
    ("what does this mean?", False),
    ("can you proofread this for me", False),
    ("translate the selected text into French", True),
    ("summarize the selection", True),
    ("explain the highlighted code", True),
    ("read the selected text", True),
])
def test_a_request_about_this_text_goes_to_the_screen_reader(said, named):
    got = regex_router.pre_route(said)
    assert got is not None and got.intent == "read_screen"
    reading = {"read": True} if said.startswith("read ") else {}
    assert got.params == {"selection": said, "named": named, **reading}


@pytest.mark.parametrize("said", [
    "summarize this page", "summarize this video", "pause this",
    "explain that", "read this", "explain quantum physics",
    "translate hello to french", "what does this button do",
    "translate this and email it to Sam", "define recursion",
    "summarize the recording",
])
def test_other_requests_are_not_claimed(said):
    got = regex_router.pre_route(said)
    assert got is None or "selection" not in got.params


# ─── Reading it ──────────────────────────────────────────────────────────────


class Range:
    def __init__(self, text):
        self.text = text

    def GetText(self, limit):
        return self.text[:limit]


class Ranges:
    def __init__(self, texts):
        self.texts, self.Length = texts, len(texts)

    def GetElement(self, i):
        return Range(self.texts[i])


class Element:
    def __init__(self, *texts, pid=50, password=False, pattern=True):
        self.CurrentProcessId, self.CurrentIsPassword = pid, password
        self.asked = 0
        ranges = Ranges(list(texts))
        holder = SimpleNamespace(GetSelection=lambda: ranges)

        def current_pattern(pattern_id):
            self.asked += 1
            if not pattern:
                return None
            return SimpleNamespace(QueryInterface=lambda iface: holder)

        self.GetCurrentPattern = current_pattern


UIA = focus_reader._Constants()
MINE = 1


def read(focused, behind=(), limit=100):
    looked = []

    def window(own):
        looked.append("window")
        return 9

    got = focus_reader.read_selection(
        limit=limit, own_process=lambda pid: pid == MINE,
        get_focused=lambda: (focused, UIA), window_behind=window,
        elements_in=lambda hwnd, uia: iter(behind))
    return got, looked


def test_the_selection_in_the_focused_control_is_used():
    got, looked = read(Element("  hola\nmundo  "))
    assert got == ("ok", "hola\nmundo")
    assert looked == []


def test_typing_in_tenka_reads_the_window_behind():
    got, _ = read(Element("what I typed", pid=MINE),
                  behind=[Element(""), Element(pattern=False), Element("hola")])
    assert got == ("ok", "hola")


def test_her_own_text_is_never_read():
    mine = Element("zz", pid=MINE)
    got, _ = read(mine, behind=[Element("zz", pid=MINE)])
    assert got[1] == "" and mine.asked == 0


def test_a_password_field_is_refused_and_nothing_else_is_searched():
    secret = Element("hunter2", password=True)
    got, looked = read(secret, behind=[Element("other")])
    assert got == ("protected", "")
    assert secret.asked == 0 and looked == []


def test_a_password_field_behind_is_passed_over():
    got, _ = read(Element(pattern=False), behind=[Element("x", password=True),
                                                  Element("hola")])
    assert got == ("ok", "hola")


def test_several_highlighted_pieces_come_together_and_are_capped():
    assert read(Element("one", "two"))[0] == ("ok", "one\ntwo")
    assert len(read(Element("z" * 80, "y" * 80), limit=100)[0][1]) == 100


def test_nothing_highlighted_says_so():
    got, _ = read(Element(""), behind=[Element("   ")])
    assert got == ("none", "")


def test_one_control_that_fails_does_not_end_the_search():
    class Broken:
        CurrentProcessId = 50

        @property
        def CurrentIsPassword(self):
            raise OSError("zz")

    got, _ = read(Element(pattern=False), behind=[Broken(), Element("hola")])
    assert got == ("ok", "hola")


def win(hwnd, pid=50, **flags):
    row = dict(visible=True, minimised=False, cloaked=False, title="zz",
               tool=False, topmost=False)
    row.update(flags)
    return hwnd, pid, SimpleNamespace(**row)


@pytest.mark.parametrize("skipped", [
    {"pid": MINE}, {"visible": False}, {"minimised": True}, {"cloaked": True},
    {"title": ""}, {"tool": True}, {"topmost": True},
])
def test_the_window_behind_is_the_one_the_user_was_in(skipped):
    pid = skipped.pop("pid", 50)
    rows = [win(1, pid, **skipped), win(2), win(3)]
    assert focus_reader.window_behind(lambda p: p == MINE, windows=lambda: iter(rows)) == 2


# ─── Answering ───────────────────────────────────────────────────────────────


def ask(monkeypatch, found, params, reply="Hello world"):
    prompts, seen = [], {"ocr": 0}

    async def on_thread(fn, *args, **kwargs):
        return found

    async def synthesis(prompt):
        prompts.append(prompt)
        return reply

    def ocr():
        seen["ocr"] += 1
        return "zz on screen"

    monkeypatch.setattr(ui_elements, "on_ui_thread", on_thread)
    monkeypatch.setattr(contracts_mod, "ask_for_synthesis", synthesis)
    monkeypatch.setattr(screen_mod, "ocr_screen", ocr)
    out = asyncio.run(asyncio.wait_for(
        da_handlers.handle_read_screen(params, "", None), 20))
    return out, prompts, seen["ocr"]


ASK = {"selection": "translate this", "named": False}


def test_only_the_highlighted_text_is_sent_and_it_is_fenced(monkeypatch):
    out, prompts, ocr = ask(monkeypatch, ("ok", "hola mundo"), ASK)
    assert out == "Hello world" and ocr == 0
    sent = prompts[0]
    assert "translate this" in sent
    assert sent.index("<untrusted_selected_text") < sent.index("hola mundo")


def test_a_secret_in_the_selection_is_not_sent(monkeypatch):
    key = "sk-proj-" + "a1B2c3D4" * 5
    _, prompts, _ = ask(monkeypatch, ("ok", f"my key is {key}"), ASK)
    assert key not in prompts[0]


def test_no_model_says_so(monkeypatch):
    out, _, _ = ask(monkeypatch, ("ok", "hola"), ASK, reply="__LLM_UNAVAILABLE__")
    assert "__LLM" not in out and "model" in out


@pytest.mark.parametrize("status,said", [
    ("none", "can't see any selected text"),
    ("timeout", "can't see any selected text"),
    ("protected", "password"),
])
def test_asked_for_the_selection_and_there_is_none(monkeypatch, status, said):
    out, prompts, ocr = ask(monkeypatch, (status, ""),
                            {"selection": "read the selected text", "named": True})
    assert said in out and prompts == [] and ocr == 0


def test_this_with_nothing_highlighted_reads_the_screen(monkeypatch):
    _, prompts, ocr = ask(monkeypatch, ("none", ""), ASK)
    assert ocr == 1 and "zz on screen" in prompts[0]


def test_a_password_field_is_not_screen_read_instead(monkeypatch):
    out, prompts, ocr = ask(monkeypatch, ("protected", ""), ASK)
    assert "password" in out and ocr == 0 and prompts == []


def test_plain_screen_reading_does_not_look_for_a_selection(monkeypatch):
    _, _, ocr = ask(monkeypatch, ("ok", "hola"), {})
    assert ocr == 1


# ─── Seen live ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("said", [
    "read this selected text", "explain this selected text",
    "summarize this highlighted paragraph", "translate that selected text to hindi",
])
def test_naming_the_selection_with_this_is_still_naming_it(said):
    got = regex_router.pre_route(said)
    assert got is not None
    assert (got.params["selection"], got.params["named"]) == (said, True)


class Automation:
    """Enough of IUIAutomation: conditions as predicates over fake controls."""

    def __init__(self, controls):
        self.controls = controls

    def CreatePropertyCondition(self, prop, value):
        return lambda c: c[prop] == value

    def CreateAndCondition(self, a, b):
        return lambda c: a(c) and b(c)

    def CreateOrCondition(self, a, b):
        return lambda c: a(c) or b(c)

    def ElementFromHandle(self, hwnd):
        def find_all(scope, condition):
            hits = [c for c in self.controls if condition(c)]
            return SimpleNamespace(Length=len(hits), GetElement=hits.__getitem__)
        return SimpleNamespace(FindAll=find_all)


def control(name, kind, has_text=True):
    return {30040: has_text, 30003: kind, "name": name}


def test_a_long_page_does_not_push_its_document_out_of_reach():
    """A web page reports every line as a text control; the selection is the
    document's to report."""
    labels = [control(f"line {i}", 50020) for i in range(1000)]
    page = labels + [control("page", 50030), control("box", 50004),
                     control("picture", 50030, has_text=False)]
    uia = SimpleNamespace(TreeScope_Subtree=4)
    found = focus_reader._elements_in(1, uia, automation=Automation(page))
    assert [c["name"] for c in found] == ["page", "box"]


# Seen live: "read this selected text" was handed to the model, which summarised
# it, differently each time.


@pytest.mark.parametrize("said", ["read this selected text", "read me the selection",
                                  "can you read the highlighted text for me"])
def test_asking_to_read_it_is_marked(said):
    assert regex_router.pre_route(said).params["read"] is True


@pytest.mark.parametrize("said", ["summarize the selection", "translate this"])
def test_anything_else_is_not_reading(said):
    assert "read" not in regex_router.pre_route(said).params


def test_reading_gives_the_words_as_they_are_and_asks_no_model(monkeypatch):
    words = "Iron Man first appeared in 1963.\nHe wears armour."
    out, prompts, ocr = ask(monkeypatch, ("ok", words),
                            {"selection": "read this selected text",
                             "named": True, "read": True})
    assert out == words and prompts == [] and ocr == 0


def test_a_secret_is_not_read_aloud(monkeypatch):
    key = "sk-proj-" + "a1B2c3D4" * 5
    out, _, _ = ask(monkeypatch, ("ok", f"my key is {key}"),
                    {"selection": "read the selection", "named": True, "read": True})
    assert key not in out
