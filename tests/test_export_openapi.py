"""The schema export tool does not take a flag for a file name."""

import importlib.util
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "export_openapi.py"


@pytest.mark.parametrize("flag", ["--help", "-h", "--out"])
def test_a_flag_writes_nothing(flag, tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("export_openapi", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["export_openapi.py", flag])
    assert tool.main() == 2
    assert list(tmp_path.iterdir()) == []
