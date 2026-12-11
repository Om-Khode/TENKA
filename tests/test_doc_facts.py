"""Numbers and folder names in the docs match the code.

Reads files only. CLAUDE.md and ARCHITECTURE.md are checked when present.
"""

import re
import tomllib
from pathlib import Path

import pytest

from assistant import config
from assistant.storage.db import Database

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = [
    "TENKA_Architecture.md", "README.md", "CONTRIBUTING.md",
    ".claude/rules/storage.md", ".claude/rules/llm-and-intents.md",
]
LOCAL = ["CLAUDE.md", "ARCHITECTURE.md"]
DOCS = PUBLIC + [name for name in LOCAL if (ROOT / name).is_file()]


def _text(name):
    return (ROOT / name).read_text(encoding="utf-8")


def _contracts():
    with open(ROOT / "pyproject.toml", "rb") as handle:
        return len(tomllib.load(handle)["tool"]["importlinter"]["contracts"])


def _repos():
    return len([p for p in (ROOT / "assistant" / "storage" / "repos").glob("*.py")
                if p.name != "__init__.py"])


FACTS = {
    "schema": (r"current schema:? \**v(\d+)", lambda: Database._LATEST_VERSION),
    "repos": (r"\b(\d+) repos\b", _repos),
    "intents": (r"\b(\d+) intents\b", lambda: len(config.INTENTS)),
    "contracts": (r"\b(\d+) import contracts\b", _contracts),
}


@pytest.mark.parametrize("fact", FACTS)
def test_every_stated_number_is_true(fact):
    pattern, truth = FACTS[fact]
    stated = [(name, int(found)) for name in DOCS
              for found in re.findall(pattern, _text(name), re.IGNORECASE)]
    assert [n for n, _ in stated if n in PUBLIC], f"no public doc states {fact}"
    assert [(n, v) for n, v in stated if v != truth()] == []


@pytest.mark.parametrize("name", ["TENKA_Architecture.md", *[
    n for n in ["ARCHITECTURE.md"] if (ROOT / n).is_file()]])
def test_every_package_is_in_the_folder_map(name):
    packages = [p.name for p in (ROOT / "assistant").iterdir()
                if p.is_dir() and p.name != "__pycache__"
                and any(p.rglob("*.py"))]
    assert packages, "walked nothing"
    text = _text(name)
    assert [p for p in packages if not re.search(rf"^  {p}/", text, re.M)] == []
