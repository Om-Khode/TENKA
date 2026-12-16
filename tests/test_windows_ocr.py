"""test_windows_ocr.py — screen text is read by Windows first, EasyOCR if that fails.

All-stub: the recogniser, the screenshot and EasyOCR are fakes. Nothing on the
screen is captured.

Run: py -3.11 -m pytest tests/test_windows_ocr.py -q
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from PIL import Image

from assistant.io import screen, windows_ocr as wo


def word(text, x, y=10, w=None, h=12):
    return wo.Word(text, x, y, x + (w or 8 * len(text)), y + h)


def line(*texts, y=10, x=0, gap=4):
    out = []
    for t in texts:
        out.append(word(t, x, y))
        x = out[-1].x1 + gap
    return out


# ─── Where to click ──────────────────────────────────────────────────────────


def test_the_click_point_is_the_matched_words_not_the_line():
    menu = line("File", "Edit", "Selection", "View", gap=30)
    edit = menu[1]
    assert wo.find([menu], "edit") == [((edit.x0 + edit.x1) // 2, 16)]


def test_a_phrase_spans_its_words():
    words = line("Open", "the", "new", "file", "now")
    assert wo.find([words], "new file") == [((words[2].x0 + words[3].x1) // 2, 16)]


@pytest.mark.parametrize("text,searched,found", [
    ("Playlist", "play", 0),        # a short term matches whole words only
    ("display", "play", 0),
    ("Play", "play", 1),
    ("Preferences", "reference", 1),  # a longer one may sit inside a word
])
def test_short_terms_need_a_whole_word(text, searched, found):
    assert len(wo.find([line(text)], searched)) == found


def test_matches_come_top_to_bottom():
    low, high = line("Save", y=500), line("Save", y=40)
    assert [y for _, y in wo.find([low, high], "save")] == [46, 506]


def test_code_on_screen_is_not_a_button():
    assert wo.find([line('click_text("Submit")')], "submit") == []


@pytest.mark.parametrize("searched", ["", "nowhere"])
def test_no_match_is_empty(searched):
    assert wo.find([line("Submit")], searched) == []


def test_a_wide_gap_separates_two_phrases():
    blocks = wo.phrases([line("New", "File") + line("Open", "Folder", x=400)])
    assert [b.text for b in blocks] == ["New File", "Open Folder"]
    assert (blocks[0].x0, blocks[0].x1) == (0, 60)


# ─── Reading ─────────────────────────────────────────────────────────────────


def fake_recogniser(seen, lines):
    async def recognise(img):
        seen.append(img.size)
        return lines
    return recognise


def test_the_picture_is_enlarged_and_positions_are_given_back_in_its_own_pixels():
    seen = []
    with patch.object(wo, "_recognise", fake_recogniser(seen, [[wo.Word("a", 20, 40, 60, 80)]])), \
         patch.object(wo, "_max_side", lambda: 10000):
        lines = wo.read_lines(Image.new("RGB", (1920, 1080)))
    assert seen == [(3840, 2160)] and lines == [[wo.Word("a", 10, 20, 30, 40)]]


def test_a_picture_is_never_enlarged_past_what_the_reader_accepts():
    seen = []
    with patch.object(wo, "_recognise", fake_recogniser(seen, [])), \
         patch.object(wo, "_max_side", lambda: 2600):
        wo.read_lines(Image.new("RGB", (1920, 1080)))
    assert seen[0][0] == 2600


def test_reading_works_from_inside_the_event_loop():
    async def inside():
        return wo.read_lines(Image.new("RGB", (10, 10)))
    with patch.object(wo, "_recognise", fake_recogniser([], [line("hi")])), \
         patch.object(wo, "_max_side", lambda: 10000):
        assert asyncio.run(inside())


def test_a_reader_that_cannot_run_says_so():
    async def broken(img):
        raise OSError("no language pack")
    with patch.object(wo, "_recognise", broken), patch.object(wo, "_max_side", lambda: 10000):
        assert wo.read_lines(Image.new("RGB", (10, 10))) is None


# ─── What the screen module does with it ─────────────────────────────────────


class Easy:
    def __init__(self):
        self.calls = 0

    def readtext(self, array, detail=1):
        self.calls += 1
        box = [[100, 200], [140, 200], [140, 220], [100, 220]]
        return ["fallback"] if detail == 0 else [(box, "fallback", 0.99)]


def with_readers(lines, call):
    easy = Easy()
    with patch.object(screen, "capture_screenshot", lambda *a: Image.new("RGB", (20, 20))), \
         patch.object(screen, "_get_ocr_reader", lambda: easy), \
         patch.object(wo, "read_lines", lambda img: lines):
        return call(), easy.calls


def test_text_windows_can_read_never_loads_the_other_reader():
    got, calls = with_readers([line("Submit")], lambda: screen.find_text_on_screen("Submit"))
    assert got == [(24, 16)] and calls == 0


@pytest.mark.parametrize("lines", [None, [], [line("Other")]])
def test_a_search_windows_cannot_satisfy_goes_to_the_other_reader(lines):
    got, calls = with_readers(lines, lambda: screen.find_text_on_screen("fallback"))
    assert got == [(120, 210)] and calls == 1


def test_the_block_list_and_screen_text_come_from_windows():
    got, calls = with_readers([line("New", "File")], screen.list_ocr_blocks)
    assert got == [{"text": "New File", "x": 30, "y": 16, "confidence": 1.0}] and calls == 0
    got, calls = with_readers([line("New", "File"), line("Edit", y=40)], screen.ocr_screen)
    assert got == "New File Edit" and calls == 0


@pytest.mark.parametrize("lines", [None, []])
def test_the_block_list_and_screen_text_fall_back_when_windows_reads_nothing(lines):
    got, calls = with_readers(lines, screen.list_ocr_blocks)
    assert got[0]["text"] == "fallback" and calls == 1
    got, calls = with_readers(lines, screen.ocr_screen)
    assert got == "fallback" and calls == 1


# Seen live and reproduced: Windows reads "USER_TIMEZONE" as "USER" "TIMEZONE".


@pytest.mark.parametrize("on_screen", [["USER", "TIMEZONE-Asia/K01kata"],
                                       ["USER_TIMEZONE-Asia/Kolkata"]])
@pytest.mark.parametrize("searched", ["USER_TIMEZONE", "user timezone"])
def test_an_underscore_and_a_space_are_the_same(on_screen, searched):
    words = line(*on_screen)
    assert wo.find([words], searched) == [
        ((words[0].x0 + words[-1].x1) // 2, 16)]


# ─── Text that is the words beats text that merely contains them ─────────────


def test_an_exact_phrase_wins_over_a_sentence_above_it():
    question, button = line("Save", "your", "changes?", y=40), line("Save", y=500)
    assert wo.find([question, button], "save") == [(16, 506)]


@pytest.mark.parametrize("label", ["Save...", "Save:", "save"])
def test_trailing_punctuation_does_not_spoil_exactness(label):
    words = line(label, y=500)
    assert wo.find([line("Save", "all", y=40), words], "Save") == [
        ((words[0].x0 + words[0].x1) // 2, 506)]


def test_without_an_exact_phrase_every_match_is_kept():
    assert len(wo.find([line("Save", "all", y=40), line("Save", "as", y=500)], "save")) == 2


def test_two_exact_phrases_stay_top_first():
    found = wo.find([line("Save", y=500), line("Save", "all", y=20), line("Save", y=200)], "save")
    assert [y for _, y in found] == [206, 506]


def test_the_other_reader_prefers_an_exact_match_too():
    class Two(Easy):
        def readtext(self, array, detail=1):
            box = lambda y: [[0, y], [40, y], [40, y + 10], [0, y + 10]]
            return [(box(0), "fallback reader", 0.99), (box(300), "Fallback", 0.99)]

    with patch.object(screen, "capture_screenshot", lambda *a: Image.new("RGB", (20, 20))), \
         patch.object(screen, "_get_ocr_reader", lambda: Two()), \
         patch.object(wo, "read_lines", lambda img: []):
        assert screen.find_text_on_screen("fallback") == [(20, 305)]
