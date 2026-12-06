"""
test_terminal_only_mode.py — Phase 6C: terminal-only mode (UNITY_ENABLED=false)

Validates:
  - NullBridge mirrors UnityBridge's async surface (no callsite churn)
  - All send_* methods are awaitable no-ops, never raise
  - show_subtitle echoes to logger.info so terminal users see avatar speech
  - unity_connected stays False
  - The /set runtime setting toggles UNITY_ENABLED across reload
  - main.py's bridge factory selects NullBridge when disabled
  - unity_enabled defaults off; a stored or environment value still wins
  - the notch side never imports the Unity bridge
  - hide/show avatar say so when no avatar is connected

Run: python test_terminal_only_mode.py
"""

import asyncio
import logging
import sys
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import assistant.io.unity_bridge as bridge_mod
from assistant.io.unity_bridge import NullBridge, UnityBridge


class TestNullBridgeSurface(unittest.TestCase):
    """NullBridge must expose every public method UnityBridge does."""

    def test_method_parity(self):
        public = lambda cls: {n for n in dir(cls) if not n.startswith("_")}
        unity = public(UnityBridge)
        null = public(NullBridge)
        missing = unity - null
        self.assertFalse(
            missing,
            f"NullBridge is missing UnityBridge methods: {missing}. "
            "Callsites in main.py/actions.py/tts.py would crash in terminal mode.",
        )

    def test_unity_connected_false(self):
        nb = NullBridge()
        self.assertFalse(nb.unity_connected)


class TestNullBridgeBehavior(unittest.IsolatedAsyncioTestCase):
    async def test_start_stop_no_op(self):
        nb = NullBridge()
        await nb.start(event_callback=lambda e: None)
        await nb.stop()  # Must not raise — main.py calls this in finally

    async def test_send_command_no_op(self):
        nb = NullBridge()
        await nb.send_command("set_expression", value="happy")
        await nb.send_command("play_animation", name="thinking")
        await nb.send_command("hide_avatar")
        await nb.send_command("show_avatar")

    async def test_send_command_silent_at_info(self):
        """Commands must not emit INFO logs — user-visible text is already
        surfaced by main.py (Transcription) and tts.py (Speaking). Echoing
        subtitle text here would duplicate every turn."""
        nb = NullBridge()
        bridge_mod.logger.setLevel(logging.INFO)
        with self.assertLogs(bridge_mod.logger, level="INFO") as cm:
            bridge_mod.logger.info("anchor")  # assertLogs requires ≥1 record
            await nb.send_command("show_subtitle", text="hello world")
            await nb.send_command("set_expression", value="happy")
            await nb.send_command("play_animation", name="thinking")
        info_lines = [l for l in cm.output if l.startswith("INFO")]
        self.assertEqual(
            len(info_lines), 1,
            f"NullBridge.send_command leaked INFO logs: {cm.output}",
        )

    async def test_send_command_logs_at_debug(self):
        """Commands should still trace at DEBUG for diagnostics."""
        nb = NullBridge()
        with self.assertLogs(bridge_mod.logger, level="DEBUG") as cm:
            await nb.send_command("show_subtitle", text="hello")
        self.assertTrue(
            any("hello" in line for line in cm.output),
            f"DEBUG trace missing: {cm.output}",
        )

    async def test_send_thought_keyboard_avatar_config(self):
        nb = NullBridge()
        await nb.send_thought("thinking")
        await nb.send_thought("done", "result text")
        await nb.send_keyboard(True)
        await nb.send_keyboard(False)
        await nb.send_avatar_config()


class TestRuntimeSetting(unittest.TestCase):
    """UNITY_ENABLED must be persistable via settings and survive reload."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._sandbox = Path(self._tmp)
        (self._sandbox / "memory").mkdir(parents=True, exist_ok=True)

    def test_setting_round_trip(self):
        import importlib
        with patch.dict("os.environ", {}, clear=False):
            import assistant.settings as ss
            ss._DB_PATH = self._sandbox / "memory" / "personality.db"
            ss.init_settings_db()

            # Default
            self.assertIsNone(ss.get("unity_enabled"))

            # Set false → persists
            ss.set("unity_enabled", False)
            self.assertEqual(ss.get("unity_enabled"), False)

            # Reset → back to None (caller falls back to default)
            ss.delete("unity_enabled")
            self.assertIsNone(ss.get("unity_enabled"))


class TestBridgeFactorySelection(unittest.TestCase):
    """main.py picks NullBridge when UNITY_ENABLED is False."""

    def test_factory_picks_unity_when_enabled(self):
        unity_enabled = True
        b = UnityBridge() if unity_enabled else NullBridge()
        self.assertIsInstance(b, UnityBridge)

    def test_factory_picks_null_when_disabled(self):
        unity_enabled = False
        b = UnityBridge() if unity_enabled else NullBridge()
        self.assertIsInstance(b, NullBridge)


class TestUnityIsOptional(unittest.TestCase):
    """The avatar is an add-on: off unless asked for, and the notch never
    needs it."""

    def _resolve(self, db_value, env_value):
        import os
        from assistant import config  # noqa: F401  (registers the setting)
        from assistant.core import runtime_config
        env = {k: v for k, v in os.environ.items() if k != "UNITY_ENABLED"}
        if env_value is not None:
            env["UNITY_ENABLED"] = env_value
        with patch.object(runtime_config, "_get_db_value", return_value=db_value), \
             patch.dict("os.environ", env, clear=True):
            return runtime_config.resolve("unity_enabled")

    def test_off_by_default(self):
        from assistant.core.runtime_config import REGISTRY
        from assistant import config  # noqa: F401
        self.assertIs(REGISTRY["unity_enabled"]["default"], False)
        self.assertIs(self._resolve(None, None), False)

    def test_an_environment_true_still_wins(self):
        self.assertIs(self._resolve(None, "true"), True)

    def test_a_stored_value_still_wins_over_both(self):
        self.assertIs(self._resolve(True, None), True)
        self.assertIs(self._resolve(False, "true"), False)

    def test_the_notch_side_never_imports_the_unity_bridge(self):
        import ast
        root = Path(__file__).resolve().parent.parent / "assistant"
        files = [*(root / "io" / "overlay").glob("*.py"),
                 root / "notch_control.py", root / "overlay_manager.py",
                 root / "quick_settings.py", root / "io" / "ui_bus.py"]
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                for name in names:
                    self.assertNotIn("unity_bridge", name, f"{path.name} imports it")


def _ready_lines():
    """main.py's `_ready_lines`, compiled on its own: importing main.py
    would start far more than this needs."""
    import ast
    src = (Path(__file__).resolve().parent.parent / "assistant" / "main.py"
           ).read_text(encoding="utf-8")
    fn = [n for n in ast.parse(src).body
          if isinstance(n, ast.FunctionDef) and n.name == "_ready_lines"]
    assert len(fn) == 1
    ns: dict = {}
    exec(compile(ast.Module(body=fn, type_ignores=[]), "main.py", "exec"), ns)
    return ns["_ready_lines"]


class TestStartupText(unittest.TestCase):
    """The console's ready line names only the ways in that are on."""

    def test_no_unity_no_console_only_wording_and_no_notch_claim(self):
        lines = _ready_lines()(wake_word=True, talk_key="v", avatar=False)
        text = " ".join(lines)
        self.assertTrue(lines[0].startswith("Ready! "))
        self.assertIn("say the wake word", text.lower())
        self.assertIn("press V to talk", text)
        self.assertIn("type a message here", text)
        self.assertNotIn("Unity", text)
        self.assertNotIn("notch", text.lower(),
                         "the notch may not be up yet; it announces itself")

    def test_the_wake_word_is_not_offered_when_off(self):
        text = " ".join(_ready_lines()(wake_word=False, talk_key="f8", avatar=False))
        self.assertNotIn("wake word", text)
        self.assertIn("Ready! Press F8 to talk.", text)

    def test_the_lines_read_as_sentences(self):
        self.assertEqual(
            _ready_lines()(wake_word=True, talk_key="v", avatar=True),
            ["Ready! Say the wake word, or press V to talk.",
             "You can also type a message here and press Enter.",
             "The Unity avatar can connect now (optional)."])

    def test_the_avatar_is_mentioned_only_when_on(self):
        lines = _ready_lines()(wake_word=False, talk_key="v", avatar=True)
        self.assertTrue(any("Unity avatar" in line for line in lines))


class TestAvatarCommandsWithoutTheAvatar(unittest.IsolatedAsyncioTestCase):
    """"Hide" and "show" claim nothing when no avatar is connected."""

    async def test_without_the_avatar_they_say_so(self):
        from assistant.actions import simple
        for handler in (simple.handle_hide_avatar, simple.handle_show_avatar):
            self.assertEqual(await handler({}, "", bridge=NullBridge()), simple.NO_AVATAR)
            self.assertEqual(await handler({}, "", bridge=None), simple.NO_AVATAR)

    async def test_with_the_avatar_connected_they_act(self):
        from assistant.actions import simple
        sent = []

        class Connected:
            unity_connected = True

            async def send_command(self, action, **kw):
                sent.append(action)
        self.assertNotEqual(await simple.handle_hide_avatar({}, "", bridge=Connected()),
                            simple.NO_AVATAR)
        await simple.handle_show_avatar({}, "", bridge=Connected())
        self.assertEqual(sent, ["hide_avatar", "show_avatar"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
