"""test_vision_no_guessed_click.py — a button that cannot be found is not clicked.

Seen live: looking for a button that did not exist, the vision loop clicked the
spot the model had guessed.

All-stub. The screen, the model and the mouse are fakes.

Run: py -3.11 -m pytest tests/test_vision_no_guessed_click.py -q
"""

from __future__ import annotations

import pytest

import assistant.io.screen as screen_mod
import assistant.llm as llm_mod
from assistant.automation.vision import agent


class Mouse:
    def __init__(self):
        self.did = []

    def size(self):
        return (1920, 1080)

    def click(self, x, y):
        self.did.append((x, y))

    doubleClick = click

    def typewrite(self, text, **kw):
        self.did.append(text)


@pytest.fixture
def mouse(monkeypatch):
    fake = Mouse()
    monkeypatch.setattr(agent, "pyautogui", fake)
    monkeypatch.setattr(screen_mod, "capture_screenshot_base64", lambda: "zz")
    return fake


def on_screen(monkeypatch, blocks=(), image_search=None):
    monkeypatch.setattr(screen_mod, "list_ocr_blocks", lambda **kw: list(blocks))
    monkeypatch.setattr(llm_mod, "locate_element_bbox", lambda *a: image_search)


def block(text, x, y):
    return {"text": text, "x": x, "y": y}


@pytest.mark.parametrize("double", [False, True])
def test_a_label_neither_search_finds_is_not_clicked(monkeypatch, mouse, double):
    on_screen(monkeypatch, [block("File", 40, 60)])
    result = agent.vision_guided_click(441, 221, "Publish", double)
    assert mouse.did == []
    assert agent._action_failed(result) and "Publish" in result


def test_a_label_read_off_the_screen_is_clicked(monkeypatch, mouse):
    on_screen(monkeypatch, [block("Publish", 450, 230)])
    agent.vision_guided_click(441, 221, "Publish")
    assert mouse.did == [(450, 230)]


def test_a_label_read_exactly_where_it_was_guessed_is_clicked(monkeypatch, mouse):
    on_screen(monkeypatch, [block("Publish", 441, 221)])
    agent.vision_guided_click(441, 221, "Publish")
    assert mouse.did == [(441, 221)]


@pytest.mark.parametrize("label", ["OK", "New", "Cut"])
def test_a_short_label_can_be_found(monkeypatch, mouse, label):
    on_screen(monkeypatch, [block(label, 450, 230)])
    agent.vision_guided_click(441, 221, label)
    assert mouse.did == [(450, 230)]


def test_a_short_label_is_not_found_inside_another_word(monkeypatch, mouse):
    on_screen(monkeypatch, [block("Newsletter", 450, 230)])
    agent.vision_guided_click(441, 221, "New")
    assert mouse.did == []


def test_the_image_search_finding_it_is_enough(monkeypatch, mouse):
    on_screen(monkeypatch, image_search=(300, 400))
    agent.vision_guided_click(441, 221, "Publish")
    assert mouse.did == [(300, 400)]


@pytest.mark.parametrize("label", ["", "×"])
def test_a_control_with_no_readable_label_is_still_clicked(monkeypatch, mouse, label):
    on_screen(monkeypatch)
    agent.vision_guided_click(441, 221, label)
    assert mouse.did == [(441, 221)]
