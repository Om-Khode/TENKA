"""Tests for Event-Driven Monitors."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Stub heavy modules before importing assistant packages
for mod_name in [
    "faster_whisper", "pyaudio", "sounddevice", "soundfile",
    "pyautogui", "pyperclip", "mss", "easyocr", "pygetwindow",
    "pynput", "openwakeword", "google", "google.genai", "groq",
    "cerebras.cloud.sdk", "kokoro", "pysbd", "sentence_transformers",
    "faiss", "speechbrain", "torchaudio", "psutil", "nest_asyncio",
    "PIL", "cv2", "dlib", "face_recognition", "send2trash",
    "comtypes", "numpy", "croniter", "winsdk",
    "winsdk.windows", "winsdk.windows.media",
    "winsdk.windows.media.control",
]:
    if mod_name not in sys.modules:
        sys.modules[mod_name] = MagicMock()

import pytest
from assistant.storage.db import Database, _reset_for_testing
from assistant.storage.repos.monitor import MonitorRepo
from assistant.automation.event_bus import (
    compile_condition,
    eval_condition_code,
    make_dedup_key,
    render_payload,
    check_dispatch,
)


@pytest.fixture(autouse=True)
def reset_db():
    yield
    _reset_for_testing()


@pytest.fixture
def repo(tmp_path):
    """The singleton, not a second connection.

    This used to be a bare `Database(...)`, which gave the test its own
    connection and left `get_db()` returning None -- so every test that went
    through a real entry point (`delete_monitor`, `pause_monitor`, anything
    calling `_get_repo()`) died on "DB not initialized" instead of exercising
    the path it named. `init_db` is what the app calls, and the autouse
    `reset_db` fixture tears it down after each test.
    """
    from assistant.storage.db import init_db

    _reset_for_testing()
    return MonitorRepo(init_db(tmp_path / "test.db"))


class TestMonitorRepo:
    def test_create_and_get(self, repo):
        mid = repo.create(
            name="Skip Japanese songs",
            event_type="media_changed",
            source_filter="Spotify",
            condition_mode="code",
            condition_expr="any(ord(c) > 0x3000 for c in title)",
            condition_prompt="Is the song title in Japanese?",
            action_type="code_executor",
            action_payload="skip the current song on {source_app}",
            cooldown_secs=5,
            user_goal="skip Japanese songs on Spotify",
        )
        assert mid >= 1
        row = repo.get_by_id(mid)
        assert row is not None
        assert row["name"] == "Skip Japanese songs"
        assert row["event_type"] == "media_changed"
        assert row["source_filter"] == "Spotify"
        assert row["condition_mode"] == "code"
        assert row["enabled"] == 1
        assert row["fire_count"] == 0

    def test_get_active_excludes_disabled(self, repo):
        m1 = repo.create(
            name="Monitor A", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hello",
            cooldown_secs=5, user_goal="test A",
        )
        m2 = repo.create(
            name="Monitor B", event_type="window_focus",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hello",
            cooldown_secs=5, user_goal="test B",
        )
        repo.toggle(m2, enabled=False)
        active = repo.get_active()
        assert len(active) == 1
        assert active[0]["name"] == "Monitor A"

    def test_toggle_and_delete(self, repo):
        mid = repo.create(
            name="To Delete", event_type="window_focus",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )
        repo.toggle(mid, enabled=False)
        row = repo.get_by_id(mid)
        assert row["enabled"] == 0

        repo.toggle(mid, enabled=True)
        row = repo.get_by_id(mid)
        assert row["enabled"] == 1

        repo.delete(mid)
        assert repo.get_by_id(mid) is None

    def test_record_fire_updates_count(self, repo):
        mid = repo.create(
            name="Fire Test", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="fired",
            cooldown_secs=5, user_goal="test",
        )
        repo.record_fire(mid, "2026-05-19T14:00:00")
        row = repo.get_by_id(mid)
        assert row["fire_count"] == 1
        assert row["last_fired_at"] == "2026-05-19T14:00:00"

        repo.record_fire(mid, "2026-05-19T14:05:00")
        row = repo.get_by_id(mid)
        assert row["fire_count"] == 2
        assert row["last_fired_at"] == "2026-05-19T14:05:00"


class TestConditionEval:
    def test_valid_code_condition(self):
        compiled = compile_condition("title == 'hello'")
        assert compiled is not None
        result = eval_condition_code(compiled, {"title": "hello", "artist": ""})
        assert result is True

    def test_japanese_detection_expression(self):
        expr = "any(ord(c) > 0x3000 for c in (title + artist))"
        compiled = compile_condition(expr)
        assert eval_condition_code(compiled, {"title": "夜に駆ける", "artist": "YOASOBI"}) is True
        assert eval_condition_code(compiled, {"title": "Blinding Lights", "artist": "The Weeknd"}) is False

    def test_invalid_condition_raises(self):
        assert compile_condition("if True: pass") is None

    def test_safe_builtins_available(self):
        compiled = compile_condition("any(ord(c) > 127 for c in title)")
        assert eval_condition_code(compiled, {"title": "テスト"}) is True
        assert eval_condition_code(compiled, {"title": "hello"}) is False

    def test_dangerous_builtins_blocked(self):
        compiled = compile_condition("__import__('os').system('echo hi')")
        assert compiled is not None
        assert eval_condition_code(compiled, {"title": "test"}) is False

    def test_event_dot_access_works(self):
        """LLM may generate `event.title` instead of `title` — both must work."""
        compiled = compile_condition("any(ord(c) > 127 for c in event.title)")
        assert compiled is not None
        assert eval_condition_code(compiled, {"title": "夜に駆ける", "artist": "YOASOBI"}) is True
        assert eval_condition_code(compiled, {"title": "Hello", "artist": "World"}) is False

    def test_missing_key_returns_false(self):
        compiled = compile_condition("title == 'x'")
        result = eval_condition_code(compiled, {"artist": "test"})
        assert result is False


class TestDispatchLogic:
    def test_event_type_mismatch_skipped(self):
        monitor = {"event_type": "window_focus", "source_filter": None, "cooldown_secs": 5}
        event = {"event_type": "media_changed"}
        assert check_dispatch(monitor, event, now=100.0) is False

    def test_source_filter_case_insensitive(self):
        monitor = {"event_type": "media_changed", "source_filter": "spotify", "cooldown_secs": 5}
        event = {"event_type": "media_changed", "source_app": "Spotify.exe"}
        assert check_dispatch(monitor, event, now=100.0) is True

    def test_source_filter_mismatch(self):
        monitor = {"event_type": "media_changed", "source_filter": "spotify", "cooldown_secs": 5}
        event = {"event_type": "media_changed", "source_app": "VLC.exe"}
        assert check_dispatch(monitor, event, now=100.0) is False

    def test_cooldown_same_dedup_key_blocked(self):
        monitor = {
            "event_type": "media_changed", "source_filter": None,
            "cooldown_secs": 5,
            "_last_dedup_key": "SongA|ArtistA",
            "_last_fire_time": 98.0,
        }
        event = {"event_type": "media_changed", "title": "SongA", "artist": "ArtistA"}
        assert check_dispatch(monitor, event, now=100.0) is False

    def test_cooldown_different_dedup_key_passes(self):
        monitor = {
            "event_type": "media_changed", "source_filter": None,
            "cooldown_secs": 5,
            "_last_dedup_key": "SongA|ArtistA",
            "_last_fire_time": 99.0,
        }
        event = {"event_type": "media_changed", "title": "SongB", "artist": "ArtistB"}
        assert check_dispatch(monitor, event, now=100.0) is True

    def test_dedup_key_media(self):
        event = {"event_type": "media_changed", "title": "Song", "artist": "Band"}
        assert make_dedup_key(event) == "Song|Band"

    def test_dedup_key_window(self):
        event = {"event_type": "window_focus", "source_app": "Discord", "window_title": "#general"}
        assert make_dedup_key(event) == "Discord|#general"

    def test_action_payload_template_renders(self):
        result = render_payload("Now playing: {title} by {artist}", {"title": "Song", "artist": "Band"})
        assert result == "Now playing: Song by Band"

    def test_action_payload_missing_key_fallback(self):
        result = render_payload("App: {missing_field}", {"title": "Song"})
        assert result == "App: {missing_field}"


class TestMonitorCreation:
    @pytest.fixture
    def mock_llm(self):
        return AsyncMock(return_value=SimpleNamespace(text="""{
            "name": "Skip Japanese songs",
            "event_type": "media_changed",
            "source_filter": "Spotify",
            "condition_code": "any(ord(c) > 0x3000 for c in (title + artist))",
            "condition_prompt": "Is the song in Japanese?",
            "action_type": "code_executor",
            "action_payload": "skip the current song on {source_app}",
            "cooldown_secs": 3
        }"""))

    @pytest.mark.asyncio
    async def test_llm_decomposition_accepted(self, mock_llm):
        with patch("assistant.llm.contracts.get_llm_response", mock_llm):
            from assistant.llm.contracts import ask_for_monitor_definition
            result = await ask_for_monitor_definition("skip Japanese songs on Spotify")
        assert result is not None
        assert result["name"] == "Skip Japanese songs"
        assert result["event_type"] == "media_changed"
        assert result["condition_code"] is not None

    @pytest.mark.asyncio
    async def test_bad_json_returns_none(self):
        bad_llm = AsyncMock(return_value=SimpleNamespace(text="not json at all"))
        with patch("assistant.llm.contracts.get_llm_response", bad_llm):
            from assistant.llm.contracts import ask_for_monitor_definition
            result = await ask_for_monitor_definition("skip Japanese songs")
        assert result is None


class TestPairedMonitors:
    """**Live defect (2026-12-09):** "when I switch from firefox to vscode stop
    the media, and when I come back start it" produced ONE monitor -- keyed on
    the window that *gained* focus, so it paused media on the way *back*, and
    the resume half was never created. One monitor has one trigger and one
    action; a trigger with an opposite is two monitors."""

    @staticmethod
    def _defn(name, payload, cond):
        return {"name": name, "event_type": "window_focus", "source_filter": None,
                "condition_code": cond, "condition_prompt": None,
                "action_type": "code_executor", "action_payload": payload,
                "cooldown_secs": 5}

    @pytest.mark.asyncio
    async def test_a_trigger_and_its_opposite_become_two_monitors(self, repo):
        import json
        from assistant.event_monitoring import create_monitor

        reply = json.dumps([
            self._defn("Pause on leave", "pause media",
                       "'firefox' in prev_app.lower() and 'firefox' not in source_app.lower()"),
            self._defn("Resume on return", "resume media",
                       "'firefox' in source_app.lower() and 'firefox' not in prev_app.lower()"),
        ])
        llm = AsyncMock(return_value=SimpleNamespace(text=reply))
        with patch("assistant.llm.contracts.get_llm_response", llm),              patch("assistant.event_monitoring._get_repo", return_value=repo):
            out = await create_monitor("pause when I leave firefox, resume when I return")

        rows = repo.get_all()
        assert sorted(r["action_payload"] for r in rows) == ["pause media", "resume media"]
        assert "Pause on leave" in out and "Resume on return" in out

    @pytest.mark.asyncio
    async def test_the_parser_accepts_an_array_and_caps_it_at_two(self):
        import json
        from assistant.llm.contracts import ask_for_monitor_definitions

        one = self._defn("a", "x", None)
        llm = AsyncMock(return_value=SimpleNamespace(text=json.dumps([one, one, one])))
        with patch("assistant.llm.contracts.get_llm_response", llm):
            defns = await ask_for_monitor_definitions("goal")
        assert len(defns) == 2

    @pytest.mark.asyncio
    async def test_a_malformed_entry_is_dropped_not_fatal(self):
        import json
        from assistant.llm.contracts import ask_for_monitor_definitions

        llm = AsyncMock(return_value=SimpleNamespace(
            text=json.dumps([self._defn("ok", "x", None), {"name": "no action"}])))
        with patch("assistant.llm.contracts.get_llm_response", llm):
            defns = await ask_for_monitor_definitions("goal")
        assert [d["name"] for d in defns] == ["ok"]

    def test_the_prompt_says_which_window_each_field_describes(self):
        from assistant.llm.contracts import _MONITOR_PARSE_PROMPT as P
        assert "JUST GAINED focus" in P and "JUST LEFT" in P
        assert "leave" in P.lower() and "prev_app" in P


class TestMatchIsLogged:
    """A monitor that fires when it should not -- an action's own window taking
    focus -- was indistinguishable in the log from one that fired correctly."""

    def _bus(self):
        from assistant.automation.event_bus import EventBus
        bus = EventBus()
        bus._active_monitors = [{
            "id": 7, "name": "Leave", "event_type": "window_focus",
            "source_filter": None, "condition_mode": "code",
            "condition_expr": None, "condition_prompt": None,
            "action_type": "code_executor", "action_payload": "x",
            "cooldown_secs": 5,
        }]
        bus._fire_action = lambda m, e: None
        return bus

    def test_a_match_names_both_apps_and_not_the_title(self, caplog, monkeypatch):
        import logging
        from assistant import config
        monkeypatch.setattr(config, "EVENT_MONITOR_FOCUS_SETTLE_SECS", 0)
        event = {"event_type": "window_focus", "source_app": "chromium",
                 "prev_app": "firefox", "window_title": "SECRET PAGE TITLE",
                 "prev_title": "ALSO SECRET"}
        with caplog.at_level(logging.INFO, logger="event_bus"):
            self._bus()._dispatch_event(event)

        text = caplog.text
        assert "#7 'Leave' matched" in text
        assert "source_app='chromium'" in text and "prev_app='firefox'" in text
        assert "SECRET" not in text, "a window title reached the log"

    def test_a_non_match_is_not_logged_at_info(self, caplog):
        import logging
        event = {"event_type": "media_changed", "source_app": "x"}
        with caplog.at_level(logging.INFO, logger="event_bus"):
            self._bus()._dispatch_event(event)
        assert "matched" not in caplog.text


class TestFocusSettling:
    """**Live defect (2026-12-09):** "pause when I leave Firefox, resume when I
    return" paused AND resumed on every switch. A taskbar click passes through
    the shell, so one switch is several focus events, and the burst looked like
    a leave and a return at once."""

    @pytest.fixture(autouse=True)
    def _short(self, monkeypatch):
        from assistant import config
        monkeypatch.setattr(config, "EVENT_MONITOR_FOCUS_SETTLE_SECS", 0.05)

    @staticmethod
    def _focus(src, prev):
        return {"event_type": "window_focus", "source_app": src, "prev_app": prev,
                "window_title": "t", "prev_title": "p"}

    def _bus(self, *conds):
        from assistant.automation.event_bus import EventBus
        bus = EventBus()
        bus._active_monitors = []
        for i, cond in enumerate(conds, 1):
            bus._active_monitors.append({
                "id": i, "event_type": "window_focus", "source_filter": None,
                "condition_mode": "code", "condition_expr": cond,
                "action_type": "tts_notify", "action_payload": "x",
                "cooldown_secs": 0})
            bus._compiled_conditions[i] = compile_condition(cond)
        self.fired = []
        bus._fire_action = lambda m, e: self.fired.append(
            (m["id"], e["prev_app"], e["source_app"]))
        # What Windows says has focus when the burst settles. Never the real
        # desktop: a unit test has no business reading the machine it runs on.
        self.foreground = None
        bus._foreground_probe = lambda: self.foreground
        return bus

    @staticmethod
    def _wait():
        import time
        time.sleep(0.3)

    LEAVE = "'firefox' in prev_app.lower() and 'firefox' not in source_app.lower()"
    RETURN = "'firefox' in source_app.lower() and 'firefox' not in prev_app.lower()"

    def test_a_bounce_through_the_shell_is_not_a_leave_and_a_return(self):
        bus = self._bus(self.LEAVE, self.RETURN)
        bus._dispatch_event(self._focus("explorer", "firefox"))
        bus._dispatch_event(self._focus("firefox", "explorer"))
        self.foreground = ("firefox", "t")
        self._wait()
        assert self.fired == [], f"a bounce fired monitors: {self.fired}"

    def test_a_bounce_is_no_change_for_a_monitor_with_no_condition(self):
        """A leave/return pair rejects firefox -> firefox on its own conditions,
        so it cannot tell whether the settler dropped the bounce. A monitor that
        fires on any switch can: focus that ends where it began is not one."""
        bus = self._bus("True")
        bus._dispatch_event(self._focus("explorer", "firefox"))
        bus._dispatch_event(self._focus("firefox", "explorer"))
        self.foreground = ("firefox", "t")
        self._wait()
        assert self.fired == []

    def test_a_switch_through_the_shell_is_one_net_change(self):
        """vscode -> explorer -> firefox is *arriving* at firefox from vscode:
        only the return monitor fires, once, and sees the app actually left."""
        bus = self._bus(self.LEAVE, self.RETURN)
        bus._dispatch_event(self._focus("explorer", "code"))
        bus._dispatch_event(self._focus("firefox", "explorer"))
        self.foreground = ("firefox", "t")
        self._wait()
        assert self.fired == [(2, "code", "firefox")]

    def test_a_real_leave_still_fires(self):
        """The permitted path: leaving firefox for another app, shell hop and
        all, fires the leave monitor -- and only that one."""
        bus = self._bus(self.LEAVE, self.RETURN)
        bus._dispatch_event(self._focus("explorer", "firefox"))
        bus._dispatch_event(self._focus("code", "explorer"))
        self.foreground = ("code", "t")
        self._wait()
        assert self.fired == [(1, "firefox", "code")]

    def test_a_phantom_shell_event_after_the_real_one_is_ignored(self):
        """**The live defect, as logged:** every switch ended with a spurious
        `<app> -> explorer` a millisecond after the real change, so the burst
        read `explorer -> explorer` and no monitor ever fired. The system's own
        answer -- who has focus now -- is what counts."""
        bus = self._bus(self.LEAVE, self.RETURN)
        bus._settled_app = "code"                       # where focus was before
        for ev in (self._focus("explorer", "explorer"),
                   self._focus("explorer", "explorer"),
                   self._focus("firefox", "explorer"),
                   self._focus("explorer", "firefox")):      # the phantom
            bus._dispatch_event(ev)
        self.foreground = ("firefox", "t")              # what Windows says
        self._wait()
        assert self.fired == [(2, "code", "firefox")]

    def test_the_next_burst_starts_from_where_the_last_one_settled(self):
        bus = self._bus(self.LEAVE, self.RETURN)
        bus._settled_app = "firefox"
        bus._dispatch_event(self._focus("explorer", "firefox"))
        bus._dispatch_event(self._focus("code", "explorer"))
        bus._dispatch_event(self._focus("explorer", "code"))          # phantom
        self.foreground = ("code", "t")
        self._wait()
        assert self.fired == [(1, "firefox", "code")]
        assert bus._settled_app == "code"

        self.fired.clear()
        bus._dispatch_event(self._focus("explorer", "code"))
        bus._dispatch_event(self._focus("firefox", "explorer"))
        self.foreground = ("firefox", "t")
        self._wait()
        assert self.fired == [(2, "code", "firefox")]

    def test_the_first_switch_after_startup_has_a_before(self):
        """**Live:** the first burst settled as `? -> code`, so leaving the app
        in focus at startup was missed and only the second switch worked."""
        bus = self._bus(self.LEAVE, self.RETURN)
        self.foreground = ("firefox", "t")
        bus._seed_settled_app()
        assert bus._settled_app == "firefox"

        bus._dispatch_event(self._focus("explorer", "?"))       # no useful prev
        bus._dispatch_event(self._focus("code", "explorer"))
        self.foreground = ("code", "t")
        self._wait()
        assert self.fired == [(1, "firefox", "code")]

    def test_start_seeds_the_settled_app(self):
        """The method above does nothing if `start` never calls it. Starting the
        real bus installs Win32 hooks, so this reads the source instead."""
        import ast
        import inspect
        from assistant.automation.event_bus import EventBus

        tree = ast.parse(inspect.getsource(EventBus.start).lstrip())
        calls = [n.func.attr for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
        assert calls, "walked nothing"
        assert "_seed_settled_app" in calls

    def test_an_unreadable_foreground_at_startup_seeds_nothing(self):
        bus = self._bus(self.LEAVE)
        self.foreground = None
        bus._seed_settled_app()
        assert bus._settled_app is None

    def test_an_unreadable_foreground_falls_back_to_the_last_event(self):
        bus = self._bus(self.RETURN)
        bus._dispatch_event(self._focus("firefox", "code"))
        self.foreground = None
        self._wait()
        assert self.fired == [(1, "code", "firefox")]

    def test_raw_and_settled_focus_are_logged_apps_only(self, caplog):
        import logging
        bus = self._bus("True")
        with caplog.at_level(logging.DEBUG, logger="event_bus"):
            bus._dispatch_event({**self._focus("explorer", "code"),
                                 "window_title": "SECRET TITLE"})
            bus._dispatch_event(self._focus("firefox", "explorer"))
            self.foreground = ("firefox", "SECRET TITLE")
            self._wait()
        assert "focus raw: code -> explorer" in caplog.text
        assert "focus raw: explorer -> firefox" in caplog.text
        assert "focus settled: code -> firefox" in caplog.text
        assert "SECRET" not in caplog.text

    def test_settling_off_dispatches_at_once(self, monkeypatch):
        from assistant import config
        monkeypatch.setattr(config, "EVENT_MONITOR_FOCUS_SETTLE_SECS", 0)
        bus = self._bus(self.RETURN)
        bus._dispatch_event(self._focus("firefox", "code"))
        assert self.fired == [(1, "code", "firefox")]


class TestDisambiguation:
    def test_duplicate_names_show_ids(self, repo):
        from assistant.event_monitoring import delete_monitor
        import assistant.actions as _act

        repo.create(
            name="Song Alert", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr=None, condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )
        repo.create(
            name="Song Alert", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr=None, condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )

        result = delete_monitor("delete Song Alert")
        assert "multiple matches" in result.lower()
        assert "#" in result
        assert _act.pending_monitor_disambig.active

        _act.pending_monitor_disambig.clear()

    def test_resolve_by_name(self, repo):
        from assistant.event_monitoring import pause_monitor, resolve_disambig
        import assistant.actions as _act

        repo.create(
            name="Alpha Monitor", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )
        repo.create(
            name="Beta Monitor", event_type="window_focus",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )

        pause_monitor("pause monitor")
        assert _act.pending_monitor_disambig.active

        result = resolve_disambig("Alpha")
        assert result is not None
        assert "Paused" in result
        assert "Alpha Monitor" in result

    def test_resolve_cancel(self, repo):
        from assistant.event_monitoring import delete_monitor, resolve_disambig
        import assistant.actions as _act

        repo.create(
            name="Alpha Monitor", event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )
        repo.create(
            name="Beta Monitor", event_type="window_focus",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )

        delete_monitor("delete monitor")
        assert _act.pending_monitor_disambig.active

        result = resolve_disambig("cancel")
        assert result == "Okay, cancelled."
        assert not _act.pending_monitor_disambig.active


class TestNamelessCommands:
    """"pause monitor" names no monitor. Two answers are right -- act, or ask
    which -- and "I couldn't find a monitor matching that name" is neither."""

    def _one(self, repo, name):
        repo.create(
            name=name, event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )

    def test_a_nameless_command_acts_when_there_is_only_one(self, repo):
        from assistant.event_monitoring import pause_monitor

        self._one(repo, "Alpha Monitor")
        result = pause_monitor("pause monitor")
        assert "Paused" in result and "Alpha Monitor" in result
        assert repo.get_by_id(1)["enabled"] == 0

    def test_a_nameless_command_asks_when_there_are_several(self, repo):
        import assistant.actions as _act
        from assistant.event_monitoring import pause_monitor

        self._one(repo, "Alpha Monitor")
        self._one(repo, "Beta Monitor")
        result = pause_monitor("pause monitor")
        assert "multiple matches" in result.lower()
        assert _act.pending_monitor_disambig.active
        _act.pending_monitor_disambig.clear()

    def test_a_nameless_answer_to_which_one_selects_nothing(self, repo):
        """**The direction this must not generalise.** `resolve_disambig` picks
        `picked[0]`, so letting a nameless reply match everything there would
        turn "which one?" -- "the monitor" into an arbitrary choice, and for
        `delete` into an arbitrary deletion. It has to stay a non-answer."""
        import assistant.actions as _act
        from assistant.event_monitoring import delete_monitor, resolve_disambig

        self._one(repo, "Alpha Monitor")
        self._one(repo, "Beta Monitor")
        delete_monitor("delete monitor")
        assert _act.pending_monitor_disambig.active

        result = resolve_disambig("the monitor")
        assert "couldn't match" in result.lower(), result
        assert repo.get_by_id(1) is not None, "an arbitrary monitor was deleted"
        assert repo.get_by_id(2) is not None, "an arbitrary monitor was deleted"


class TestAllMonitors:
    """"all" names every monitor -- and only when it is the word "all"."""

    def _one(self, repo, name):
        repo.create(
            name=name, event_type="media_changed",
            source_filter=None, condition_mode="code",
            condition_expr="True", condition_prompt=None,
            action_type="tts_notify", action_payload="hi",
            cooldown_secs=5, user_goal="test",
        )

    def test_pause_all_monitors(self, repo):
        """Live-test finding. `delete_monitor` has had an "all" branch since it
        was written; pause and resume never did, so "pause all monitors" fell
        through to the name matcher with "all" as its only non-noise word,
        matched nothing, and answered "I couldn't find a monitor matching that
        name" with every monitor sitting right there."""
        from assistant.event_monitoring import pause_monitor

        self._one(repo, "Alpha Monitor")
        self._one(repo, "Beta Monitor")

        result = pause_monitor("pause all monitors")
        assert "all 2" in result, result
        assert repo.get_by_id(1)["enabled"] == 0
        assert repo.get_by_id(2)["enabled"] == 0

    def test_resume_all_monitors(self, repo):
        from assistant.event_monitoring import pause_monitor, resume_monitor

        self._one(repo, "Alpha Monitor")
        self._one(repo, "Beta Monitor")
        pause_monitor("pause all monitors")

        result = resume_monitor("resume all monitors")
        assert "all 2" in result, result
        assert repo.get_by_id(1)["enabled"] == 1
        assert repo.get_by_id(2)["enabled"] == 1

    @pytest.mark.parametrize("phrase", [
        "delete the call monitor",
        "pause the install monitor",
        "delete my recall monitor",
        "pause the wall monitor",
    ])
    def test_a_word_containing_all_does_not_mean_all(self, repo, phrase):
        """**The direction that cannot be undone.** The old test was
        `"all" in goal.lower()`, and "call", "install", "recall" and "wall" all
        satisfy it -- so `delete the call monitor` deleted every monitor the
        operator had. A word-boundary match is the whole fix."""
        from assistant.event_monitoring import _means_all

        assert not _means_all(phrase), (
            f"{phrase!r} was read as naming every monitor")

    @pytest.mark.parametrize("phrase", [
        "delete all monitors",
        "pause ALL the monitors",
        "resume all",
    ])
    def test_the_word_all_still_means_all(self, phrase):
        from assistant.event_monitoring import _means_all

        assert _means_all(phrase)

    def test_delete_all_still_deletes_all(self, repo):
        from assistant.event_monitoring import delete_monitor

        self._one(repo, "Alpha Monitor")
        self._one(repo, "Beta Monitor")

        result = delete_monitor("delete all monitors")
        assert "all 2" in result, result
        assert repo.get_by_id(1) is None
        assert repo.get_by_id(2) is None

    def test_a_call_monitor_is_deleted_by_name_not_wholesale(self, repo):
        """Both halves of the boundary fix, end to end: the substring version
        wiped the other monitor too."""
        from assistant.event_monitoring import delete_monitor

        self._one(repo, "Call Monitor")
        self._one(repo, "Beta Monitor")

        result = delete_monitor("delete the call monitor")
        assert "Call Monitor" in result
        assert repo.get_by_id(1) is None
        assert repo.get_by_id(2) is not None, (
            "deleting one monitor by name took the others with it")


class TestDebounce:
    """Debounce: only tts_notify on media_changed is debounced."""

    def test_tts_notify_media_debounced(self):
        """Rapid media tts_notify events cancel previous timers, only fire the last."""
        from assistant.automation.event_bus import EventBus

        bus = EventBus()
        bus._main_loop = MagicMock()
        bus._active_monitors = [{
            "id": 1,
            "event_type": "media_changed",
            "source_filter": None,
            "condition_mode": "code",
            "condition_expr": "True",
            "action_type": "tts_notify",
            "action_payload": "Now playing {title}",
            "cooldown_secs": 5,
        }]
        bus._compiled_conditions[1] = compile_condition("True")

        fired_payloads = []
        bus._fire_action = lambda m, e: fired_payloads.append(
            render_payload(m["action_payload"], e)
        )

        song1 = {"event_type": "media_changed", "title": "Song A", "artist": "X", "source_app": "Spotify"}
        song2 = {"event_type": "media_changed", "title": "Song B", "artist": "Y", "source_app": "Spotify"}
        song3 = {"event_type": "media_changed", "title": "Song C", "artist": "Z", "source_app": "Spotify"}

        bus._dispatch_event(song1)
        bus._dispatch_event(song2)
        bus._dispatch_event(song3)

        assert 1 in bus._debounce_timers
        assert bus._debounce_events[1][1]["title"] == "Song C"
        assert len(fired_payloads) == 0

        bus._debounce_callback(1)

        assert len(fired_payloads) == 1
        assert fired_payloads[0] == "Now playing Song C"

    def test_code_executor_media_fires_immediately(self):
        """code_executor actions on media_changed must NOT be debounced."""
        from assistant.automation.event_bus import EventBus

        bus = EventBus()
        bus._main_loop = MagicMock()
        bus._active_monitors = [{
            "id": 3,
            "event_type": "media_changed",
            "source_filter": None,
            "condition_mode": "code",
            "condition_expr": "True",
            "action_type": "code_executor",
            "action_payload": "skip the song",
            "cooldown_secs": 5,
        }]
        bus._compiled_conditions[3] = compile_condition("True")

        fired = []
        bus._fire_action = lambda m, e: fired.append(e["title"])

        song1 = {"event_type": "media_changed", "title": "Song A", "artist": "X", "source_app": "Spotify"}
        song2 = {"event_type": "media_changed", "title": "Song B", "artist": "Y", "source_app": "Spotify"}

        bus._dispatch_event(song1)
        bus._dispatch_event(song2)

        assert len(fired) == 2
        assert fired[0] == "Song A"
        assert fired[1] == "Song B"
        assert 3 not in bus._debounce_timers

    def test_window_events_fire_immediately(self, monkeypatch):
        """Window events should NOT be media-debounced regardless of action_type.
        (Focus *settling* is a separate mechanism, switched off here.)"""
        from assistant import config
        from assistant.automation.event_bus import EventBus
        monkeypatch.setattr(config, "EVENT_MONITOR_FOCUS_SETTLE_SECS", 0)

        bus = EventBus()
        bus._main_loop = MagicMock()
        bus._active_monitors = [{
            "id": 2,
            "event_type": "window_focus",
            "source_filter": None,
            "condition_mode": "code",
            "condition_expr": "True",
            "action_type": "tts_notify",
            "action_payload": "Switched to {source_app}",
            "cooldown_secs": 5,
        }]
        bus._compiled_conditions[2] = compile_condition("True")

        fired = []
        bus._fire_action = lambda m, e: fired.append(e["source_app"])

        event = {"event_type": "window_focus", "source_app": "Discord", "window_title": "#general"}
        bus._dispatch_event(event)

        assert len(fired) == 1
        assert fired[0] == "Discord"
        assert 2 not in bus._debounce_timers

    def test_debounce_timers_cancelled_on_stop(self):
        """stop() must cancel pending debounce timers."""
        from assistant.automation.event_bus import EventBus
        import threading

        bus = EventBus()
        timer = MagicMock(spec=threading.Timer)
        bus._debounce_timers[1] = timer
        bus._debounce_events[1] = ({}, {})
        bus._thread = None

        bus.stop()

        timer.cancel.assert_called_once()
        assert len(bus._debounce_timers) == 0
        assert len(bus._debounce_events) == 0


class TestFlushOnDelete:
    """Deleting monitors should flush pending TTS notifications from the queue."""

    def test_flush_clears_proactive_queue(self):
        from assistant.automation.event_bus import EventBus
        from assistant import proactive
        import queue

        bus = EventBus()

        proactive._proactive_queue.put("You opened GitHub.")
        proactive._proactive_queue.put("You opened GitHub.")
        assert not proactive._proactive_queue.empty()

        bus._flush_pending_tts()
        assert proactive._proactive_queue.empty()

    def test_reload_with_flush_clears_queue(self, repo):
        from assistant.automation.event_bus import EventBus
        from assistant import proactive

        bus = EventBus()

        proactive._proactive_queue.put("stale notification")

        with patch("assistant.automation.event_bus.EventBus._load_monitors"):
            bus.reload_monitors(flush_pending=True)

        assert proactive._proactive_queue.empty()

    def test_reload_without_flush_preserves_queue(self, repo):
        from assistant.automation.event_bus import EventBus
        from assistant import proactive

        bus = EventBus()

        proactive._proactive_queue.put("keep this")

        with patch("assistant.automation.event_bus.EventBus._load_monitors"):
            bus.reload_monitors(flush_pending=False)

        assert not proactive._proactive_queue.empty()
        proactive._proactive_queue.get_nowait()


class TestNullCondition:
    """Monitors with no condition_code/condition_prompt should fire unconditionally."""

    def test_null_condition_fires(self):
        from assistant.automation.event_bus import EventBus

        bus = EventBus()
        bus._main_loop = MagicMock()
        bus._active_monitors = [{
            "id": 10,
            "event_type": "media_changed",
            "source_filter": None,
            "condition_mode": "code",
            "condition_expr": None,
            "condition_prompt": None,
            "action_type": "tts_notify",
            "action_payload": "Now playing {title}",
            "cooldown_secs": 5,
        }]

        fired = []
        bus._fire_action = lambda m, e: fired.append(e["title"])

        event = {"event_type": "media_changed", "title": "Song A", "artist": "X", "source_app": "Spotify"}
        bus._dispatch_event(event)

        bus._debounce_callback(10)
        assert len(fired) == 1
        assert fired[0] == "Song A"

    def test_failed_compile_does_not_fire(self):
        """condition_expr that fails to compile should NOT fire (unlike null)."""
        from assistant.automation.event_bus import EventBus

        bus = EventBus()
        bus._main_loop = MagicMock()
        bus._active_monitors = [{
            "id": 11,
            "event_type": "media_changed",
            "source_filter": None,
            "condition_mode": "code",
            "condition_expr": "if True: pass",
            "condition_prompt": None,
            "action_type": "tts_notify",
            "action_payload": "Now playing {title}",
            "cooldown_secs": 5,
        }]

        fired = []
        bus._fire_action = lambda m, e: fired.append(e["title"])

        event = {"event_type": "media_changed", "title": "Song A", "artist": "X", "source_app": "Spotify"}
        bus._dispatch_event(event)

        assert len(fired) == 0


class TestDbMigrationV6:
    def test_v5_to_v6_preserves_existing_tables(self, tmp_path):
        _reset_for_testing()
        db = Database(tmp_path / "migrate_test.db")
        tables = db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        table_names = {row["name"] for row in tables}
        assert "event_monitors" in table_names
        assert "schedules" in table_names
        assert "conversations" in table_names
        assert "user_preferences" in table_names

    def test_event_monitors_columns(self, tmp_path):
        _reset_for_testing()
        db = Database(tmp_path / "columns_test.db")
        cols = db.fetchall("PRAGMA table_info(event_monitors)")
        col_names = {c["name"] for c in cols}
        expected = {
            "id", "name", "event_type", "source_filter", "condition_mode",
            "condition_expr", "condition_prompt", "action_type", "action_payload",
            "enabled", "cooldown_secs", "last_fired_at", "fire_count",
            "created_at", "user_goal",
        }
        assert expected.issubset(col_names)
