"""What TENKA knows about particular apps is data in `core/known_apps.py`.

Pure: imports the table and reads source files. Nothing here touches a window.
"""
import pathlib

import pytest

from assistant.core import known_apps

_ROOT = pathlib.Path(__file__).resolve().parent.parent / "assistant"


def _source(relative: str) -> str:
    return (_ROOT / relative).read_text(encoding="utf-8")


# ─── Typing one key at a time ────────────────────────────────────────────────

def test_an_app_that_cannot_take_text_gets_a_key_per_character():
    keys = known_apps.key_names_for_window("Calculator")
    assert keys == {"+": "add", "-": "subtract", "*": "multiply", "/": "divide"}


@pytest.mark.parametrize("title", ["Untitled - Notepad", "", None])
def test_other_windows_are_typed_into_normally(title):
    assert known_apps.key_names_for_window(title) is None


def test_a_new_row_is_enough_to_change_how_an_app_is_typed_into(monkeypatch):
    monkeypatch.setitem(known_apps.APP_FACTS, "abacus",
                        known_apps.AppFacts(key_names={"+": "add"}))
    assert known_apps.key_names_for_window("My Abacus") == {"+": "add"}


# ─── Opening an empty document before pasting ────────────────────────────────

@pytest.mark.parametrize("title", ["*notes.txt - Notepad", "*new 1 - Notepad++"])
def test_an_editor_with_unsaved_text_has_a_new_document_shortcut(title):
    assert known_apps.new_document_keys_for_window(title) == ("ctrl", "n")


@pytest.mark.parametrize("title", ["*main.py - Visual Studio Code", "", None])
def test_no_shortcut_is_guessed_for_other_windows(title):
    assert known_apps.new_document_keys_for_window(title) == ()


# ─── Browsers ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("suffix", [
    " - Google Chrome", " — Mozilla Firefox", " - Brave", " - Microsoft Edge",
])
def test_browser_window_endings_are_known(suffix):
    assert suffix in known_apps.browser_title_suffixes()


@pytest.mark.parametrize("name, exe", [
    ("chrome", "chrome.exe"), ("firefox", "firefox.exe"), ("edge", "msedge.exe"),
    ("brave", "brave.exe"), ("opera", "opera.exe"),
])
def test_each_browser_says_how_to_launch_it(name, exe):
    facts = known_apps.APP_FACTS[name]
    assert facts.exe == exe
    assert facts.install_paths


@pytest.mark.parametrize("command, browser", [
    (r'"C:\Program Files\Google\Chrome\Application\chrome.exe" --single-argument %1',
     "chrome"),
    (r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" %1', "edge"),
    (r'"C:\Program Files\Mozilla Firefox\firefox.exe" -osint -url "%1"', "firefox"),
    (r'C:\Tools\newbrowser.exe %1', "newbrowser"),
    ("", None),
    ("rundll32 something", None),
])
def test_the_browser_windows_would_use_is_read_from_its_command(command, browser):
    assert known_apps.browser_from_command(command) == browser


# ─── Names people say that are not in the main table ─────────────────────────

@pytest.mark.parametrize("phrase", [
    "in calculator", "in settings", "in file explorer", "in fileexplorer",
    "in word", "in excel", "in powerpoint",
])
def test_desktop_app_names_still_mark_a_request_as_aimed_at_an_app(phrase):
    from assistant.intent import _APP_TARGETED_RE
    assert _APP_TARGETED_RE.search(phrase)


# ─── The code asks the table ─────────────────────────────────────────────────

@pytest.mark.parametrize("module, asks", [
    ("automation/native.py", "key_names_for_window("),
    ("automation/vision/agent.py", "new_document_keys_for_window("),
    ("automation/vision/agent.py", "browser_title_suffixes("),
    ("automation/router.py", "APP_FACTS"),
    ("automation/router.py", "config.SEARCH_URL"),
    ("intent.py", "DESKTOP_APP_NAMES"),
    ("procedure_executor.py", "browser_from_command("),
])
def test_the_code_asks_the_table(module, asks):
    assert asks in _source(module)


@pytest.mark.parametrize("module, literal", [
    ("automation/native.py", '"calculator" in'),
    ("automation/vision/agent.py", '"notepad" in'),
    ("automation/vision/agent.py", "- Google Chrome"),
    ("automation/router.py", "_BROWSER_EXE_HINTS"),
    ("automation/router.py", "Program Files"),
    ("automation/router.py", "google.com/search"),
    ("intent.py", "powerpoint"),
    ("procedure_executor.py", 'return "chrome"'),
])
def test_the_app_is_no_longer_named_in_the_code(module, literal):
    assert literal not in _source(module)


def test_search_goes_to_the_configured_address():
    from assistant import config
    assert "{query}" in config.SEARCH_URL
    assert config.SEARCH_URL.startswith("https://")
