"""test_selector_and_dialog_reliability.py — three ways a plain desktop task failed.

Observed live, 2026-12-12, on "open Notepad, type hello, save it as hello":

1. **The planner guessed a menu label and the lookup was too literal.** It asked
   for `Save As...`; the menu item is called `Save as`. Exact match failed,
   substring match cannot succeed when the *target* is the longer string, and the
   turn spent ten seconds and a recovery round on a name differing only in
   decoration.
2. **A text-field readback returned the window's title.** `native.get_text` ends
   in a deliberate "read the window title" fallback (a calculator's display lives
   there). Typing into a dialog's file-name box read back `Save as` -- the
   dialog's title -- and the verifier called that a confident failure, which
   ended a plan whose typing had probably worked.
3. **A window renamed itself and its own plan went stale.** Typing into
   `Untitled - Notepad` turns its title into `*hello - Notepad`; the next step,
   planned before any of that, still named the old title and was refused as
   "focus drift".

Nothing here can touch the desktop. The UI tree is a fake, `pyautogui` is never
reached, the window list and the foreground check are patched as attributes on
the modules that read them.

Run: py -3.11 -m pytest tests/test_selector_and_dialog_reliability.py -q
"""

from __future__ import annotations

import asyncio
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

import assistant.automation.native as native
import assistant.automation.verification as verification
import assistant.io.screen as screen_mod
from assistant.core.verdict import Outcome


def _run(coro):
    return asyncio.run(coro)


# ─── A fake UI tree ───────────────────────────────────────────────────────────

class _Attrs:
    def __init__(self, name, role, bounds):
        self.name, self.role, self.bounds = name, role, bounds


class _Node:
    def __init__(self, name, role, children=(), x=0):
        self.attributes = _Attrs(
            name, role, {"x": float(x), "y": 10.0, "width": 40.0, "height": 20.0})
        self.children = list(children)


class _Desktop:
    def __init__(self, tree, window_title="*hello - Notepad"):
        self._tree, self._title = tree, window_title

    def applications(self):
        app = MagicMock()
        app.name.return_value = self._title
        app.process_id.return_value = 4242
        return [app]

    def get_window_tree(self, pid):
        return self._tree


def _menu(*labels):
    items = [_Node(label, "MenuItem", x=100 * i) for i, label in enumerate(labels)]
    return _Node("*hello - Notepad", "Window", [_Node(None, "Menu", items)])


def _find(tree, target, role=None):
    return native._find_element_bounds_in_tree(
        _Desktop(tree), "*hello - Notepad", target, role)


# ─── 1. A label that differs only in decoration ───────────────────────────────

class TestLabelsDifferingOnlyInDecoration(unittest.TestCase):
    def test_a_trailing_ellipsis_does_not_hide_the_item(self):
        tree = _menu("New tab", "Save", "Save as", "Save all")
        found = _find(tree, "Save As...")
        self.assertIsNotNone(found, "the 'Save as' item was not found")
        self.assertEqual(found["x"], 200.0, "matched the wrong item")

    def test_a_unicode_ellipsis_counts_the_same(self):
        tree = _menu("Open…", "Recent")
        self.assertEqual(_find(tree, "Open...")["x"], 0.0)

    def test_a_mnemonic_marker_is_ignored(self):
        tree = _menu("Save", "Save as")
        self.assertEqual(_find(tree, "Save &As")["x"], 100.0)

    def test_an_exact_label_still_beats_a_decorated_one(self):
        tree = _menu("Save as", "Save As...")
        self.assertEqual(_find(tree, "Save As...")["x"], 100.0)

    def test_a_shorter_label_is_not_taken_for_a_longer_target(self):
        # The ellipsis may be dropped; real words may not. 'Save' is not 'Save as'.
        tree = _menu("Save", "Save all")
        self.assertIsNone(_find(tree, "Save As..."))

    def test_the_role_still_has_to_match(self):
        tree = _menu("Save as")
        self.assertIsNone(_find(tree, "Save As...", role="Button"))


class TestClickRetriesTheUndecoratedName(unittest.TestCase):
    """The tree only holds the app's first window, so a pop-up menu is found by
    Terminator's own locator -- which matches a substring, and so cannot match a
    target that is longer than the label."""

    def _click(self, selector, locator):
        with patch.object(native, "_backend", "terminator"), \
             patch.object(native, "is_available", return_value=True), \
             patch.object(native, "ensure_desktop", return_value=MagicMock()), \
             patch.object(native, "_find_element_bounds_in_tree", return_value=None), \
             patch.object(native, "_locator_within_window", new=locator):
            return _run(native.click_element(selector, "*hello - Notepad"))

    def test_it_looks_again_without_the_ellipsis(self):
        seen = []

        async def locator(desktop, selector, window):
            seen.append(selector)
            return "Clicked name:Save As" if selector == "name:Save As" else None

        out = self._click("name:Save As...", locator)
        self.assertTrue(out.startswith("Clicked"), out)
        self.assertEqual(seen, ["name:Save As...", "name:Save As"])

    def test_a_plain_name_is_looked_up_once(self):
        locator = AsyncMock(return_value=None)
        out = self._click("name:Nothing here", locator)
        self.assertTrue(out.startswith("Not found"), out)
        self.assertEqual(locator.await_count, 1)


# ─── 2. A readback that is only the window's title ────────────────────────────

class TestReadbackThatIsTheWindowTitle(unittest.TestCase):
    PARAMS = {"selector": "name:File name:", "text": "hello", "window": "Save as"}

    def _verify(self, readback, titles=("Save as", "*hello - Notepad")):
        aa = MagicMock()
        aa.get_text = AsyncMock(return_value=readback)
        windows = [MagicMock(title=t) for t in titles]
        with patch.object(verification, "_get_app_automation", return_value=aa), \
             patch("pygetwindow.getAllWindows", return_value=windows):
            return _run(verification._post_app_type(dict(self.PARAMS), None))

    def test_the_title_is_not_evidence_either_way(self):
        res = self._verify("Save as")
        self.assertNotEqual(res.outcome, Outcome.FAILED,
                            "a window title was read as the field's content")
        self.assertEqual(res.tier, "ambiguous",
                         "it must be handed to the vision tier, not skipped")

    def test_a_different_value_is_still_a_failure(self):
        res = self._verify("something else entirely")
        self.assertEqual(res.outcome, Outcome.FAILED)

    def test_the_typed_text_is_still_a_success(self):
        res = self._verify("hello.txt")
        self.assertEqual(res.outcome, Outcome.SUCCEEDED)


# ─── 3. A window that renamed itself under its own plan ───────────────────────

class TestFollowingARenamedWindow(unittest.TestCase):
    def _follow(self, window, titles, focus):
        with patch.object(screen_mod, "get_open_windows", return_value=titles), \
             patch.object(native, "focus_matches", return_value=focus) as fm:
            return native._follow_renamed_window(window), fm

    def test_a_vanished_title_follows_the_same_app_in_front(self):
        got, _ = self._follow("Untitled - Notepad",
                              ["*hello - Notepad", "Program Manager"],
                              (True, "*hello - Notepad"))
        self.assertEqual(got, "*hello - Notepad")

    def test_a_title_that_still_exists_is_left_alone(self):
        got, fm = self._follow("*hello - Notepad", ["*hello - Notepad"],
                               (True, "*hello - Notepad"))
        self.assertEqual(got, "*hello - Notepad")
        fm.assert_not_called()

    def test_another_app_in_front_is_not_adopted(self):
        got, _ = self._follow("Untitled - Notepad", ["Mozilla Firefox"],
                              (False, "Mozilla Firefox"))
        self.assertEqual(got, "Untitled - Notepad")

    def test_no_window_named_means_nothing_to_follow(self):
        got, fm = self._follow(None, ["Mozilla Firefox"], (False, ""))
        self.assertIsNone(got)
        fm.assert_not_called()


class TestPlanSurvivesTheRename(unittest.TestCase):
    def test_the_step_after_the_rename_is_aimed_at_the_new_title(self):
        seen = {}

        async def click(selector, window=None):
            seen["click"] = window
            return f"Clicked {selector}"

        async def pre(step, **kw):
            seen["pre"] = step["params"].get("window")
            return verification.VerifyResult.skip("test")

        async def post(step, **kw):
            return verification.VerifyResult.skip("test")

        steps = [{"action": "click",
                  "params": {"selector": "name:File",
                             "window": "Untitled - Notepad"}}]
        with patch.object(native, "_backend", "terminator"), \
             patch.object(native, "is_available", return_value=True), \
             patch.object(native, "click_element", new=click), \
             patch.object(native, "focus_matches",
                          return_value=(True, "*hello - Notepad")), \
             patch.object(screen_mod, "get_open_windows",
                          return_value=["*hello - Notepad"]), \
             patch.object(verification, "pre_check", new=pre), \
             patch.object(verification, "post_verify", new=post):
            out = _run(native.run_app_steps(steps))

        self.assertNotIn("VERIFY_FAILED", out)
        self.assertEqual(seen["pre"], "*hello - Notepad",
                         "the pre-check judged the stale title")
        self.assertEqual(seen["click"], "*hello - Notepad",
                         "the click was aimed at a window that no longer exists")


class TestAClickStaysInTheWindowBeingWorkedOn(unittest.TestCase):
    """Live, 2026-12-14: a replayed `name:File` with no window clicked the
    taskbar's "File Explorer pinned"."""

    def _clicked_in(self, steps):
        seen = []

        async def click(selector, window=None):
            seen.append(window)
            return f"Clicked {selector}"

        async def focus(name):
            return f"Focused window: {name}"

        async def skip(step, **kw):
            return verification.VerifyResult.skip("test")

        with patch.object(native, "is_available", return_value=True), \
             patch.object(native, "click_element", new=click), \
             patch.object(native, "focus_window", new=focus), \
             patch.object(native, "_follow_renamed_window", new=lambda w: w), \
             patch.object(native.foreground, "waiting_dialog", return_value=None), \
             patch.object(verification, "pre_check", new=skip), \
             patch.object(verification, "post_verify", new=skip):
            _run(native.run_app_steps(steps))
        return seen

    def test_a_click_without_a_window_inherits_the_focused_one(self):
        self.assertEqual(self._clicked_in([
            {"action": "focus", "params": {"name": "Notes - Editor"}},
            {"action": "click", "params": {"selector": "name:File"}},
        ]), ["Notes - Editor"])

    def test_a_click_that_names_its_window_keeps_it(self):
        self.assertEqual(self._clicked_in([
            {"action": "focus", "params": {"name": "Notes - Editor"}},
            {"action": "click", "params": {"selector": "name:Save", "window": "Other"}},
        ]), ["Other"])


# ─── 4. A dialog that had not drawn itself yet ────────────────────────────────

class TestAFailureIsLookedAtTwice(unittest.TestCase):
    """The screenshot is taken the instant a click returns; the dialog it opens
    appears a moment later."""

    STEP = {"type": "app", "action": "click", "params": {"selector": "name:Save as"}}

    @staticmethod
    def _seen(outcome, text, tier="vision"):
        return verification.VerifyResult(
            outcome=outcome, observation=text, confidence=0.9, tier=tier)

    def _verify(self, *looks):
        once = AsyncMock(side_effect=list(looks))
        settle = AsyncMock()
        with patch.object(verification, "_vision_verify_once", new=once), \
             patch.object(verification, "_settle", new=settle):
            out = _run(verification.vision_verify(
                self.STEP, verification.VerifyResult.ambiguous("click")))
        return out, once, settle

    def test_a_dialog_that_appears_on_the_second_look_is_a_success(self):
        out, once, settle = self._verify(
            self._seen(Outcome.FAILED, "the dialog has not appeared"),
            self._seen(Outcome.SUCCEEDED, "the Save as dialog is open"))
        self.assertEqual(out.outcome, Outcome.SUCCEEDED)
        self.assertEqual(once.await_count, 2)
        settle.assert_awaited_once()

    def test_a_failure_that_is_real_is_still_a_failure(self):
        out, once, _ = self._verify(
            self._seen(Outcome.FAILED, "nothing happened"),
            self._seen(Outcome.FAILED, "still nothing"))
        self.assertEqual(out.outcome, Outcome.FAILED)
        self.assertEqual(out.observation, "still nothing")
        self.assertEqual(once.await_count, 2)

    def test_a_success_is_not_looked_at_again(self):
        out, once, settle = self._verify(
            self._seen(Outcome.SUCCEEDED, "dialog open"))
        self.assertEqual(out.outcome, Outcome.SUCCEEDED)
        self.assertEqual(once.await_count, 1)
        settle.assert_not_awaited()

    def test_a_second_look_that_could_not_happen_leaves_the_first_standing(self):
        out, _, _ = self._verify(
            self._seen(Outcome.FAILED, "no dialog"),
            verification.VerifyResult.ambiguous("click"))
        self.assertEqual(out.outcome, Outcome.FAILED)
        self.assertEqual(out.observation, "no dialog")

    def test_a_look_that_never_reached_the_model_is_not_retried(self):
        out, once, settle = self._verify(verification.VerifyResult.ambiguous("click"))
        self.assertEqual(out.tier, "ambiguous")
        self.assertEqual(once.await_count, 1)
        settle.assert_not_awaited()


# ─── 5. The app's own dialog is not drift ─────────────────────────────────────

class TestTheAppsOwnDialogIsNotFocusDrift(unittest.TestCase):
    """`Save as` has another title than `*hello - Notepad` and the same process."""

    PARAMS = {"selector": "name:Save", "window": "*hello - Notepad"}

    def _pre(self, *, active_title, same_app):
        aa = MagicMock()
        aa.focus_matches = MagicMock(return_value=(same_app, active_title))
        with patch.object(verification, "_get_app_automation", return_value=aa), \
             patch("pygetwindow.getActiveWindow",
                   return_value=MagicMock(title=active_title)):
            return _run(verification._pre_app_click(dict(self.PARAMS), None))

    def test_a_dialog_of_the_same_app_in_front_passes(self):
        res = self._pre(active_title="Save as", same_app=True)
        self.assertNotEqual(res.outcome, Outcome.FAILED, res.observation)

    def test_another_app_in_front_is_still_drift(self):
        res = self._pre(active_title="Mozilla Firefox", same_app=False)
        self.assertEqual(res.outcome, Outcome.FAILED)
        self.assertIn("focus drift", res.observation)

    def test_without_the_app_layer_a_title_mismatch_is_still_drift(self):
        with patch.object(verification, "_get_app_automation", return_value=None), \
             patch("pygetwindow.getActiveWindow",
                   return_value=MagicMock(title="Save as")):
            res = _run(verification._pre_app_click(dict(self.PARAMS), None))
        self.assertEqual(res.outcome, Outcome.FAILED)


# ─── 6. Two quoted words are not one quoted string ────────────────────────────

class TestOnlyAWholeQuotedStringIsTypedVerbatim(unittest.TestCase):
    """Live, 2026-12-13: "type 'hello', and save the file as 'hello3'" began and
    ended with a quote, so everything between the first and the last was typed
    into the document -- and the reply said it had been saved."""

    def test_one_quoted_string_is_taken_whole(self):
        from assistant.automation.router import _single_quoted_literal as lit
        self.assertEqual(lit("'hello'"), "hello")
        self.assertEqual(lit('"hello world"'), "hello world")
        self.assertEqual(lit("'don't'"), "don't")

    def test_two_quoted_strings_with_words_between_are_not_one(self):
        from assistant.automation.router import _single_quoted_literal as lit
        self.assertIsNone(lit("'hello', and save the file as 'hello3'"))
        self.assertIsNone(lit('"a" and "b"'))

    def test_what_is_not_a_quoted_string_is_not_taken(self):
        from assistant.automation.router import _single_quoted_literal as lit
        for text in ("hello", "'hello", "hello'", "'", "", "'hello' there"):
            self.assertIsNone(lit(text), text)


class TestTheTypeShortcutCallSite(unittest.TestCase):
    """The helper is only worth anything if the shortcut asks it."""

    def _run_goal(self, goal):
        import assistant.automation.router as router
        from assistant.automation import step_cache

        ran = AsyncMock(return_value="Typed text into focus")
        llm = AsyncMock(return_value="[]")
        with patch.object(router, "_extract_target_app",
                          return_value=("notepad", goal)), \
             patch.object(router, "_resolve_target_window",
                          new=AsyncMock(return_value="Untitled - Notepad")), \
             patch.object(router, "_detect_new_tab_key", return_value=None), \
             patch.object(native, "list_elements", new=AsyncMock(return_value="")), \
             patch.object(native, "run_app_steps", new=ran), \
             patch.object(step_cache, "load_cached_steps", return_value=None):
            _run(router._execute_native_task(f"open Notepad and {goal}", llm))
        typed = [st["params"]["text"] for call in ran.await_args_list
                 for st in call.args[0] if st.get("action") == "type"]
        return typed, llm

    def test_a_goal_with_two_quoted_parts_goes_to_the_planner(self):
        typed, llm = self._run_goal("type 'hello', and save the file as 'hello3'")
        self.assertEqual(typed, [], f"typed into the document: {typed}")
        llm.assert_awaited()

    def test_a_single_quoted_string_is_still_typed_without_the_model(self):
        typed, llm = self._run_goal("type 'hello world'")
        self.assertEqual(typed, ["hello world"])
        llm.assert_not_awaited()


# ─── 7. Saving what an app has open is the app's job, not a file's ────────────

class TestThePlannerKnowsWhichToolSavesAnOpenDocument(unittest.TestCase):
    """Live, 2026-12-13: the planner sent "save the current document as X" to
    `file_task`, which created an empty file of that name in TENKA's own folder
    after a confirmation, and the reply read as if the document had been saved.
    The model chooses from the descriptions it is shown; these are them."""

    def setUp(self):
        from assistant.actions.planner import planner
        self.manifest = planner.TOOL_MANIFEST
        self.rendered = planner._render_tool_descriptions()

    def test_the_file_tool_says_it_cannot_see_what_an_app_has_open(self):
        self.assertIn("cannot see or save what an application has open",
                      self.manifest["file_task"]["description"])

    def test_the_app_tool_claims_saving_the_open_document(self):
        self.assertIn("Saving, exporting or closing the document an app has open",
                      self.manifest["app_action"]["description"])

    def test_both_reach_the_prompt_the_model_reads(self):
        self.assertIn("cannot see or save what an application has open", self.rendered)
        self.assertIn("Saving, exporting or closing the document an app has open",
                      self.rendered)


# ─── 8. Opening an app does not sleep for a window that is already there ──────

class TestOpeningDoesNotSleepForAWindowThatExists(unittest.TestCase):
    def _win(self, title):
        return MagicMock(title=title)

    def test_a_window_that_exists_returns_at_once(self):
        sleep = AsyncMock()
        with patch("pygetwindow.getAllWindows", return_value=[self._win("Untitled - Notepad")]), \
             patch.object(native.asyncio, "sleep", new=sleep):
            self.assertTrue(_run(native._wait_for_window("notepad", 2.0)))
        sleep.assert_not_awaited()

    def test_a_window_that_appears_later_is_found_when_it_does(self):
        polls = iter([[], [], [self._win("Untitled - Notepad")]])
        with patch("pygetwindow.getAllWindows", side_effect=lambda: next(polls)), \
             patch.object(native.asyncio, "sleep", new=AsyncMock()) as sleep:
            self.assertTrue(_run(native._wait_for_window("notepad", 5.0)))
        self.assertEqual(sleep.await_count, 2)

    def test_a_window_that_never_appears_gives_up_at_the_ceiling(self):
        with patch("pygetwindow.getAllWindows", return_value=[self._win("Calculator")]):
            started = time.monotonic()
            found = _run(native._wait_for_window("notepad", 0.25))
            took = time.monotonic() - started
        self.assertFalse(found)
        self.assertLess(took, 1.5)

    def test_open_app_asks_instead_of_sleeping_a_flat_two_seconds(self):
        windows = iter([[], [self._win("Untitled - Notepad")]])
        waited = AsyncMock(return_value=True)
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)

        pag = types.ModuleType("pyautogui")
        with patch.dict(sys.modules, {"pyautogui": pag}), \
             patch.object(native, "_backend", "terminator"), \
             patch.object(native, "is_available", return_value=True), \
             patch.object(native, "ensure_desktop", return_value=MagicMock()), \
             patch("pygetwindow.getAllWindows", side_effect=lambda: next(windows)), \
             patch.object(native.foreground, "bring_to_front",
                          new=AsyncMock(return_value=True)), \
             patch.object(native, "_wait_for_window", new=waited), \
             patch.object(native.asyncio, "sleep", new=sleep):
            out = _run(native.open_app("notepad"))
        self.assertTrue(out.startswith("Opened application"), out)
        waited.assert_awaited_once()
        self.assertNotIn(2.0, sleeps, "a flat two-second sleep is back")


if __name__ == "__main__":
    unittest.main()
