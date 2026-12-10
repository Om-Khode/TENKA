"""Recovery diagnoses the page the step ran on, not whatever window has focus.

Live: a navigate in the automation browser failed its URL check, recovery
screenshotted the desktop, saw an unrelated page in the user's own browser, and
reported "false alarm, step OK".

Screen capture and the model are both replaced; nothing here touches the desktop.

Run with:  py -3.11 -m pytest tests/test_recovery_page_screenshot.py -v
"""
import base64
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant import llm  # noqa: E402
from assistant.automation import recovery  # noqa: E402
from assistant.io import screen  # noqa: E402

_STEP = {"type": "browser", "action": "navigate"}


@pytest.fixture
def seen(monkeypatch):
    """What reached the model, and how often the desktop was captured."""
    record = SimpleNamespace(images=[], desktop=0)

    def _desktop():
        record.desktop += 1
        return "DESKTOP"

    async def _vision(image_base64, **kwargs):
        record.images.append(image_base64)
        return SimpleNamespace(text='{"class": "success", "detail": "ok"}')

    monkeypatch.setattr(screen, "capture_screenshot_base64", _desktop)
    monkeypatch.setattr(llm, "get_vision_response", _vision)
    return record


class _Page:
    def __init__(self, fails=False):
        self.fails = fails

    async def screenshot(self, timeout=0):
        if self.fails:
            raise RuntimeError("page closed")
        return b"PAGE"


@pytest.mark.asyncio
async def test_a_page_is_judged_by_its_own_screenshot(seen):
    await recovery._diagnose("goal", "obs", _STEP, page=_Page())
    assert seen.images == [base64.b64encode(b"PAGE").decode("ascii")]
    assert seen.desktop == 0


@pytest.mark.asyncio
async def test_a_failed_page_capture_is_unknown_not_the_desktop(seen):
    out = await recovery._diagnose("goal", "obs", _STEP, page=_Page(fails=True))
    assert out["class"] == "unknown"
    assert seen.images == [] and seen.desktop == 0


@pytest.mark.parametrize("page", [None, object()])
@pytest.mark.asyncio
async def test_without_a_capturing_page_the_desktop_is_used(seen, page):
    await recovery._diagnose("goal", "obs", _STEP, page=page)
    assert seen.images == ["DESKTOP"]


@pytest.mark.asyncio
async def test_attempt_recovery_hands_its_page_to_the_diagnosis(seen):
    await recovery.attempt_recovery(
        step=_STEP, goal="goal",
        verify_result=SimpleNamespace(observation="URL mismatch"), page=_Page())
    assert seen.images == [base64.b64encode(b"PAGE").decode("ascii")]
