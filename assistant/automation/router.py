"""
desktop_automation.py — Unified desktop automation router for TENKA.

Routes automation tasks to the best backend:
  1. Playwright (browser_automation.py) — for web/browser tasks
  2. Terminator (app_automation.py) — for native Windows app tasks
  3. Vision loop (computer_agent.py) — fallback for complex/undetectable tasks

Routing is fully dynamic — zero hardcoded app lists:
  - URL regex detection → browser
  - Running process/window detection → native app (Terminator)
  - User preferences → override any automatic routing
  - Accessibility tree probe → verify Terminator can handle it
  - Vision loop → last resort fallback
"""

import asyncio
import logging
import re
import json
from typing import Optional, Tuple, Dict, Any
from urllib.parse import urlparse

from .. import config
from ..core.verdict import Outcome
from ..core.known_apps import APP_FACTS, get_apps_by_category

logger = logging.getLogger("desktop_automation")


async def _maybe_await(func, *args, **kwargs):
    if asyncio.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    return func(*args, **kwargs)

_URL_PATTERN = re.compile(
    r'https?://[^\s]+|'
    r'www\.[^\s]+|'
    r'(?<!@)\b\w+\.(com|org|net|io|dev|edu|gov|co|app|ai)\b',
    re.IGNORECASE
)


def _extract_domain(url_or_text: str) -> str | None:
    """Extract the registrable domain from a URL or text containing a URL.

    Returns the domain without www prefix (e.g. "github.com"), or None
    if no URL can be found.
    """
    m = _URL_PATTERN.search(url_or_text)
    if not m:
        return None
    raw = m.group(0)
    if not raw.startswith("http"):
        raw = "https://" + raw
    host = urlparse(raw).hostname or ""
    return host.removeprefix("www.").lower() or None


_BROWSER_INTENT_PATTERNS = re.compile(
    r'\b(visit|browse|web\s*page|website|login\s+to|sign\s+in\s+to|'
    r'fill\s+(out\s+)?(the\s+)?form|submit\s+form|'
    r'download\s+from|scrape|fetch\s+page|'
    r'search\s+(for|on|the\s+web|google|internet))\b',
    re.IGNORECASE
)

# ─── DOM-mode routing patterns ──────────────────────────────────────────────
#
# Goals shaped like form-fill / submit / login → prefer DOM-mode when a
# browser driver is connected. Keep the keyword list aligned with
# browser_dom_orchestrator's
# _SUBMIT_NAME_TOKENS so the routing layer and the planner agree on what
# "form-shape" means.
_FORM_INTENT_RE = re.compile(
    r'\b(fill|set|choose|pick|submit|enter|select|type|register|sign\s*up|signup|'
    r'log\s*in|login|sign\s*in|signin|checkout|book|schedule|'
    r'subscribe|register|create\s+account|complete\s+(?:the\s+)?form)\b',
    re.IGNORECASE,
)

# Goals shaped like extraction / read / summarize → vision-loop is fine
# (no need for DOM perception). Saves the cost of perceiving a tree we
# won't act against.
_EXTRACTION_RE = re.compile(
    r'\b(read|summari[sz]e|tell\s+me|what\s+(does|is)|extract|'
    r'show\s+me|describe|find\s+text|copy\s+text)\b',
    re.IGNORECASE,
)

# Canvas / WebGL / Flutter Web heavy apps where DOM perception is opaque.
# These ALWAYS route to vision regardless of which browser driver is up.
# Generic words that describe a drawing surface. These are not brand names and
# belong in an expression: "whiteboard", "canvas" and "draw" mean the same
# thing whoever makes the app. The nine product names that used to sit beside
# them moved to `core/known_apps.py` as `canvas_app` rows -- `CLAUDE.md` forbids
# a regex that mentions a brand outright, and the tenth such app should be a row
# of data rather than an edit to this line.
_CANVAS_INTENT_RE = re.compile(
    r'\b(whiteboard|canvas|draw|drawing|paint|sketching)\b',
    re.IGNORECASE,
)


def _names_a_canvas_app(goal: str) -> bool:
    """Does `goal` mention **any** app whose document is a canvas?

    Asked of the app table, so an app taught at runtime is found the same way a
    built-in one is.

    **Any, not the first.** The first version stopped at the longest name it
    found and answered about that one, which got "open figma in chrome"
    exactly backwards: `chrome` is longer, so the answer was "not a canvas" and
    the step went to a tier that cannot see a canvas. A goal naming two apps
    needs the tier that can handle the harder of them, and the ordering that
    bug made necessary disappears with it -- there is nothing left for
    longest-first to disambiguate.
    """
    from ..core.known_apps import KNOWN_APPS

    lowered = (goal or "").lower()
    for canonical, entry in KNOWN_APPS.items():
        if entry.category != "canvas_app":
            continue
        for name in (canonical, *entry.aliases):
            if re.search(r"\b" + re.escape(name) + r"\b", lowered):
                return True
    return False

_BROWSER_PLAN_PROMPT = """\
Convert this browser task into a sequence of steps.
Return ONLY a JSON array of steps, no other text.
Each step: {{"action": "...", "params": {{...}}}}

Actions:
- navigate: {{"url": "https://..."}} 
- click: {{"selector": "CSS selector or text"}}
- fill: {{"selector": "CSS selector", "value": "text to type"}}
- extract_text: {{}} (get all visible text from current page)
- extract_selector: {{"selector": "CSS selector"}}
- screenshot: {{}}
- wait: {{"selector": "CSS selector"}} or {{"time_ms": 2000}}
- press: {{"key": "Enter"}}
- select: {{"selector": "CSS selector", "value": "option text"}}

Example — "check the latest news on bbc":
[
  {{"action": "navigate", "params": {{"url": "https://www.bbc.com/news"}}}},
  {{"action": "wait", "params": {{"time_ms": 2000}}}},
  {{"action": "extract_text", "params": {{}}}}
]

Example — "log in to my account on example site":
[
  {{"action": "navigate", "params": {{"url": "https://example.com/login"}}}},
  {{"action": "fill", "params": {{"selector": "input[type=email]", "value": "user@example.com"}}}},
  {{"action": "fill", "params": {{"selector": "input[type=password]", "value": "mypassword"}}}},
  {{"action": "click", "params": {{"selector": "button[type=submit]"}}}},
  {{"action": "wait", "params": {{"time_ms": 3000}}}},
  {{"action": "extract_text", "params": {{}}}}
]

RULES:
- First step should almost always be navigate
- If a [Target URL: ...] is provided, use that EXACT URL for the navigate step — do not guess or search within the site
- If [Interactive elements] are listed in the task, you MUST pick selectors from that list for fill/click actions
- Otherwise use generic CSS selectors (input[type=email], button[type=submit])
- End with extract_text if the user needs information back
- ONLY interact with elements directly relevant to the goal — do NOT click or fill elements unrelated to the task. If the page has 10 elements but only 2 are needed, use only those 2
- Each click/fill must have a clear reason tied to the goal. "Click everything and see what happens" is WRONG
- For booking/purchasing: click the item link or "Book" button first, then fill forms if needed. Do NOT click city selectors, location buttons, or navigation menus unless the goal requires changing them

{region_hint}
Task: {goal}
"""

def _running_window_context(window: str, elements: str) -> str:
    """What the app planner is told about a window that is already open.

    The title and element names are written by the app or its document, so
    they go in a data block, never into the instructions.
    """
    from ..core.fence import render_untrusted_block
    already_open_hint = (
        "IMPORTANT: The application is ALREADY OPEN, FOCUSED, and ready for input. "
        "The currently focused window title is given below, EXACTLY: it is the "
        "'Window title' line. For any step that takes a 'window' param, you MUST use this EXACT string. "
        "Do NOT invent, shorten, expand, or substitute any other window title — "
        "if you are tempted to use a different name, you are wrong. "
        "Do NOT include 'open', 'focus', or 'press_key ctrl+n/ctrl+t' steps — that is already handled. "
        "Start directly with interaction steps (click, type, get_text).\n"
    )
    seen = f"Window title: {window}"
    if elements:
        seen += f"\nAvailable elements in this window:\n{elements}"
    return f"\n{already_open_hint}\n{render_untrusted_block(seen, label='window')}\n"


_APP_PLAN_PROMPT = """\
Convert this desktop application task into a sequence of steps.
Return ONLY a JSON array of steps, no other text.
Each step: {{"action": "...", "params": {{...}}}}

Actions:
- open: {{"name": "app name"}}
- focus: {{"name": "window title substring"}}
- click: {{"selector": "name:ElementName", "window": "optional window title"}}
- type: {{"text": "text to type", "selector": "optional element", "window": "optional"}}
- get_text: {{"selector": "name:ElementName", "window": "optional"}}
- wait: {{"seconds": 2}}
- press_key: {{"key": "enter"}}
- close: {{"name": "window title"}}

Selector formats (Windows Accessibility Tree):
- name:ElementName — find by accessible name (visible label or control name). This is the PRIMARY selector.
- role:ControlType — find by control type (Button, Edit, Text, etc.)
- window:Title — scope to a specific window
NOTE: ONLY use name: and role: selectors. Do NOT use automationid: — it is not supported.

RULES:
- Use name: selectors based on the visible text labels you'd see in the app
- Always include "window" param when interacting with a specific app
- Add wait after open to let the app load
- If available elements are provided below, use ONLY those exact selectors
- Prefer name: selectors with the exact visible text shown in the available elements list
- ALWAYS end with a get_text step if the task produces a visible result (calculation, status, content). The user needs to hear the result.
- IMPORTANT: For entering values, numbers, expressions, or any data — use "type" action, NOT individual "click" steps. The system sends keyboard input directly. For example, to compute 25+4 on a calculator, use type with text "25+4=" — do NOT click digit buttons one by one. Use "click" only for UI navigation (menu items, tabs, toggles), not for data entry.
- For typing into apps without a specific selector, omit the selector — the system types into the focused field
- For text editors (Notepad, etc.), do NOT click on existing text content — just use type action without a selector to type at the current cursor position. NEVER overwrite the user's existing work. If told to open a new document, use press_key "ctrl+n" first.
- NEVER use existing content text as a selector (e.g., don't click on "remove extra noise..." to position cursor). Content changes and is not a reliable selector.
- For browsers, if told to open a new tab, use press_key "ctrl+t" first. NEVER overwrite the user's current tab.

Example — "open notepad and type a reminder":
[
  {{"action": "open", "params": {{"name": "notepad"}}}},
  {{"action": "wait", "params": {{"seconds": 2}}}},
  {{"action": "type", "params": {{"text": "Remember to buy groceries", "window": "Notepad"}}}}
]

Example — "focus settings and click on display":
[
  {{"action": "focus", "params": {{"name": "Settings"}}}},
  {{"action": "wait", "params": {{"seconds": 1}}}},
  {{"action": "click", "params": {{"selector": "name:Display", "window": "Settings"}}}}
]

{available_elements}

Task: {goal}
"""


def _check_routing_preference(goal: str) -> Optional[str]:
    """
    Check preferences for automation routing overrides.
    Returns "browser", "native", "vision", or None if no preference.
    """
    try:
        from .. import preferences
        # Folded into the same guard rather than imported below: this whole
        # function's contract is "return None on any problem" -- it is a
        # preference lookup, not a requirement -- and an unguarded import here
        # would raise out of `detect_backend`, which every automation goal
        # passes through. The thresholds come from the repo module because that
        # is where the ladder is defined; `automation/ -> storage/` is legal.
        from ..storage.repos.preference import (
            CONFIDENCE_ASK, CONFIDENCE_SILENT, USER_STATED_SOURCES,
        )
    except ImportError:
        return None
    
    _SKIP_WORDS = frozenset({
        "open", "close", "click", "type", "search", "find", "go", "navigate",
        "the", "a", "an", "in", "on", "to", "for", "and", "or", "my", "me",
        "please", "can", "you", config.ASSISTANT_NAME_LOWER, "hey", "i", "want", "need", "use",
        "with", "from", "this", "that", "it", "is", "at", "of", "do",
    })
    words = [w.lower().strip(_WORD_PUNCT) for w in goal.split() if len(w) > 2]
    candidates = [w for w in words if w not in _SKIP_WORDS]
    
    # Provenance, not just confidence. This is routing **priority 1** -- it
    # runs before URL detection -- so what it accepts decides how a goal is
    # executed before anything else gets a say.
    #
    # The old bar was a bare `>= 0.4`, which is `CONFIDENCE_ASK`: enough to
    # apply while mentioning it, never enough to apply silently. Routing is
    # silent. Combined with `reflection.py` passing the model's own confidence
    # straight through, one nightly cycle could steer execution on a pattern
    # the model said it had seen.
    #
    # Now: a preference the *user* stated acts at `CONFIDENCE_ASK`, because
    # they said it. Anything else -- reflection, or a writer nobody has
    # classified -- has to reach `CONFIDENCE_SILENT`, which the ladder only
    # grants after repetition TENKA counted itself (`bump_confidence`,
    # +0.15 each) or an explicit confirmation. A proposal is not evidence.
    for word in candidates:
        try:
            pref = preferences.get_preference(f"automation_{word}")
            if not pref:
                continue
            _stated = pref.get("source") in USER_STATED_SOURCES
            _floor = CONFIDENCE_ASK if _stated else CONFIDENCE_SILENT
            if pref.get("confidence", 0) >= _floor:
                return pref["value"]
            logger.info(
                f"[DA] routing preference 'automation_{word}' ignored: "
                f"source={pref.get('source')!r} confidence={pref.get('confidence')} "
                f"below {_floor} for that provenance"
            )
        except Exception:
            pass
    return None

# Window title patterns that indicate an empty/new document or tab
_EMPTY_TAB_PATTERNS = re.compile(
    r'(?:^untitled|^new\s|^new tab|^unnamed|^\*?untitled)',
    re.IGNORECASE,
)
# App names that are text editors (type into them)
_text_editor_escaped = sorted(
    (re.escape(name) for name in get_apps_by_category("text_editor")),
    key=len, reverse=True,
)
_TEXT_EDITOR_NAMES = re.compile(
    r'\b(?:' + '|'.join(_text_editor_escaped) + r')\b',
    re.IGNORECASE,
)
# App names that are browsers (navigate in them)
_browser_escaped = sorted(
    (re.escape(b) for b in config.BROWSER_NAMES),
    key=len, reverse=True,
)
_BROWSER_ALT = '|'.join(_browser_escaped)
_BROWSER_NAMES = re.compile(r'\b(?:' + _BROWSER_ALT + r')\b', re.IGNORECASE)


def _extract_doc_part(window_title: str) -> tuple[str, str]:
    """Strip unsaved-indicator and split 'Doc - App' into (doc_part, clean_title)."""
    clean = window_title.lstrip('*').strip()
    parts = clean.rsplit(' - ', 1)
    doc = parts[0].strip() if len(parts) >= 2 else clean
    return doc, clean


def _detect_new_tab_key(window_title: str, goal: str) -> str | None:
    """
    Return the keyboard shortcut to open a new tab/document if existing content detected.
    Returns 'ctrl+n' for text editors, 'ctrl+t' for browsers, or None.
    """
    doc_part, clean_title = _extract_doc_part(window_title)

    is_empty = bool(_EMPTY_TAB_PATTERNS.search(doc_part)) or not doc_part
    if is_empty:
        return None

    if _TEXT_EDITOR_NAMES.search(window_title):
        return "ctrl+n"

    if _BROWSER_NAMES.search(window_title):
        goal_lower = goal.lower()
        if any(w in goal_lower for w in ("search", "go to", "open", "navigate", "browse", "look up")):
            return "ctrl+t"

    return None


def _build_new_tab_hint(window_title: str, goal: str) -> str:
    """
    Detect if the running app's current tab/document has existing content.
    Returns an instruction string for the LLM planner to open a new tab first,
    or empty string if the current tab is already empty/new.
    """
    doc_part, clean_title = _extract_doc_part(window_title)

    is_empty = bool(_EMPTY_TAB_PATTERNS.search(doc_part)) or not doc_part

    if is_empty:
        return ""  # Already empty, no new tab needed

    # Text editors: existing content → Ctrl+N for new document
    if _TEXT_EDITOR_NAMES.search(window_title):
        return (
            f"The current document has existing content ('{doc_part}'). "
            f"Do NOT type into it — press Ctrl+N FIRST to open a new blank document, "
            f"then wait 1 second, then proceed with your task.\n"
        )

    # Browsers: existing page → Ctrl+T for new tab (for navigation/search goals)
    if _BROWSER_NAMES.search(window_title):
        goal_lower = goal.lower()
        is_nav = any(w in goal_lower for w in ("search", "go to", "open", "navigate", "browse", "look up"))
        if is_nav:
            return (
                f"The current tab has an existing page ('{doc_part}'). "
                f"Press Ctrl+T FIRST to open a new tab, then wait 1 second, "
                f"then proceed with navigation/search.\n"
            )

    return ""


# ─── Active-app signal helpers ──────────────────────────────────────────────
#
# Three small, side-effect-free probes onto the OS so callers can ask "what is
# the user actually looking at right now?" without each one re-implementing
# psutil / pygetwindow / browser-driver plumbing. `detect_active_app()` is the public
# composite — the manifest layer's manifest_registry reads it to choose which app manifest
# to apply, and preference-based routing can be re-expressed in terms of it later.
#
# Keep these synchronous. The browser-URL probe deliberately returns "" when
# the only available source would require an async call to the connected browser
# — async callers that need a live URL ask the connected browser for it.


def _get_running_processes() -> list[str]:
    """Return process executable names currently running on the system.

    Uses psutil (same library `automation/native.py` uses for its tray-aware
    process scan). Names are returned in their native case (e.g. "Spotify.exe")
    with empty / unreadable entries filtered out. Returns `[]` on any failure
    so callers can treat "no signal" and "scan failed" identically.
    """
    try:
        import psutil
    except ImportError as e:
        logger.debug(f"[ACTIVE_APP] psutil unavailable: {e}")
        return []
    try:
        names: list[str] = []
        for proc in psutil.process_iter(['name']):
            try:
                name = proc.info.get('name') or ''
            except Exception:
                continue
            if name:
                names.append(name)
        return names
    except Exception as e:
        logger.debug(f"[ACTIVE_APP] process scan failed: {e}")
        return []


def _get_foreground_window_title() -> str:
    """Return the title of the OS-level focused window, or "" on failure.

    Thin wrapper over `io.screen.get_active_window()` so the active-app
    detection surface stays self-contained at the router layer.
    """
    try:
        from ..io import screen
        return screen.get_active_window() or ""
    except Exception as e:
        logger.debug(f"[ACTIVE_APP] foreground window probe failed: {e}")
        return ""


def _get_active_browser_url() -> str:
    """Return the URL of the user's focused browser tab, or "" if unknown.

    Reading the live tab URL means an RPC to the connected browser, which
    cannot run from a synchronous probe. The synchronous path returns "" so
    manifest dispatch falls back to the window-title / process-name signals.
    Async callers that need the URL ask the browser driver directly.
    """
    # TODO(manifest): wire the async read once a sync-from-async bridge exists.
    return ""


def detect_active_app() -> dict[str, Any]:
    """Return a snapshot of what the user is currently focused on.

    Returns ``{"process_names": [...], "window_title": "...", "active_url": "..."}``.

    Used by the manifest layer's ``manifest_registry.get_for_active_app()`` and reusable by
    any other caller that needs the same active-window signal that backs
    preference-based routing — avoids duplicating the psutil / pygetwindow /
    browser-driver plumbing.
    """
    return {
        "process_names": _get_running_processes(),
        "window_title": _get_foreground_window_title(),
        "active_url": _get_active_browser_url(),
    }


_DETECT_STOP_WORDS = frozenset({
    "open", "close", "launch", "start", "run", "focus", "switch", "go",
    "the", "a", "an", "in", "on", "to", "for", "and", "or", "my", "me",
    "please", "can", "you", config.ASSISTANT_NAME_LOWER, "hey", "with", "from", "this", "that",
    "it", "is", "at", "of", "do", "use", "check", "show", "find", "get",
    "set", "turn", "make", "put", "click", "type", "search", "play",
    "pause", "stop", "next", "back", "forward", "new", "tab", "window",
})

# ─── Generic category nouns / content verbs (not specific app names) ────────
#
# Linguistic categories that look syntactically like app names in patterns
# such as "open X" or "X on Y" but never are. Without these, the router
# captures "browser" / "music" / "video" as app names, then tries to launch
# them via Win-key search — which (e.g.) opened the "browser-cache" folder
# in File Explorer when the user said "play X on browser".
#
# Kept generic — never a specific brand. THE-rule: routing decisions over
# real apps (Spotify, Chrome, Notepad) come from `known_apps` / preferences,
# not regex shortcuts.
_GENERIC_CATEGORY_WORDS = frozenset({
    "browser", "music", "video", "videos", "movie", "movies",
    "song", "songs", "playlist", "site", "website", "app", "apps",
    "player", "stream", "audio",
})

# Content verbs that the `launch_keyword` regex (`open|launch|start|run` + word)
# wrongly captures as app names — e.g. "open play cat videos" → app="play".
# Falling through to the LLM planner is correct here.
_LAUNCH_VERB_STOPLIST = frozenset({
    "play", "watch", "listen", "stream", "search", "find", "show",
    "get", "make", "send", "tell", "ask",
})

# Matches goals that are LITERALLY just "open the browser" with no payload —
# the only case where routing to native-focus on a running browser is what
# the user actually wants. Anything richer (content verbs, site names,
# form-fill) is browser-content work and must not be silently converted to
# "focus the browser window".
_BROWSER_ONLY_GOAL_RE = re.compile(
    rf'^(?:open|launch|start|run|focus|switch\s+to)\s+'
    rf'(?:my\s+|the\s+)?(?:{_BROWSER_ALT}|browser)\s*$',
    re.IGNORECASE,
)

# Trailing "on/in browser" / "on music" / etc. — generic category suffix that
# gives the router no app signal. Stripped before the LLM planner sees the
# goal so it isn't tempted to navigate to "browser.com" or similar.
_GENERIC_SUFFIX_RE = re.compile(
    rf'\s+(?:on|in|with|using)\s+(?:the\s+|my\s+)?'
    rf'(?:{"|".join(re.escape(w) for w in _GENERIC_CATEGORY_WORDS)})\s*$',
    re.IGNORECASE,
)


def _strip_generic_category_suffix(goal: str) -> str:
    """Drop a trailing "...on browser" / "...in music" generic suffix.

    These suffixes carry no specific app routing signal — the router has
    already used them to pick a backend, and leaving them in the goal sent
    to the LLM planner can mislead it (e.g. navigating to "browser.com").
    No-op when the suffix doesn't match.
    """
    return _GENERIC_SUFFIX_RE.sub("", goal).rstrip() if goal else goal


# KI-39. `.strip(".,!?")` left quotes and apostrophes attached, so a goal
# naming a window in quotes -- which the planner's recovery prompt produces --
# yielded the candidate `notepad'`, and `"notepad'" in "notepad"` is False.
# The target was lost and the caller fell back to the foreground window.
#
# One constant for every site that splits a goal into candidate words, because
# four copies of a punctuation list is four chances for the next character to
# be added to three of them.
_WORD_PUNCT = ".,!?'\"`;:()[]{}"


def _detect_running_app(goal: str) -> Optional[str]:
    """
    Check if the goal references a currently running application.
    Returns the window title if found, None otherwise.

    Extracts meaningful words from the goal and checks if they appear in
    window titles (goal→title direction prevents over-matching).
    """
    try:
        from ..io import screen
        open_windows = screen.get_open_windows()
    except Exception:
        return None

    goal_words = [w.lower().strip(_WORD_PUNCT) for w in goal.split()]
    candidates = [w for w in goal_words if w not in _DETECT_STOP_WORDS and len(w) > 2]

    if not candidates:
        return None

    for window_title in open_windows:
        if not window_title.strip():
            continue
        # Match against the app-name portion (after last " - "), not the
        # full title.  Page/document text in the title (e.g. "Hello World
        # Page - Mozilla Firefox") must not cause a false app match.
        parts = window_title.rsplit(' - ', 1)
        app_part = parts[-1].strip().lower()
        for word in candidates:
            if word in app_part:
                return window_title

    return None

# ─── Choose browser mode (DOM vs bundled-Playwright vs vision) ──────────────


def _choose_browser_mode(
    goal: str,
    driver_state: Any,
    *,
    user_preference: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Pick how to handle a browser-content task. Returns
    `(mode, reason_meta)` where mode is one of:
      - "dom"                — DOM orchestrator (extension driver + DOM planner)
      - "vision"             — legacy vision-loop fallback (computer_agent.py)
      - "playwright_bundled" — bundled Chromium (TENKA launches its own
                               browser; used when goal needs a browser we
                               control end-to-end, not the user's session)

    `driver_state` is a `DroverState` from `extension_ws.drover_state_snapshot()`:
    whether a browser extension is connected right now.
    `user_preference` overrides the heuristics — if set, returns that mode
    immediately. Loaded from preferences at the call site.

    Decision priority:
      1. DOM-mode kill-switch off → bundled
      2. Canvas/WebGL keyword → vision (DOM is opaque)
      3. No extension connected → bundled (DOM-mode drives the user's browser)
      4. User preference → that mode
      5. Form-intent keyword → DOM
      6. Extraction-intent keyword → bundled (DOM perception waste)
      7. Default → DOM (a browser is connected; lean on the cheap path)

    The function is PURE — no I/O, no LLM calls, no side effects. It's safe
    to call repeatedly per task without performance impact.
    """
    from .. import config

    # 1. Master kill-switch
    if not getattr(config, "BROWSER_DOM_MODE_ENABLED", True):
        return "playwright_bundled", {"reason": "dom_mode_flag_off"}

    # 2. Canvas / WebGL apps — DOM is opaque, vision is the only path.
    #    This wins even when a browser is connected because the DOM tree won't have
    #    actionable content (the canvas element is a single <canvas>).
    if _CANVAS_INTENT_RE.search(goal) or _names_a_canvas_app(goal):
        return "vision", {"reason": "canvas_intent"}

    # 3. DOM-mode drives the browser the user already has open, which means a
    #    connected extension. Without one there is no existing tab to reach, so
    #    fall back to the bundled browser.
    driver_connected = bool(getattr(driver_state, "connected", False)) if driver_state else False
    if not driver_connected:
        return "playwright_bundled", {"reason": "extension_unavailable"}

    # 4. User preference — explicit user override of the heuristic
    if user_preference in ("dom", "vision", "playwright_bundled"):
        return user_preference, {"reason": "user_preference"}

    # 5. Form-shape goal — the headline DOM-mode case
    if _FORM_INTENT_RE.search(goal):
        return "dom", {"reason": "form_intent"}

    # 6. Extraction goal — vision is fine here, no perception needed
    if _EXTRACTION_RE.search(goal):
        return "playwright_bundled", {"reason": "extraction_intent"}

    # 7. Default with a browser connected — lean toward DOM-mode (cheaper path)
    return "dom", {"reason": "extension_default"}


def _route_browser_content(goal: str, running_window: str) -> Tuple[str, Dict[str, Any]]:
    """
    Bridge `_choose_browser_mode` into `detect_backend`'s return vocabulary.

    `detect_backend` returns one of: "browser" | "native" | "vision" | "dom"
                                   | "unknown" | "playwright_bundled".
    `_choose_browser_mode` returns: "dom" | "vision" | "playwright_bundled".

    For the browser-content branch (user has Firefox/Chrome open with the
    target page already loaded), we delegate the choice to the routing
    function and tag the meta with the running window so downstream code
    can log which app the decision was made against.
    """
    driver_state = None
    user_pref = None
    try:
        from ..io.api.extension_ws import drover_state_snapshot
        driver_state = drover_state_snapshot()
    except Exception:
        driver_state = None
    # User can persist a preference for "always vision" or "always dom"
    # via the preference store. Pure read-side — no mutations from the
    # routing path. Wrap in try/except so a corrupted preference DB
    # doesn't break routing.
    #
    # D2 (§10.3): provenance is consulted on read. This was the last consumer
    # in the tree that read a preference and acted on it without asking where
    # the value came from -- and it is the least forgiving place to skip that,
    # because `_choose_browser_mode` treats `user_preference` as an *override*:
    # set, it returns that mode and the heuristics never run.
    #
    # `EXPLICIT_USER_STATEMENT` rather than something lower, because that is
    # what this key means. The docstring above says it: "always vision" or
    # "always dom" is a decision a person makes, and the correction detector
    # (`preferences.py`, `source="correction"`) is the path that records one.
    # A nightly reflection cycle inventing the same key at confidence 0.4 must
    # not silently take over browser routing, which is exactly what the
    # unguarded read allowed.
    #
    # Nothing in the tree writes this key today, so this is a gate ahead of a
    # writer rather than behind one. That is the cheap direction: the
    # alternative is remembering to add it on the day someone does.
    try:
        from .. import preferences
        from ..core.provenance import Provenance, at_least
        pref_row = preferences.get_preference("automation_browser_mode")
        if isinstance(pref_row, dict):
            if at_least(pref_row.get("source"),
                        Provenance.EXPLICIT_USER_STATEMENT):
                user_pref = pref_row.get("value")
            else:
                logger.info(
                    "[DA] browser-mode preference ignored: source=%r is not a "
                    "user statement, and this preference overrides routing",
                    pref_row.get("source"),
                )
    except Exception:
        user_pref = None

    mode, meta = _choose_browser_mode(goal, driver_state, user_preference=user_pref)
    # In the browser-content scenario (user already has their own browser
    # open at the target page), "playwright_bundled" doesn't make sense —
    # we can't operate on the user's existing session without the extension
    # connected. Fall to vision-loop, the established legacy behaviour.
    # Installing the extension is what makes that session reachable at all;
    # until the user does, vision is the right fallback.
    if mode == "playwright_bundled":
        meta = {**meta, "translated_from": "playwright_bundled"}
        mode = "vision"
    meta = {**meta, "app": running_window}
    return mode, meta


def detect_backend(goal: str) -> Tuple[str, Dict[str, Any]]:
    """
    Return the detected backend and metadata dict explaining the routing.
    Backend: "browser", "native", "vision", "unknown"
    """
    # Priority 1: User Preference
    pref_backend = _check_routing_preference(goal)
    if pref_backend in ("browser", "native", "vision"):
        return pref_backend, {"reason": "user_preference", "preference": pref_backend}
    
    # Priority 2: URL pattern
    if _URL_PATTERN.search(goal):
        url_match = _URL_PATTERN.search(goal).group(0)
        return "browser", {"reason": "url_detected", "url": url_match}
    
    run_app_match = re.search(r'\b(open|launch|start|run)\s+(\w+)', goal, re.IGNORECASE)
    
    if _BROWSER_INTENT_PATTERNS.search(goal):
        # Search tasks always go to Playwright (zero vision, own browser instance)
        is_search = re.search(r'\bsearch\s+(for|on|the)', goal, re.IGNORECASE)
        running = _detect_running_app(goal)
        if running and _BROWSER_NAMES.search(running):
            # Browser-content goal targeting an already-open browser session.
            # Try to upgrade to DOM-mode when the extension is connected to
            # the user's browser. Falls back to vision-loop when it is not,
            # the goal is canvas-shaped, or the kill-switch is off.
            return _route_browser_content(goal, running)
        if is_search or (not running and not run_app_match):
            return "browser", {"reason": "browser_intent"}

    # Priority 3: Running OS process
    running_window = _detect_running_app(goal)
    if running_window:
        # Browser-window special case. `_detect_running_app` matches goal
        # words against the app-name portion of the window title, so any
        # goal mentioning "youtube" / "twitter" / etc. matches a browser
        # window currently on that site — but the user wants the *content*,
        # not to focus a stale tab. Three sub-cases:
        if _BROWSER_NAMES.search(running_window):
            # 3a. Pure focus goal ("open chrome", "switch to firefox") —
            #     intentional focus on the browser app. Native is right.
            if _BROWSER_ONLY_GOAL_RE.match(goal.strip()):
                return "native", {"reason": "running_app_detected", "app": running_window}
            # 3b. Form-shape goal — DOM mode wins when a browser is connected; falls
            #     to vision-loop in `_route_browser_content` otherwise.
            #     Preserves the "open chrome and fill form" carve-out.
            if _FORM_INTENT_RE.search(goal):
                return _route_browser_content(goal, running_window)
            # 3c. Content-shape goal ("play X on youtube", "search Y") —
            #     route to Playwright bundled, NOT _route_browser_content.
            #     With no extension connected, _route_browser_content collapses
            #     to vision-loop (3-10 vision calls). The bundled-browser
            #     path opens Chromium and navigates — zero vision calls,
            #     which is the README-promised behavior.
            return "browser", {
                "reason": "browser_content_via_running_browser",
                "running": running_window,
            }
        return "native", {"reason": "running_app_detected", "app": running_window}

    # Priority 4: App launch regex
    if run_app_match:
        app_name = run_app_match.group(2).lower()
        # Reject content verbs ("open play X" captures "play" as the app).
        # Falling through to priorities 5+ / "unknown" is correct — the
        # LLM planner will figure out the actual goal.
        if app_name not in _LAUNCH_VERB_STOPLIST:
            return "native", {"reason": "launch_keyword", "app": app_name}

    # Priority 5: "... on/in/with/using [app_name]" pattern
    # e.g., "multiply 3 and 4 on calculator", "play music on spotify"
    # Guard: when the preposition is "with"/"using" AND a form-intent verb
    # is present, Y is likely data ("fill form with john"), not an app.
    # "on"/"in" almost always indicate the target app even with form verbs
    # ("type hello world in notepad").
    named, _ = _app_named_first(goal)
    if named:
        return "native", {"reason": "app_context_pattern", "app": named}
    app_context_match = re.search(
        r'\b(?P<prep>on|in|with|using)\s+(?:the\s+)?(\w+)\s*$', goal, re.IGNORECASE
    )
    if app_context_match:
        prep = app_context_match.group("prep").lower()
        skip = prep in ("with", "using") and _FORM_INTENT_RE.search(goal)
        if not skip:
            app_name = app_context_match.group(2).lower()
            # "X on browser" → use the user's default browser via
            # _execute_browser_task, NOT open_application("browser").
            # The latter once Win-key-searched and opened the local
            # `browser-cache` Playwright folder in File Explorer.
            if app_name == "browser":
                return "browser", {"reason": "browser_category"}
            # Other generic categories ("music", "video", …) don't name
            # a specific app — fall through to "unknown" so the LLM
            # planner can route from richer context.
            if (len(app_name) > 2
                    and app_name not in ("it", "that", "this", "now", "here", "them", "all", "mode")
                    and app_name not in _GENERIC_CATEGORY_WORDS):
                return "native", {"reason": "app_context_pattern", "app": app_name}

    # Priority 6 (fallback): browser-content via form-shape goal.
    # Catches phrasings like "fill this form" that the strict
    # _BROWSER_INTENT_PATTERNS regex misses because of its rigid
    # (the\s+)? clause. When ANY open window is a browser AND the goal
    # is form-shape (per _FORM_INTENT_RE), delegate to browser-content
    # routing — which picks DOM-mode (the extension driver) or falls to vision.
    if _FORM_INTENT_RE.search(goal):
        try:
            from ..io import screen as _screen
            for window_title in (_screen.get_open_windows() or []):
                if window_title and _BROWSER_NAMES.search(window_title):
                    return _route_browser_content(goal, window_title)
        except Exception:
            pass

    return "unknown", {"reason": "no_match"}

async def can_handle(goal: str) -> Tuple[bool, str]:
    backend, meta = detect_backend(goal)
    if backend in ("browser", "native", "dom"):
        if backend == "browser":
            try:
                from .browser import automation as browser_automation
                if not browser_automation.PLAYWRIGHT_AVAILABLE:
                    return (False, "vision")
            except ImportError:
                return (False, "vision")
        elif backend == "native":
            try:
                from . import native as app_automation
                if not app_automation.is_available():
                    return (False, "vision")
            except ImportError:
                return (False, "vision")
        elif backend == "dom":
            try:
                from .browser import automation as browser_automation
                if not browser_automation.PLAYWRIGHT_AVAILABLE:
                    return (False, "vision")
            except ImportError:
                return (False, "vision")
        return (True, backend)
    return (False, backend)

from ..core.json_utils import extract_json_array as _extract_json_array


def _find_browser_executable(name: str) -> Optional[str]:
    """Locate a named browser's .exe on Windows.

    Lookup order: shutil.which (PATH) → registry App Paths
    (HKLM/HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\X.exe)
    → the install paths listed for it → LOCALAPPDATA fallback.
    Returns absolute path or None. No-op on non-Windows."""
    import sys, os, shutil
    if not sys.platform.startswith("win"):
        return None
    facts = APP_FACTS.get(name)
    if not facts or not facts.exe:
        return None
    exe_name = facts.exe

    # 1. PATH
    found = shutil.which(exe_name)
    if found:
        return found

    # 2. Registry App Paths (canonical Windows app-launch lookup)
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                key_path = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
                with winreg.OpenKey(hive, key_path) as k:
                    val, _ = winreg.QueryValueEx(k, None)  # default value
                    if val and os.path.isfile(val):
                        return val
            except OSError:
                continue
    except Exception:
        pass

    # 3. Well-known install paths
    for p in facts.install_paths:
        if os.path.isfile(p):
            return p

    # 4. LOCALAPPDATA (per-user install)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app and facts.user_install_path:
        candidate = os.path.join(local_app, facts.user_install_path)
        if os.path.isfile(candidate):
            return candidate

    return None


def open_in_browser(name: str, url: str) -> bool:
    """Open `url` in the named browser. False if it cannot be found or started."""
    import subprocess
    exe = _find_browser_executable(name)
    if not exe:
        return False
    try:
        subprocess.Popen([exe, url], close_fds=True)
    except OSError as e:
        logger.warning(f"[DA] Failed to launch {name} via {exe}: {e}")
        return False
    return True


def _format_elements(elements: list[dict]) -> str:
    """Format interactive element descriptors into prompt-ready lines."""
    return "\n".join(
        f"  - {e['s']}"
        + (f' ({e["type"]})' if e.get("type") else "")
        + (f' placeholder="{e["ph"]}"' if e.get("ph") else "")
        + (f' "{e["text"]}"' if e.get("text") and e["tag"] in ("button", "a") else "")
        for e in elements
    )


# ─── URL Recon ───────────────────────────────────────────────────────────────

async def _tavily_recon_search(query: str) -> list[dict]:
    import asyncio
    import itertools

    try:
        from .. import config as _cfg
        keys = getattr(_cfg, "TAVILY_API_KEYS", [])
    except Exception:
        return []

    if not keys:
        return []

    key_iter = itertools.cycle(keys)
    max_attempts = min(2, len(keys))

    for _ in range(max_attempts):
        api_key = next(key_iter)
        try:
            import requests as _req

            def _do_search(k=api_key):
                resp = _req.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": k,
                        "query": query,
                        "max_results": 3,
                        "search_depth": "basic",
                        "include_answer": False,
                    },
                    timeout=6,
                )
                resp.raise_for_status()
                return resp.json()

            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(None, _do_search)
            return data.get("results", [])

        except Exception as e:
            error_str = str(e).lower()
            if any(code in error_str for code in ("429", "401", "403", "rate")):
                continue
            return []

    return []


#: A recon query is a phrase naming a site or a task, never a document.
_MAX_RECON_QUERY_CHARS = 400

# ─── Recon query shaping and host choice ────────────────────────────────────
#
# Both of these were inline in `_url_recon` and both were wrong in the same
# way: an unvalidated guess that silently won. Extracted as pure functions so
# they can be tested without a search provider -- the bug they caused took a
# live run and a log read to find, and neither needed a network call to
# reproduce once the decision was separable.

# Words that mean "answer this for where I am". The city is appended to a
# recon query only when one is present.
#
# Appending it unconditionally is what produced `hif.wikipedia.org` for
# "Open Wikipedia and find Alan Turing's birth year" on 2026-08-22: the query
# that left this machine carried a city name that had nothing to do with the
# question, and the search provider ranked a regional-language Wikipedia
# first. Alan Turing's birth year is the same in every city.
#
# Locality cues only -- never a category or product name. "restaurant" and
# "hotel" are *domains* that often want a location; "near me" is a request
# for one. Listing domains here would be a hardcoded topic table, which is
# exactly what THE-rule forbids.
# Single words only where the word cannot mean anything else. "open" was in
# this set for one round and matched "**Open** Wikipedia" -- the most common
# verb in the whole system -- which is the same over-claiming mistake as the
# routing pattern this pass also fixed, made while fixing it. Ambiguous
# state words (open, closes, drive, walk) live in the phrase list instead,
# where the surrounding words disambiguate them.
_LOCALITY_CUES = frozenset({
    "near", "nearby", "nearest", "closest", "local", "locally",
    "directions", "distance", "commute", "delivery",
})
_LOCALITY_PHRASES = ("near me", "around here", "around me", "in my area",
                     "close to me", "next to me", "where i am",
                     "open now", "still open", "closest to me",
                     "how far", "walking distance")


def _is_locality_query(text: str) -> bool:
    """Does answering this depend on where the user is?"""
    low = (text or "").lower()
    if any(p in low for p in _LOCALITY_PHRASES):
        return True
    return bool({w.strip(_WORD_PUNCT) for w in low.split()} & _LOCALITY_CUES)


def _host_specificity(host: str) -> int:
    """How many labels sit in front of the registrable domain.

    `wikipedia.org` -> 0, `en.wikipedia.org` -> 1, `a.b.wikipedia.org` -> 2.
    Lower is more canonical. Deliberately arithmetic on labels rather than a
    list of preferred subdomains: a preferred-subdomain list would need an
    entry per site, which is the app-specific table THE-rule forbids.
    """
    labels = [l for l in (host or "").lower().split(".") if l]
    # `co.uk`-style public suffixes make the registrable domain two labels.
    # Two is the floor either way, so anything beyond it is a subdomain.
    return max(0, len(labels) - 2)


def _choose_recon_url(results: list[dict], hints: list[str]) -> tuple[str | None, str]:
    """Pick a URL from search results. Returns (url, reason).

    The old version returned the *first* result whose hostname contained a
    hint and discarded the rest silently, so `"wikipedia" in "hif.wikipedia.org"`
    won on search rank alone and the log printed only the winner -- there was
    no way to see from the log that `en.wikipedia.org` had also matched.

    Now: every hint match is collected, the least specific host wins, and ties
    keep search order. The reason string names how many candidates there were,
    so an ambiguous choice is visible in the log rather than invisible.
    """
    usable = [r for r in results if r.get("url")]
    if not usable:
        return None, "no results"

    for hint in hints:
        matches = [
            r for r in usable
            if hint in ((urlparse(r["url"]).hostname or "").lower())
        ]
        if not matches:
            continue
        best = min(
            enumerate(matches),
            key=lambda pair: (
                _host_specificity(urlparse(pair[1]["url"]).hostname or ""),
                pair[0],
            ),
        )[1]
        host = urlparse(best["url"]).hostname or ""
        if len(matches) > 1:
            others = ", ".join(
                sorted({(urlparse(r["url"]).hostname or "") for r in matches})
            )
            reason = (f"matched {hint!r} in {len(matches)} hosts ({others}); "
                      f"chose {host} as least specific")
        else:
            reason = f"matched {hint!r} in {host}"
        return best["url"], reason

    return usable[0]["url"], "no domain hint match, using first result"



async def _url_recon(goal: str, *, planner_goal: str = "") -> str | None:
    if _URL_PATTERN.search(goal):
        return None

    # Build a richer search query: parent planner goal + GEO city
    #
    # 6a.5 review H3. `planner_goal` is preferred over the step goal here, so
    # this line decides what text leaves the machine for a third-party search
    # provider. The planner scrubs and caps the value before it is passed, but
    # this is the site that actually egresses it, so it enforces the bound
    # itself rather than trusting its caller -- a second caller added later
    # inherits the control instead of having to remember it.
    search_query = goal
    if planner_goal and planner_goal != goal:
        search_query = planner_goal
    search_query = re.sub(r"\s+", " ", search_query or "").strip()
    if len(search_query) > _MAX_RECON_QUERY_CHARS:
        logger.warning(
            f"[DA] URL recon: query of {len(search_query)} chars is a "
            f"document, not a search phrase — not sending it"
        )
        return None
    # The city is a *disambiguator*, not context: it only helps when the
    # answer depends on where the user is. Appending it to every query is
    # what sent "Alan Turing's birth year" to a regional-language Wikipedia
    # -- see _is_locality_query above.
    if _is_locality_query(search_query):
        from ..core.geolocation import get_cached_region
        _geo = get_cached_region() or {}
        _city = _geo.get("city", "")
        if _city and _city.lower() not in search_query.lower():
            search_query = f"{search_query} {_city}"

    try:
        results = await _tavily_recon_search(search_query)
    except Exception:
        return None

    results = [r for r in results if r.get("url")]
    if not results:
        return None

    # Domain hints come from the STEP goal (has site name like "BookMyShow")
    hints = [
        w.lower().strip(_WORD_PUNCT)
        for w in goal.split()
        if len(w) > 2 and w.lower().strip(_WORD_PUNCT) not in _DETECT_STOP_WORDS
    ]

    url, reason = _choose_recon_url(results, hints)
    if url is None:
        return None
    logger.info(f"[DA] URL recon: {reason} → {url}")
    return url


async def _execute_browser_task(goal: str, llm_func, *, _from_planner: bool = False,
                                _planner_goal: str = "") -> str:
    from .browser import automation as browser_automation

    # Strip a trailing generic-category suffix ("on browser", "in music"…).
    # `detect_backend` has already used that suffix to pick this backend;
    # leaving it in the goal can mislead the LLM planner into navigating
    # to "browser.com" or similar. Specific brands ("on youtube") are
    # untouched.
    goal = _strip_generic_category_suffix(goal)

    # Shortcut: "open <browser> [and] [go to] <url>" — honor the explicit
    # browser name. Playwright Chromium is wrong here (sandboxed, no user
    # data, closed by run_browser_steps' finally block).
    open_browser_match = re.match(
        rf'^(?:open|launch|start|run)\s+({_BROWSER_ALT})'
        r'(?:\s+(?:and|then)\s+)?'
        r'(?:\s*(?:go\s+to|navigate\s+to|visit|at|with|to|on|open)\s+)?'
        r'(?:(https?://[^\s]+|www\.[^\s]+|[\w-]+(?:\.[\w-]+)+(?:/[^\s]*)?))?\s*$',
        goal, re.IGNORECASE,
    )
    if open_browser_match and not _from_planner:
        import webbrowser, subprocess
        browser_name = open_browser_match.group(1).lower()
        url = open_browser_match.group(2)
        if url and not url.startswith("http"):
            url = "https://" + url
        target = url or "about:blank"

        # "browser" is generic → use system default.
        if browser_name == "browser":
            logger.info(f"[DA] Open-browser shortcut → default, target={target}")
            webbrowser.open(target)
            return f"Opened {target} in your browser" if url else "Opened your browser"

        exe = _find_browser_executable(browser_name)
        if exe:
            try:
                args = [exe, target] if url else [exe]
                subprocess.Popen(args, close_fds=True)
                logger.info(f"[DA] Open-browser shortcut → {exe} {target}")
                return f"Opened {target} in {browser_name.capitalize()}" if url else f"Opened {browser_name.capitalize()}"
            except Exception as e:
                logger.warning(f"[DA] Failed to launch {browser_name} via {exe}: {e}")

        logger.warning(f"[DA] {browser_name} not found on system; falling back to default")
        webbrowser.open(target)
        return f"Opened {target} in your default browser ({browser_name} not found)" if url else "Opened your browser"

    # Simple shortcut: direct URL navigation
    # Skip when from planner — route through run_browser_steps for page persistence.
    simple_match = re.match(r'^(go\s+to|visit|open)\s+(https?://[^\s]+|www\.[^\s]+|\w+\.\w+)$', goal, re.IGNORECASE)
    if not _from_planner and simple_match and "and" not in goal.lower() and "then" not in goal.lower():
        url = simple_match.group(2)
        if not url.startswith('http'):
            url = 'https://' + url
        return await browser_automation.extract_text(url)

    # Simple shortcut: web search → open the search page in user's real browser
    # Uses webbrowser.open(), not Playwright — user sees results in their actual browser,
    # no headless rendering, no CAPTCHA, no Playwright subprocess deadlock on Windows.
    # Skip when called from planner — the search should target the page loaded
    # by a prior step (e.g. "search for X" on Wikipedia), not a search engine.
    if not _from_planner:
        search_match = re.match(
            rf'^search\s+(?:for\s+|on\s+(?:the\s+)?(?:web|google|internet|{_BROWSER_ALT})\s+(?:for\s+)?)?(.+?)(?:\s+on\s+(?:{_BROWSER_ALT}|the\s+web|google|internet))?$',
            goal, re.IGNORECASE,
        )
        if search_match:
            from urllib.parse import quote_plus
            import webbrowser
            query = search_match.group(1).strip()
            if query:
                url = config.SEARCH_URL.replace("{query}", quote_plus(query))
                logger.info(f"[DA] Browser search shortcut: '{query}' → {url}")
                webbrowser.open(url)
                return f"Opened a web search for '{query}'"

    # ── Cache check: try cached steps before calling LLM planner ──────
    from . import step_cache as _step_cache
    _cached_steps = _step_cache.load_cached_steps("browser", "browser", goal)
    if _cached_steps is not None:
        logger.info(f"[DA] Cache HIT for browser task: {len(_cached_steps)} steps")
        try:
            res = await browser_automation.run_browser_steps(_cached_steps, _from_planner=_from_planner)
            if res.startswith("Error") or "VERIFY_FAILED" in (res or "")[:600]:
                logger.warning(f"[DA] Cached browser steps failed, deleting cache: {res[:120]}")
                _step_cache.delete_cached_steps("browser", "browser", goal)
            else:
                # Ran, so never run again here; just do not trust it next time.
                if not _step_cache.ran_clean(res):
                    _step_cache.delete_cached_steps("browser", "browser", goal)
                logger.info(f"[DA] Cached browser task completed: {res}")
                return res
        except Exception as e:
            _reraise_if_user_aborted(e)
            logger.warning(f"[DA] Cached browser steps raised: {e}, deleting cache")
            _step_cache.delete_cached_steps("browser", "browser", goal)

    # ── Planner context injection: tell LLM what page is already loaded ──
    from ..core.fence import render_untrusted_block
    _cache_goal = goal
    _had_elements = False
    _planner_page_loaded = False
    if _from_planner:
        _page_info = await browser_automation.get_planner_page_info()
        if _page_info:
            _goal_domain = _extract_domain(goal)
            _page_domain = _extract_domain(_page_info["url"])
            _domain_match = (
                not _goal_domain
                or not _page_domain
                or _goal_domain == _page_domain
                or _page_domain.endswith("." + _goal_domain)
                or _goal_domain.endswith("." + _page_domain)
            )
            if not _domain_match:
                logger.info(
                    f"[DA] Planner page domain mismatch: "
                    f"page={_page_domain}, goal={_goal_domain} — skipping stale context"
                )
            else:
                _planner_page_loaded = True
                _seen = f"[Current browser: {_page_info['title']} — {_page_info['url']}]"
                goal = f"{render_untrusted_block(_seen, label='page')}\n{goal}"
                logger.info(f"[DA] Injected planner page context: {_page_info['title']} — {_page_info['url']}")
                _elements = await browser_automation.get_interactive_elements()
                if _elements:
                    _el_lines = _format_elements(_elements)
                    goal = (f"{goal}\n[Interactive elements on page (use these selectors for fill/click):]\n"
                            f"{render_untrusted_block(_el_lines, label='elements')}")
                    logger.info(f"[DA] Injected {len(_elements)} interactive element(s) into prompt")
                    _had_elements = True

    # ── URL Recon: web search for target URL before LLM step generation ──
    if not _planner_page_loaded and not _URL_PATTERN.search(_cache_goal):
        _recon_url = await _url_recon(_cache_goal, planner_goal=_planner_goal)
        if _recon_url:
            goal = f"[Target URL: {_recon_url}]\n{goal}"

    # Ask LLM for steps
    from ..core.geolocation import get_cached_region, format_region_hint
    _region_hint = format_region_hint(get_cached_region())
    prompt = _BROWSER_PLAN_PROMPT.format(goal=goal, region_hint=_region_hint)
    _plan_system = "You are a browser automation planner. Return ONLY valid JSON arrays, no other text."
    try:
        response = await _maybe_await(llm_func, prompt, task_type="intent", system_prompt=_plan_system, max_tokens=500)
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.error(f"[DA] Browser LLM plan failed: {e}")
        return "__FALLBACK__"

    steps = _extract_json_array(response)
    if not steps:
        url_match = _URL_PATTERN.search(goal)
        if url_match:
            url = url_match.group(0)
            if not url.startswith('http'): url = 'https://' + url
            if _from_planner:
                logger.info(f"[DA] JSON parse failed, fallback navigate to {url} (planner path)")
                return await browser_automation.run_browser_steps(
                    [{"action": "navigate", "params": {"url": url}}],
                    _from_planner=True,
                )
            return await browser_automation.extract_text(url)
        return "__FALLBACK__"

    # ── Two-pass: navigate first, scan DOM, re-plan remaining steps ────
    # When the LLM planned navigate + interact without real selectors,
    # execute the navigate, scan the live DOM, and re-plan so the LLM
    # picks from real elements instead of guessing.
    _INTERACT_ACTIONS = frozenset({"fill", "click", "select"})
    _needs_two_pass = (
        not _had_elements
        and len(steps) > 1
        and steps[0].get("action") == "navigate"
        and any(s.get("action") in _INTERACT_ACTIONS for s in steps[1:])
    )

    if _needs_two_pass:
        logger.info("[DA] Two-pass: executing navigate first to scan DOM")
        try:
            nav_res = await browser_automation.run_browser_steps(
                [steps[0]], _from_planner=_from_planner
            )
            if nav_res.startswith("Error"):
                return "__FALLBACK__"
            if "VERIFY_FAILED" in nav_res[:600]:
                return nav_res

            _elements = await browser_automation.get_interactive_elements()
            if _elements:
                _el_lines = _format_elements(_elements)
                _pi = await browser_automation.get_planner_page_info()
                _ctx = ""
                if _pi:
                    _seen = f"[Current browser: {_pi['title']} — {_pi['url']}]"
                    _ctx = f"{render_untrusted_block(_seen, label='page')}\n"
                _remaining_goal = (
                    f"{_ctx}{_cache_goal}\n"
                    f"[Interactive elements on page (use these selectors for fill/click):]\n"
                    f"{render_untrusted_block(_el_lines, label='elements')}\n"
                    f"The page is already loaded. Do NOT include a navigate step."
                )
                logger.info(f"[DA] Two-pass: injected {len(_elements)} element(s), re-planning")
                try:
                    _replan_resp = await _maybe_await(
                        llm_func,
                        _BROWSER_PLAN_PROMPT.format(goal=_remaining_goal, region_hint=_region_hint),
                        task_type="intent",
                        system_prompt=_plan_system,
                        max_tokens=500,
                    )
                    _replan_steps = _extract_json_array(_replan_resp)
                    if _replan_steps:
                        _replan_steps = [
                            s for s in _replan_steps if s.get("action") != "navigate"
                        ]
                        if _replan_steps:
                            steps = [steps[0]] + _replan_steps
                            logger.info(f"[DA] Two-pass: re-planned to {len(steps)} total steps")
                except Exception as e:
                    logger.warning(f"[DA] Two-pass re-plan failed, using original steps: {e}")

            remaining = steps[1:]
            if remaining:
                rem_res = await browser_automation.run_browser_steps(
                    remaining, _from_planner=_from_planner
                )
                res = f"{nav_res}\n{rem_res}"
            else:
                res = nav_res

            if res.startswith("Error"):
                return "__FALLBACK__"
            if _step_cache.ran_clean(res):
                try:
                    _step_cache.save_cached_steps("browser", "browser", _cache_goal, steps)
                except Exception as e:
                    logger.debug(f"[DA] Cache save failed (non-fatal): {e}")
            return res
        except Exception as e:
            _reraise_if_user_aborted(e)
            logger.error(f"[DA] Two-pass run failed: {e}")
            return "__FALLBACK__"

    try:
        res = await browser_automation.run_browser_steps(steps, _from_planner=_from_planner)
        if res.startswith("Error"):
            return "__FALLBACK__"
        if _step_cache.ran_clean(res or ""):
            try:
                _step_cache.save_cached_steps("browser", "browser", _cache_goal, steps)
            except Exception as e:
                logger.debug(f"[DA] Cache save failed (non-fatal): {e}")
        return res
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.error(f"[DA] run_browser_steps failed: {e}")
        return "__FALLBACK__"

# KI-39. Window titles arrive quoted, and the planner's own recovery prompt is
# what quotes them: a step that failed verification comes back as
#
#     type "hello world" in the 'hunter2.txt - Notepad' window
#
# The old pattern -- `(?:the\s+)?(\w+)\s*$` -- matched neither the quoted title
# nor the trailing noun, so it reported *no explicit target*. That skipped the
# guard in `_execute_native_task` which exists precisely to refuse the
# active-window fallback when a target was named, and the recovery step typed
# "hello world" into the user's editor.
#
# Two alternatives, quoted first so a title containing spaces is taken whole,
# plus an optional trailing noun because "in the X window" is how both the
# planner and ordinary speech name one.
# `into` and `to` are here because the planner writes them and the first fix
# did not include them. Four consecutive runs of one goal produced four
# phrasings of the same step:
#
#     type "hello world" in notepad                    -> resolved
#     type "hello world" into the Notepad window       -> no target
#     type "hello world" into notepad                  -> no target
#     type "hello world" into the current document     -> names nothing
#
# Only the first reached the guard. The fourth names no window at all and is
# outside what this function can answer -- see `_execute_native_task`, which
# treats "no explicit target" as a reason to be careful rather than as
# permission.
#
# **`to` and `onto` are deliberately absent.** The first draft added every
# preposition that can mean "put this there", on the argument that a list a
# generating model must guess correctly will be wrong again. That argument is
# fine and the conclusion was not: `to` is ordinary English, and
# `add it to the list` immediately resolved to an app called "list", which
# `_resolve_target_window` would Win-key search for. That is the hazard
# `_GENERIC_CATEGORY_WORDS` exists to prevent, arriving through the repair.
# `into` is here because the planner was observed writing it four times in one
# session; the rest are the ones that were already earning their place.
_APP_TARGET_SUFFIX_RE = re.compile(
    r"""\b(?:into|on|in|with|using)\s+(?:the\s+)?
        (?:
            ['"]([^'"]+)['"]                # a quoted window title
          | (\w+)                           # or a bare app name
        )
        (?:\s+(?:window|app|application|tab))?  # "... in the X window"
        \s*$""",
    re.IGNORECASE | re.VERBOSE,
)
_APP_TARGET_STOP_WORDS = frozenset({
    "it", "that", "this", "now", "here", "them", "all", "mode",
    "field", "form", "input", "textbox", "box",
})



def _reraise_if_user_aborted(e: BaseException) -> None:
    """Let a user's abort past a handler that would return `__FALLBACK__`.

    KI-36/KI-39. `"__FALLBACK__"` is not an error string -- it is an
    instruction to escalate to a more expensive tier. So a handler that
    swallows `UserAborted` into it does not merely lose the abort, it
    *re-triggers work*: the vision loop starts, TTS says "Working on it",
    terminal windows are minimized and a vision call is billed, all while the
    user is holding the key that means stop.

    Nine broad handlers in this module return that sentinel. Two were guarded
    by hand -- one on the type-shortcut path after the bug bit there, one on
    the DOM path after it bit again -- and the other seven were not. Copying
    the rule a ninth time is how it stays six-of-nine correct, so it lives here
    once, and `tests/test_router_never_swallows_abort.py` fails on a handler
    that returns the sentinel without calling it.

    `.claude/rules/automation.md`: never swallow `UserAborted` into a string
    error, and a sentinel counts as a string.
    """
    from assistant.core.abort import UserAborted
    if isinstance(e, UserAborted):
        raise e


def _extract_target_app(goal: str) -> tuple[Optional[str], str]:
    """
    Parse `...in/on/with/using <app>` suffix.

    Returns (target_app_lowercase or None, goal_with_suffix_stripped).
    Used by _execute_native_task to honour an explicit target instead of
    silently falling back to the active window — which previously caused
    Ctrl+N to fire inside the user's IDE when they said `type X in notepad`.

    Also rejects generic category words ("browser", "music", "video", …)
    via `_GENERIC_CATEGORY_WORDS`. Without that guard, "play X on browser"
    used to drive `_resolve_target_window("browser")` → Win-key search →
    the `browser-cache` Playwright folder opened in File Explorer.
    """
    m = _APP_TARGET_SUFFIX_RE.search(goal)
    if not m:
        return None, goal
    # Group 1 is the quoted form, group 2 the bare word; exactly one matches.
    quoted, bare = m.group(1), m.group(2)
    candidate = (quoted or bare).lower().strip()
    if len(candidate) <= 2:
        return None, goal
    # The stop-word and category guards apply to a *bare* word only. Someone
    # who wrote quotes around it named a specific window, and "in the 'Form'
    # window" is a title, not the generic noun `_APP_TARGET_STOP_WORDS` is
    # there to reject.
    if quoted is None and (candidate in _APP_TARGET_STOP_WORDS
                           or candidate in _GENERIC_CATEGORY_WORDS):
        return None, goal
    return candidate, goal[:m.start()].rstrip()


# "open X and ...": the app is named first and the suffix pattern cannot see it
# (KI-39, reopened).
_LEADING_APP_RE = re.compile(
    r"^\s*(?:open|launch)\s+(?:up\s+)?(?:the\s+)?"
    r"(.+?)(?:\s+(?:app|application|window))?"
    r"(?:\s*,\s*(?:and\s+)?(?:then\s+)?|\s+and\s+(?:then\s+)?|\s+then\s+)"
    r"(\S.*)$",
    re.IGNORECASE | re.DOTALL,
)
# A phrase holding one of these names something inside an app, or no app at all.
_NOT_AN_APP_WORDS = frozenset({
    "a", "an", "new", "my", "it", "that", "this", "them", "file", "folder",
    "document", "menu", "tab", "dialog", "panel", "page", "link", "button",
})


def _extract_leading_app(goal: str) -> tuple[Optional[str], str]:
    """Parse `open <app> and <rest>`. Returns (app, rest) or (None, goal)."""
    m = _LEADING_APP_RE.match(goal)
    if not m:
        return None, goal
    candidate = m.group(1).strip(_WORD_PUNCT).lower()
    words = candidate.split()
    if (len(candidate) <= 2 or len(words) > 3 or "." in candidate
            or candidate in _GENERIC_CATEGORY_WORDS
            or any(w in _NOT_AN_APP_WORDS for w in words)):
        return None, goal
    return candidate, m.group(2).strip()


# "in <app> …": the app is named before what to do in it. Only "in", since "on"
# as often names a website.
_APP_FIRST_RE = re.compile(
    r"^\s*(?:please\s+)?in\s+(?:(?:the|my)\s+)?(\S.*)$", re.IGNORECASE | re.DOTALL)


def _app_named_first(goal: str) -> tuple[Optional[str], str]:
    """Parse `in <app> <rest>`. Returns (app, rest) or (None, goal).

    Only a name the app table knows: "in the search box type hello" names part
    of a page."""
    from ..core.known_apps import resolve_app
    m = _APP_FIRST_RE.match(goal)
    words = m.group(1).split() if m else []
    for count in (3, 2, 1):            # the longest name first
        if len(words) > count:
            name = " ".join(words[:count]).strip(_WORD_PUNCT).lower()
            if resolve_app(name):
                return name, " ".join(words[count:])
    return None, goal


def _other_names(app: str) -> "list[str]":
    """The other names the app table knows `app` by. Whole words only when
    matched: a short canonical name sits inside unrelated titles."""
    from ..core.known_apps import KNOWN_APPS, resolve_app
    found = resolve_app(app)
    if not found:
        return []
    canonical = found[0]
    return [n for n in KNOWN_APPS[canonical].aliases if n != app]


async def _resolve_target_window(target_app: str) -> Optional[str]:
    """Find or open `target_app`; return its window title or None.

    Order: existing open window → app_automation.open_app → re-check
    open windows. Never falls back to the active window — callers must
    decide what to do when the target genuinely cannot be reached.
    """
    from ..io import screen
    from . import native as app_automation

    needle = target_app.lower()
    # A window carries an app's full name, whichever of its names was said.
    others = _other_names(needle)

    def _matches(title: str) -> bool:
        # The app's own part of the title, as `_detect_running_app` reads it:
        # an editor holding a file of the same name is not the app. A needle
        # that is itself a full title is compared with the full title.
        hay = title.lower()
        if " - " not in needle:
            hay = hay.rsplit(" - ", 1)[-1]
        return needle in hay or any(
            re.search(r"\b" + re.escape(name) + r"\b", hay) for name in others)

    try:
        for w in screen.get_open_windows():
            if _matches(w):
                logger.info(f"[DA] Target app '{target_app}' already running: '{w}'")
                return w
    except Exception:
        pass

    logger.info(f"[DA] Target app '{target_app}' not running — opening it")
    try:
        open_res = await app_automation.open_app(target_app)
        logger.info(f"[DA] open_app result: {open_res}")
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.warning(f"[DA] open_app crashed for '{target_app}': {e}")
        return None

    await asyncio.sleep(1.0)
    try:
        for w in screen.get_open_windows():
            if _matches(w):
                logger.info(f"[DA] Target app '{target_app}' opened: '{w}'")
                return w
    except Exception:
        pass

    logger.warning(f"[DA] Target app '{target_app}' window did not appear after open")
    return None


def _single_quoted_literal(text: str) -> str | None:
    """The text inside quotes when `text` is exactly one quoted string.

    `'hello'` is one literal. `'hello', and save the file as 'hello3'` begins
    and ends with a quote too, but it is two literals and an instruction between
    them; taking first quote to last typed the whole sentence into the document
    and dropped the save. A quote closes the string only where a word ends
    (`'don't'` keeps its apostrophe); anything after the closing quote means
    this is not a pure literal, and the planner should read the goal.
    """
    if len(text) < 2 or text[0] not in "\"'":
        return None
    quote = text[0]
    for i in range(1, len(text)):
        if text[i] != quote:
            continue
        if i + 1 == len(text):
            return text[1:i]
        if not text[i + 1].isalnum():
            return None
    return None


_OPEN_REQUEST_RE = re.compile(r'^(?:open|launch|start|run)\s+(.+?)[.!?\s]*$',
                              re.IGNORECASE)
# Anything that says there is more to do once the app is open.
_MORE_TO_DO_RE = re.compile(r'[,;]|\b(?:and|then|click|type|press|enter|write|search)\b',
                            re.IGNORECASE)


def _app_to_open(goal: str) -> Optional[str]:
    """The app a goal asks to open, when opening it is the whole goal."""
    match = _OPEN_REQUEST_RE.match(goal.strip())
    if not match or _MORE_TO_DO_RE.search(match.group(1)):
        return None
    name = re.sub(r'^(?:the|a|an|my)\s+', '', match.group(1), flags=re.IGNORECASE)
    return re.sub(r'\s+(?:app|application|program)$', '', name,
                  flags=re.IGNORECASE)


async def _execute_native_task(goal: str, llm_func) -> str:
    from . import foreground
    from . import native as app_automation
    from . import verification

    async def _verified(action: str, name: str, res: str) -> str:
        """Post-verify a single-step action. Returns the structured
        VERIFY_FAILED|... prefix on confident verification failure so the
        planner / actions layer parses it the same way as run_app_steps."""
        if res == foreground.FOCUS_ERROR:
            return (f"VERIFY_FAILED|step=1|tier=post_verify|"
                    f"obs={foreground.FOCUS_FAILED_WORDS}\n{res}")
        try:
            vr = await verification.post_verify(
                {"type": "app", "action": action, "params": {"name": name}},
            )
        except Exception as e:
            logger.warning(f"[DA] verification crashed: {e}")
            return res
        if vr.tier == "ambiguous" and getattr(config, "VERIFY_VISION_FALLBACK", True):
            try:
                vr = await verification.vision_verify(
                    {"type": "app", "action": action, "params": {"name": name}}, vr,
                )
            except Exception as e:
                logger.warning(f"[DA] vision verification crashed: {e}")
        # `not vr.ok and not vr.skipped` used to mean this, back when `ok` was
        # True for success, ambiguity and skip alike -- the `not skipped` half
        # was redundant and the ambiguous case fell through as success.
        if (vr.outcome is Outcome.FAILED
                and vr.confidence >= getattr(config, "VERIFY_MIN_CONFIDENCE", 0.5)):
            logger.warning(f"[DA] verify_failed (single-step {action}): {vr.observation}")
            return f"VERIFY_FAILED|step=1|tier={vr.tier}|obs={vr.observation}\n{res}"
        return res

    # Simple shortcut — but focus existing window instead of launching a new instance
    app_name = _app_to_open(goal)
    if app_name:
        running_window = _detect_running_app(f"open {app_name}")
        if running_window:
            logger.info(f"[DA] App already running: '{running_window}', focusing instead of opening")
            res = await app_automation.focus_window(running_window)
            if "Error" not in res and "not found" not in res.lower():
                return await _verified("focus", running_window, res)
            logger.info(f"[DA] Focus failed ({res}), falling through to open_app")
        res = await app_automation.open_app(app_name)
        return await _verified("open", app_name, res)

    # Honour explicit target from "...in/on/with/using <app>" suffix BEFORE
    # the active-window fallback. Without this, "type X in notepad" with
    # Notepad closed used to fall back to whatever was foreground (the user's
    # IDE), focus it, fire Ctrl+N (new tab in IDE), and type into the IDE.
    target_app, goal_for_planner = _app_named_first(goal)
    if not target_app:
        target_app, goal_for_planner = _extract_target_app(goal)
    if not target_app:
        target_app, goal_for_planner = _extract_leading_app(goal)
    running_window: Optional[str] = None
    if target_app:
        logger.info(f"[DA] Target app from goal: '{target_app}', stripped goal: '{goal_for_planner}'")
        running_window = await _resolve_target_window(target_app)
        if not running_window:
            logger.warning(
                f"[DA] Target '{target_app}' could not be opened/located — "
                f"refusing active-window fallback to avoid hijacking the foreground app"
            )
            return "__FALLBACK__"

    # Gather available elements if the app is already open
    if not running_window:
        running_window = _detect_running_app(goal_for_planner)

    # Fallback: if no keyword match, wait briefly for dialogs to render
    # (e.g., planner step just clicked Save As menu → dialog is still appearing)
    # then use the active (foreground) window. Generic — works for any dialog.
    # Skipped when an explicit target was specified — that path already
    # decided above and bailed if it couldn't resolve the target.
    if not running_window:
        await asyncio.sleep(0.5)
        running_window = _detect_running_app(goal_for_planner)
    if not running_window:
        try:
            from ..io import screen
            active = screen.get_active_window()
            if active and active.strip():
                running_window = active
                logger.info(f"[DA] Fallback: using active window '{active}' (no keyword match)")
        except Exception:
            pass

    available_elements = ""
    pre_steps = []  # Steps to execute in code BEFORE the LLM plan
    if running_window:
        logger.info(f"[DA] Detected running window: '{running_window}'")

        # Code-level: always focus the window first (don't trust LLM to do it)
        pre_steps.append({"action": "focus", "params": {"name": running_window}})

        # Code-level: open new tab/document if existing content detected.
        # ONLY for type/write goals — not for click/save/navigate goals.
        # Without this guard, ctrl+n fires on "click File menu" and kills
        # the tab the user was working in.
        _is_typing_goal = re.search(r'\b(type|write|enter|input|paste)\b', goal_for_planner, re.IGNORECASE)
        if _is_typing_goal:
            new_tab_key = _detect_new_tab_key(running_window, goal_for_planner)
            if new_tab_key:
                pre_steps.append({"action": "press_key", "params": {"key": new_tab_key}})
                pre_steps.append({"action": "wait", "params": {"seconds": 1}})
                logger.info(f"[DA] Pre-step: new tab/document via {new_tab_key}")

        elements_dump = await app_automation.list_elements(running_window)
        if elements_dump and "Error" not in elements_dump and "Could not find" not in elements_dump:
            logger.debug(f"[DA] Available elements for '{running_window}':\n{elements_dump}")
        else:
            logger.info(f"[DA] No usable elements for '{running_window}' (got: {elements_dump[:120] if elements_dump else 'None'})")
            elements_dump = ""
        available_elements = _running_window_context(running_window, elements_dump)
    else:
        logger.info(f"[DA] No running window detected for goal: '{goal_for_planner}'")

    # Type-shortcut: "type/write/enter/input/paste X" where X is unambiguous
    # literal text. Skips the LLM step planner — for long prose the planner
    # would have to JSON-encode the entire paragraph in its output, which
    # truncates and fails after ~90s.
    #
    # Three triggers (only one needs to match):
    #   1. Quoted: `type 'foo'` or `type "foo"` → strip quotes, type the rest.
    #   2. Long blob: > _LONG_TEXT_THRESHOLD chars or contains a newline →
    #      almost certainly a paste-style command, not an instruction.
    #   3. Otherwise FALL THROUGH to LLM. Skips ambiguous goals like
    #      "type my email in the form" (instruction, not literal text) where
    #      the LLM with element context can plan a click+fill correctly.
    _pure_type_match = re.match(
        r'^(?:type|write|enter|input|paste)\s+(.+)$',
        goal_for_planner, re.IGNORECASE | re.DOTALL,
    )
    _LONG_TEXT_THRESHOLD = 80
    if running_window and _pure_type_match:
        text_to_type = _pure_type_match.group(1).strip()
        is_quoted = _single_quoted_literal(text_to_type) is not None
        is_long_blob = len(text_to_type) > _LONG_TEXT_THRESHOLD or "\n" in text_to_type

        if is_quoted or is_long_blob:
            if is_quoted:
                text_to_type = _single_quoted_literal(text_to_type)
            logger.info(
                f"[DA] Type-shortcut: bypassing LLM, typing {len(text_to_type)} chars "
                f"into '{running_window}' (reason={'quoted' if is_quoted else 'long_blob'})"
            )
            steps = pre_steps + [{"action": "type", "params": {"text": text_to_type, "window": running_window}}]
            try:
                res = await app_automation.run_app_steps(steps)
                if isinstance(res, str) and res.startswith("Error"):
                    logger.warning(f"[DA] run_app_steps returned error: {res}")
                    return "__FALLBACK__"
                logger.info(f"[DA] Type-shortcut completed: {res[:120]}")
                return res
            except Exception as e:
                _reraise_if_user_aborted(e)
                logger.error(f"[DA] Type-shortcut failed: {e}")
                return "__FALLBACK__"
        else:
            logger.info(
                f"[DA] Type-shortcut skipped (text looks like an instruction, not literal: "
                f"{text_to_type[:60]!r}); falling through to LLM planner"
            )

    # ── Cache check: try cached steps before calling LLM planner ──────
    from . import step_cache as _step_cache
    _cache_app = target_app or (running_window or "").split(" - ")[0].strip().lower() or "unknown"
    _cached_steps = _step_cache.load_cached_steps("native", _cache_app, goal_for_planner)
    if _cached_steps is not None:
        logger.info(f"[DA] Cache HIT for native/{_cache_app}: {len(_cached_steps)} steps")
        _replay_steps = (pre_steps + _cached_steps) if pre_steps else _cached_steps
        try:
            res = await app_automation.run_app_steps(_replay_steps)
            _res_str = str(res) if res else ""
            if _res_str.startswith("Error") or "VERIFY_FAILED" in _res_str[:600]:
                logger.warning(f"[DA] Cached steps failed, deleting cache: {_res_str[:120]}")
                _step_cache.delete_cached_steps("native", _cache_app, goal_for_planner)
                # Fall through to LLM planner below
            else:
                if not _step_cache.ran_clean(_res_str):
                    _step_cache.delete_cached_steps("native", _cache_app, goal_for_planner)
                logger.info(f"[DA] Cached native task completed: {res}")
                return res
        except Exception as e:
            _reraise_if_user_aborted(e)
            logger.warning(f"[DA] Cached steps raised: {e}, deleting cache entry")
            _step_cache.delete_cached_steps("native", _cache_app, goal_for_planner)
            # Fall through to LLM planner below

    # Ask LLM for steps — use neutral system prompt to avoid personality leaking into JSON
    prompt = _APP_PLAN_PROMPT.format(goal=goal_for_planner, available_elements=available_elements)
    _plan_system = "You are a desktop automation planner. Return ONLY valid JSON arrays, no other text."
    try:
        response = await _maybe_await(llm_func, prompt, task_type="intent", system_prompt=_plan_system, max_tokens=500)
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.error(f"[DA] App LLM plan failed: {e}")
        return "__FALLBACK__"

    steps = _extract_json_array(response)
    if not steps:
        logger.warning(f"[DA] LLM returned no valid steps. Raw response: {response[:300] if response else 'None'}")
        return "__FALLBACK__"
    logger.info(f"[DA] LLM planned {len(steps)} steps: {steps}")

    # --- Deterministic step-plan fixes (like code_executor's deterministic fixes) ---
    # Applied BEFORE execution to compensate for common LLM planning errors.

    # Fix A: Strip get_text steps from pure type/write/search tasks — LLM often adds
    # get_text with hallucinated selectors, causing 60s+ tree walks for no reason.
    # Type/write tasks just enter text; search tasks fire a query and don't read back
    # the result. In both cases the optimistic read-back step is pure timeout cost.
    _TYPE_WORDS = {"type", "write", "enter", "input", "paste", "search"}
    _RESULT_WORDS = {"calculate", "compute", "result", "read", "get", "show", "what", "check", "display"}
    goal_words_set = set(goal_for_planner.lower().split())
    if goal_words_set & _TYPE_WORDS and not goal_words_set & _RESULT_WORDS:
        before = len(steps)
        steps = [s for s in steps if s.get("action") != "get_text"]
        if len(steps) < before:
            logger.info(f"[DA] Stripped {before - len(steps)} get_text steps from type/search task")

    # Fix B: Sanitize LLM steps — strip redundant open/focus, conflicting press_key
    steps = _sanitize_steps(steps, has_pre_steps=bool(pre_steps))

    # Fix C: Pin window params to the real focused window (KI-6) — see _pin_step_windows.
    _rewrote = _pin_step_windows(steps, running_window)
    if _rewrote:
        logger.info(f"[DA] Pinned {_rewrote} step window param(s) to '{running_window}'")

    # Prepend code-level steps (focus, new tab) before LLM steps
    if pre_steps:
        steps = pre_steps + steps
        logger.info(f"[DA] Total steps after prepend: {len(steps)}")

    try:
        res = await app_automation.run_app_steps(steps)
        if isinstance(res, str) and res.startswith("Error"):
            logger.warning(f"[DA] run_app_steps returned error: {res}")
            return "__FALLBACK__"
        logger.info(f"[DA] Native task completed: {res}")
        _res_str = res if isinstance(res, str) else ""
        _llm_steps = steps[len(pre_steps):] if pre_steps else steps
        if _llm_steps and _step_cache.ran_clean(_res_str):
            _cacheable = [
                {"action": s["action"], "params": {k: v for k, v in s.get("params", {}).items() if k != "window"}}
                for s in _llm_steps
            ]
            try:
                _step_cache.save_cached_steps("native", _cache_app, goal_for_planner, _cacheable)
            except Exception as e:
                logger.debug(f"[DA] Cache save failed (non-fatal): {e}")
        return res
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.error(f"[DA] run_app_steps failed: {e}")
        return "__FALLBACK__"

def _pin_step_windows(steps: list, running_window: str | None) -> int:
    """Force every interaction step's ``window`` param to the real focused window.

    The LLM step-planner frequently hallucinates a different window title (e.g.
    the web-player title for a desktop app), which then fails the focus-drift
    pre-check (KI-6). When the actual window is known from process/active-window
    detection, override deterministically instead of trusting the advisory prompt
    hint. Generic: no app names, the value is whatever was detected at runtime.

    Mutates ``steps`` in place. Returns the number of window params rewritten.
    """
    if not running_window:
        return 0
    rewrote = 0
    for s in steps:
        params = s.get("params") or {}
        if s.get("action") in ("click", "type", "get_text") and params.get("window") \
                and params["window"] != running_window:
            params["window"] = running_window
            rewrote += 1
    return rewrote


def _sanitize_steps(steps: list, has_pre_steps: bool = False) -> list:
    """
    Deterministic cleanup of LLM-generated step plans.
    Same philosophy as code_executor's deterministic fixes:
    catch common LLM planning errors BEFORE execution, zero API calls.

    Fixes applied:
      1. Strip redundant open/focus when pre-steps already handled window management
      2. Strip press_key that duplicates the terminator in a preceding type step
         (e.g., type "76*23=" followed by press_key enter → enter re-evaluates)
      3. Convert type steps that are keyboard shortcuts to press_key
         (LLM types "ctrl+s" as text instead of pressing the key combo)
      4. After press_key with modifier (ctrl/alt/shift), strip window from next type
         steps and inject wait if missing. Keyboard shortcuts open dialogs — typing
         should go to the dialog, not re-focus the original window.
    """
    if not steps:
        return steps

    _SHORTCUT_RE = re.compile(
        r'^(ctrl|alt|shift|win|cmd)[\+\s]',
        re.IGNORECASE,
    )
    _SINGLE_KEYS = frozenset({
        "enter", "return", "escape", "esc", "tab",
        "delete", "backspace", "space", "home", "end",
        "pageup", "pagedown", "f1", "f2", "f3", "f4",
        "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    })
    _MODIFIER_RE = re.compile(r'(ctrl|alt|shift|win|cmd)', re.IGNORECASE)

    # Fix 4 state: track when a modifier shortcut was pressed (dialog likely opened)
    after_modifier_press = False

    cleaned = []
    for step in steps:
        action = step.get("action", "")
        params = step.get("params", {})

        # Fix 1: Strip open/focus — pre-steps already focused the window
        if has_pre_steps and action in ("open", "focus"):
            logger.info(f"[DA] Sanitize: stripped redundant '{action}' (pre-steps handled)")
            continue

        # Fix 2: Strip press_key that duplicates end of preceding type text
        if action == "press_key" and cleaned:
            prev = cleaned[-1]
            if prev.get("action") == "type":
                prev_text = prev.get("params", {}).get("text", "")
                key = params.get("key", "").lower()
                if key in ("enter", "return") and prev_text.rstrip().endswith(("=", "\n", "\r")):
                    logger.info(f"[DA] Sanitize: stripped redundant press_key '{key}' "
                                f"(type already ends with '{prev_text.rstrip()[-1]}')")
                    continue

        # Fix 3: Convert type "ctrl+s" / type "Enter" → press_key
        # 8b LLM confuses text input with keyboard shortcuts ~30% of the time
        if action == "type":
            text = params.get("text", "")
            if _SHORTCUT_RE.match(text):
                key = text.lower().replace(" ", "+")
                step = {"action": "press_key", "params": {"key": key}}
                action = "press_key"  # update for Fix 4 tracking
                logger.info(f"[DA] Sanitize: converted type '{text}' to press_key '{key}'")
            elif text.lower().strip() in _SINGLE_KEYS:
                key = text.lower().strip()
                step = {"action": "press_key", "params": {"key": key}}
                action = "press_key"
                logger.info(f"[DA] Sanitize: converted type '{text}' to press_key '{key}'")

        # Fix 4: Track modifier shortcuts → strip window from next type steps
        # Keyboard shortcuts with modifiers (ctrl+s, ctrl+shift+s, alt+f4, etc.)
        # often open dialogs. The next type step should go to the dialog, not
        # re-focus the original window (which switches away from the dialog).
        if action == "press_key":
            key = step.get("params", {}).get("key", "")
            after_modifier_press = bool(_MODIFIER_RE.search(key))
        elif action in ("focus", "open", "click"):
            # Explicit targeting resets dialog mode
            after_modifier_press = False
        elif action == "type" and after_modifier_press:
            # Inject wait if not present — give the dialog time to open
            if cleaned and cleaned[-1].get("action") not in ("wait",):
                cleaned.append({"action": "wait", "params": {"seconds": 0.5}})
                logger.info("[DA] Sanitize: injected wait after modifier shortcut for dialog")
            # Strip window param so run_app_steps won't re-focus original window
            if params.get("window"):
                new_params = {k: v for k, v in params.items() if k != "window"}
                step = {"action": "type", "params": new_params}
                logger.info(f"[DA] Sanitize: stripped window from type (dialog mode after modifier shortcut)")

        cleaned.append(step)

    return cleaned


async def _execute_dom_task(
    goal: str,
    foreground_window_title: Optional[str] = None,
) -> str:
    """
    Dispatch entry for the DOM-aware browser path.

    Steps:
      1. Resolve a browser to drive (`handle.get_browser_handle`).
      2. Run the perceive→plan→execute orchestrator.
      3. Format the DomTaskResult into a TTS-friendly reply.

    There used to be a step between 1 and 2: pick the user's active tab out of
    the attached contexts, preferring the one whose <title> matched the OS-level
    foreground window, because Playwright's `pages` ordering does not follow
    focus. The extension makes that step disappear rather than solve it — every
    `page.*` verb resolves to the active tab of the current window unless told
    otherwise, and the browser is the authority on which tab that is.
    `foreground_window_title` is therefore accepted and unused, kept only so the
    call sites do not have to change.

    Returns the spoken-style result string, or "__FALLBACK__" when no browser is
    connected or the orchestrator cannot proceed — the caller routes that to the
    vision loop.
    """
    try:
        from .browser import (
            dom_orchestrator as browser_dom_orchestrator,
            handle as browser_handle,
        )
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.warning(f"[DA] DOM-mode imports failed: {e}")
        return "__FALLBACK__"

    # 1. Resolve a browser.
    try:
        handle = await browser_handle.get_browser_handle(prefer_drover=True)
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.warning(f"[DA] DOM-mode resolve raised: {type(e).__name__}: {e}")
        return "__FALLBACK__"

    if handle.kind != "drover":
        # The router said "dom" but no extension is connected. Most likely a
        # race: the snapshot said connected and the browser closed in between.
        logger.info(
            f"[DA] DOM-mode requested but the driver is kind={handle.kind!r} "
            f"— falling back to vision-loop"
        )
        return "__FALLBACK__"

    target_page = handle.page

    # 3. Run the orchestrator
    try:
        try:
            page_url = target_page.url
        except Exception:
            page_url = "(unreadable)"
        logger.info(f"[DA] DOM-mode running on page: {page_url!r}")
        if _FORM_INTENT_RE.search(goal):
            result = await browser_dom_orchestrator.run_dom_form_fill(goal, target_page)
        else:
            result = await browser_dom_orchestrator.run_dom_task(goal, target_page)
    except Exception as e:
        _reraise_if_user_aborted(e)
        logger.error(f"[DA] DOM-mode orchestrator crashed: {type(e).__name__}: {e}")
        return "__FALLBACK__"

    # 4. Format the result for the TTS reply
    if result.success:
        msg = result.final_summary or "Done."
        logger.info(
            f"[DA] DOM-mode SUCCESS: {result.reason} loops={result.loops_used} "
            f"summary={msg!r}"
        )
        return msg
    # Failure modes carry their own final_summary (max_loops, planner_failed,
    # loop_failure_at_max, perceive_failed, empty_tree).
    logger.warning(
        f"[DA] DOM-mode FAILED: {result.reason} loops={result.loops_used} "
        f"summary={result.final_summary!r}"
    )
    # Return the summary as a non-fallback result — the user gets honest
    # feedback ("could not complete within 5 steps") rather than silent
    # vision-loop retry. If the caller wants vision fallback for specific
    # failure modes, it can match on the reason via the result.
    if result.reason in ("perceive_failed", "empty_tree"):
        # These two failure modes mean DOM-mode never had a usable foundation
        # — vision-loop is the right fallback. Other failures already burned
        # planner/executor cycles; another vision pass would be slower and
        # wouldn't recover the time already spent.
        return "__FALLBACK__"
    return result.final_summary or "I wasn't able to complete that fully."


# `_pick_active_page` stood here. It sifted the CDP-attached contexts for the
# tab the user was actually looking at, matching the OS-level foreground window
# title against each page's <title> because Playwright's `pages` ordering does
# not follow focus. The extension driver does not need it: every page verb
# resolves to the active tab of the current window, and the browser is the
# authority on which that is. Deleted rather than kept for the bundled path --
# a bundled browser has exactly one page, which TENKA opened.

async def execute_automation(goal: str, llm_func, tts_func=None, bridge_func=None) -> str:
    backend, meta = detect_backend(goal)
    extras = {k: v for k, v in meta.items() if k != "reason"}
    extras_str = (" " + " ".join(f"{k}={v!r}" for k, v in extras.items())) if extras else ""
    logger.info(f"[DA] Routing goal '{goal}': backend={backend}, reason={meta.get('reason')}{extras_str}")

    if backend == "browser":
        res = await _execute_browser_task(goal, llm_func)
        if res == "__FALLBACK__":
            return "__FALLBACK__"
        return res
    elif backend == "native":
        res = await _execute_native_task(goal, llm_func)
        if res == "__FALLBACK__":
            return "__FALLBACK__"
        return res
    elif backend == "dom":
        # DOM-aware path via the extension driver + DOM planner orchestrator.
        # On any infrastructure failure (no CDP, no usable page, perceive
        # crash) we return "__FALLBACK__" and the caller routes to vision-loop.
        # Passes the OS-level foreground window title so the page picker can
        # match the right CDP tab in multi-tab Chrome windows.
        res = await _execute_dom_task(
            goal,
            foreground_window_title=meta.get("app"),
        )
        if res == "__FALLBACK__":
            return "__FALLBACK__"
        return res

    return "__FALLBACK__"

async def teach_routing(app_name: str, backend: str) -> str:
    """
    Store a user's routing preference for an app.
    backend: "browser" or "native" or "vision"
    """
    try:
        from .. import preferences
        # `source` and `reason` are required and were both missing, so this
        # raised TypeError on every call, the bare `except` swallowed it, and
        # the user was told "I couldn't save that" -- the one path where they
        # explicitly teach a routing preference never once worked. Found while
        # adding provenance to the read side, which is what made it matter:
        # `_check_routing_preference` now admits a user-stated preference at
        # the lower bar, and this is the writer that produces one.
        #
        # "correction" rather than "user" so it lands in the same class the
        # correction detector uses -- both are the user saying "no, do it this
        # way", and `USER_STATED_SOURCES` carries both.
        preferences.set_preference(
            key=f"automation_{app_name.lower().strip()}",
            value=backend,
            category="automation_routing",
            confidence=0.85,
            source="correction",
            reason=f"user asked for {backend} automation for {app_name}",
        )
        return f"Got it, I'll use {backend} automation for {app_name} from now on."
    except Exception as e:
        logger.error(f"[DA] Failed to save routing preference: {e}")
        return f"Noted, but I couldn't save that preference: {e}"