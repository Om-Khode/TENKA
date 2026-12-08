"""A planner camera frame stays off disk unless saving was asked for (KI-47).

The camera and the vision model are both faked; nothing here opens a device.

Run: py -3.11 -m pytest tests/test_vision_frame_not_saved.py -v
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402

from assistant import config, llm  # noqa: E402
from assistant.actions.planner import pseudo_tools  # noqa: E402


@pytest.fixture()
def camera(tmp_path, monkeypatch):
    """A fake cv2 whose `imwrite` really writes, and a fake vision model."""

    class _Capture:
        def __init__(self, _index):
            pass

        def isOpened(self):
            return True

        def set(self, *_):
            pass

        def read(self):
            return True, object()

        def release(self):
            pass

    cv2 = types.ModuleType("cv2")
    cv2.VideoCapture = _Capture
    cv2.CAP_PROP_FRAME_WIDTH = 3
    cv2.CAP_PROP_FRAME_HEIGHT = 4
    cv2.IMWRITE_JPEG_QUALITY = 1
    cv2.imwrite = lambda path, _frame: bool(Path(path).write_bytes(b"jpg"))
    cv2.imencode = lambda *_: (True, b"jpg")
    monkeypatch.setitem(sys.modules, "cv2", cv2)

    seen = []

    async def _vision(**kwargs):
        seen.append(kwargs["image_base64"])
        return types.SimpleNamespace(text="a red mug")

    async def _no_wait(_secs):
        return None

    monkeypatch.setattr(llm, "get_vision_response", _vision)
    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    monkeypatch.setattr(config, "CAMERA_ENABLED", True)
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path)
    return tmp_path, seen


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def test_saving_frames_is_off_unless_the_environment_says_so():
    import os
    if "DEBUG_CAPTURES" not in os.environ:
        assert config.DEBUG_CAPTURES is False


def test_no_frame_is_written_by_default(camera, monkeypatch):
    root, seen = camera
    monkeypatch.setattr(config, "DEBUG_CAPTURES", False)

    result = asyncio.run(pseudo_tools.run_vision_analyze_step("what is this"))

    assert result == "a red mug" and seen, "the step itself stopped working"
    assert _files(root) == []


def test_the_frame_is_written_when_asked_for(camera, monkeypatch):
    root, _ = camera
    monkeypatch.setattr(config, "DEBUG_CAPTURES", True)

    asyncio.run(pseudo_tools.run_vision_analyze_step("what is this"))

    assert [p.parent.name for p in _files(root)] == ["debug_captures"]
