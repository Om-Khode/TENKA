"""A secret already typed into a page never leaves the perception layer."""

import asyncio

import pytest

from assistant.automation.browser import dom

SECRET = "hunter2-not-real"


class _Page:
    url = "https://site.example/login"

    def __init__(self, element):
        self._element = element

    async def evaluate(self, _js, _arg=None):
        return {"elements": [self._element], "viewport": [800, 600]}

    def locator(self, selector):
        return selector


def _read(**fields):
    element = {
        "idx": 0, "tag": "input", "role": "textbox", "name": "Field",
        "value": SECRET, "bounds": [0, 0, 100, 20], "visible": True,
        "enabled": True, **fields,
    }
    tree = asyncio.run(dom.read_page_dom(_Page(element), use_cache=False))
    return tree.elements[0]


@pytest.mark.parametrize("fields", [
    {"type": "password"},
    {"type": "PASSWORD"},
    {"type": "text", "autocomplete": "cc-number"},
    {"type": "text", "autocomplete": "one-time-code"},
    {"type": "text", "autocomplete": "section-a current-password"},
])
def test_secret_values_are_hidden(fields):
    element = _read(**fields)
    assert SECRET not in repr(element)
    assert element.value, "a filled field must still read as filled"


def test_empty_password_stays_empty():
    assert _read(type="password", value="").value == ""


def test_ordinary_values_are_kept():
    assert _read(type="text").value == SECRET
