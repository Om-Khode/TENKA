"""An unimportable `face_recognition` must not take the assistant down.

Live: "no, it's Sydney" was classified as `meet_face`; that handler imports
`face_recognition` first; on a machine whose `face_recognition_models` cannot
import (it needs `pkg_resources`, gone from setuptools 81+) the library prints an
install hint and calls `quit()`. `SystemExit` is not an `Exception`, so nothing
caught it: no traceback, no log line, a clean shutdown.
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "assistant"


@pytest.fixture
def library_that_quits(tmp_path, monkeypatch):
    """A `face_recognition` that does exactly what the real one does when its
    models are missing: `quit()` at import time."""
    pkg = tmp_path / "face_recognition"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise SystemExit\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "face_recognition", raising=False)


def test_premise_the_library_really_raises_system_exit(library_that_quits):
    with pytest.raises(SystemExit):
        import face_recognition  # noqa: F401


def test_the_loader_turns_a_quit_into_an_ordinary_exception(library_that_quits):
    from assistant import faces
    with pytest.raises(faces.FaceRecognitionUnavailable):
        faces.load_face_recognition()


def test_the_loader_also_covers_a_plain_missing_package(monkeypatch):
    from assistant import faces
    monkeypatch.setitem(sys.modules, "face_recognition", None)
    with pytest.raises(faces.FaceRecognitionUnavailable):
        faces.load_face_recognition()


def test_the_unavailable_error_is_an_exception_the_dispatcher_can_catch():
    from assistant import faces
    assert issubclass(faces.FaceRecognitionUnavailable, Exception)
    assert not issubclass(faces.FaceRecognitionUnavailable, SystemExit)


@pytest.mark.parametrize("handler,params", [
    ("handle_meet_face", {"name": "Sydney"}),
    ("handle_recognize_face", {}),
    ("handle_camera_look", {}),
])
def test_each_face_handler_answers_instead_of_exiting(
        library_that_quits, handler, params):
    from assistant.actions import camera
    reply = asyncio.run(getattr(camera, handler)(params, ""))
    assert reply == camera._FACE_UNAVAILABLE
    assert len(reply) < 120, "spoken replies stay short"


def test_the_library_functions_raise_something_catchable(library_that_quits):
    from assistant import faces
    with pytest.raises(faces.FaceRecognitionUnavailable):
        faces.add_face("Sam", _FakeEncoding(), None)


class _FakeEncoding:
    def tolist(self):
        return []


def test_nothing_imports_the_library_except_through_the_loader():
    """The structural guard: a new `import face_recognition` anywhere in the
    package brings the crash back for that call site."""
    walked = 0
    offenders = []
    for path in ROOT.rglob("*.py"):
        walked += 1
        tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(n.split(".")[0] == "face_recognition" for n in names):
                offenders.append((path.name, node.lineno))
    assert walked > 100, "walked nothing"
    # exactly one: the loader's own import inside faces.py
    assert [name for name, _ in offenders] == ["faces.py"], offenders


def test_the_failure_logs_the_fix_for_whoever_cloned_this(library_that_quits, caplog):
    from assistant import faces
    with caplog.at_level("WARNING", logger="faces"):
        with pytest.raises(faces.FaceRecognitionUnavailable):
            faces.load_face_recognition()
    assert "setuptools<81" in caplog.text


def test_requirements_pin_setuptools_below_the_pkg_resources_removal():
    """A fresh clone must get a setuptools that still ships pkg_resources."""
    req = (pathlib.Path(__file__).resolve().parents[1]
           / "requirements.txt").read_text(encoding="utf-8")
    lines = [l.split("#")[0].strip().replace(" ", "") for l in req.splitlines()]
    assert "setuptools<81" in lines
