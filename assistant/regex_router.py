"""
regex_router.py — Zero-LLM pre-routing for common commands.

Sits between shortcut matching and the intent classifier.
Returns IntentResult on match, None to fall through to LLM.
Covers ~40-50% of daily commands with zero API cost.
"""

import re
from . import config
from .core.known_apps import resolve_app
from .intent import IntentResult

# ─── Phrase Sets ─────────────────────────────────────────────────────────────

_TIME_PHRASES = frozenset({
    "what time is it", "what's the time", "whats the time",
    "what is the time", "tell me the time", "current time",
    "what time", "time please", "time",
})

_SCREEN_PHRASES = frozenset({
    "take a screenshot", "screenshot", "what's on my screen",
    "whats on my screen", "what is on my screen", "whats on screen",
    "read my screen", "look at my screen", "screen capture",
    "capture screen", "what do you see on my screen",
})

# "translate this", "summarize the selected text": about the highlighted text.
# The whole utterance must be that, and only verbs that need words to work on:
# a fast path gets no second opinion. "that" is left to the classifier, since it
# usually means her last answer.
_SELECTION_WHAT = (
    r"(?:(?P<named>(?:(?:this|that|the|my)\s+)?(?:selected|highlighted)"
    r"(?:\s+(?:text|part|paragraph|line|word|sentence|code|error|message))?"
    r"|(?:the\s+|my\s+)?selection)"
    r"|this(?:\s+(?:text|part|paragraph|line|word|sentence|code|error|message))?)")
_SELECTION_RE = re.compile(
    r"^(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?(?:"
    r"(?:translate|summari[sz]e|explain|define|rewrite|proofread|rephrase|shorten|simplify)"
    r"\s+" + _SELECTION_WHAT +
    r"(?:\s+(?:to|into|in)\s+[a-z]+(?:\s+[a-z]+)?)?"
    r"|what\s+does\s+" + _SELECTION_WHAT.replace("<named>", "<named2>") + r"\s+mean"
    r"|read\s+(?:me\s+)?(?P<named3>(?:(?:this|that|the|my)\s+)?(?:selected\s+text|highlighted\s+text|selection))"
    r")(?:\s+(?:for\s+me|please))*$", re.IGNORECASE)


_HIDE_PHRASES = frozenset({
    "hide", "hide yourself", "go away", "disappear",
    "hide for now", "minimize yourself", "hide please",
})

_SHOW_PHRASES = frozenset({
    "come back", "show yourself", "reappear", "come here",
    "show up", "unhide", "appear", "show avatar",
})

_SHUTDOWN_PHRASES = frozenset({
    "shut down", "shutdown", "exit", "quit",
    "exit program", "quit program", "close program",
    "stop the assistant", "stop assistant",
    "turn off", "turn yourself off",
    "close the assistant", "close assistant",
})

# Bare phrases only, on purpose: "restart the computer" and "restart <app>"
# are not in this set, so they still reach the classifier (machine / app).
_RESTART_PHRASES = frozenset({
    "restart", "restart yourself", "restart tenka", "restart the assistant",
    "restart assistant", "reboot yourself", "reboot tenka",
})

# Words that block "open/launch/start {X}" → computer_task.
# These indicate file/link/navigation contexts or intent keywords
# that have their own dedicated handlers.
_NON_APP_WORDS = frozenset({
    "file", "document", "folder", "link", "url",
    "page", "website", "site",
    "recording", "record",
    # Media verbs — "start playing X" / "start streaming X" must fall through
    # to the LLM (code_executor / browser routing), not be treated as an app
    # launch. "open music" is still fine (music isn't a media verb here).
    "playing", "streaming", "watching", "listening",
})

# ─── Compiled Patterns ───────────────────────────────────────────────────────

# URL: starts with http(s)://, www., or word.tld
_URL_RE = re.compile(
    r"^(?:https?://\S+|www\.\S+|\w[\w\-]*\.(?:com|org|net|io|dev|gov|edu|in|uk)(?:/\S*)?)$",
    re.I,
)

# "go to / visit / navigate to / browse to {url}"
_GOTO_RE = re.compile(
    r"^(?:go\s+to|visit|navigate\s+to|browse\s+to)\s+(.+)$",
    re.I,
)

# Compound action after a navigation target — "and search for X", "then click Y"
# means multi-step task, not a simple URL open.
_COMPOUND_ACTION_RE = re.compile(
    r"\b(?:and|then)\s+(?:search|click|type|fill|find|select|submit|enter"
    r"|download|upload|sign|log|navigate|scroll|read|extract|copy|write)\b",
    re.I,
)

# "open / launch / start {app}"
_OPEN_APP_RE = re.compile(r"^(?:open|launch|start)\s+(.+)$", re.I)

# A name with an extension ("notes.txt") is a file, not an app. The extension
# needs a letter, so a version number ("1.5") does not count.
_FILE_NAME_RE = re.compile(r"[\w\-]\.(?=\d{0,4}[a-z])[a-z0-9]{1,5}(?!\w)", re.I)

# Music transport controls (no argument needed).
# Note: there is intentionally no "play {X}" regex shortcut. "play" is too
# ambiguous to deterministically route here — "play X on browser" or
# "play X on youtube" needed the LLM + intent.Guard 3 (browser post-correction)
# to land on the right backend. Let the LLM classify; INTENT_SYSTEM_PROMPT
# Rule 1 already pins music/media to code_executor.
_MUSIC_CTRL_RE = re.compile(
    r"^(?:pause|resume|unpause"
    r"|next\s*(?:song|track)?"
    r"|previous\s*(?:song|track)?|prev\s*(?:song|track)?"
    r"|skip\s*(?:song|track)?"
    r"|stop\s+(?:the\s+)?(?:music|song|playback)"
    r"|volume\s+(?:up|down)"
    r"|turn\s+(?:it\s+)?(?:up|down))$",
    re.I,
)

# ─── Key commands ────────────────────────────────────────────────────────────
# One standard keystroke, said plainly. These are Windows and browser
# conventions, the same in every app. Whole utterance only: anything more
# ("and click login", "in the settings window") is left to the planner.

_PAGE_TAIL = r"(?:\s+(?:a\s+(?:bit|little)|(?:on\s+)?(?:this|the)\s+page))?"
_OF_PAGE = r"(?:\s+of\s+(?:this|the)\s+page)?"
_KEY_PHRASES: "tuple[tuple[str, str], ...]" = (
    (r"(?:scroll(?:\s+the\s+page)?\s+down|page\s+down)" + _PAGE_TAIL, "pagedown"),
    (r"(?:scroll(?:\s+the\s+page)?\s+up|page\s+up)" + _PAGE_TAIL, "pageup"),
    (r"(?:scroll|go)\s+(?:to\s+)?(?:the\s+)?top" + _OF_PAGE, "ctrl+home"),
    (r"(?:scroll|go)\s+(?:to\s+)?(?:the\s+)?bottom" + _OF_PAGE, "ctrl+end"),
    (r"(?:(?:switch|go)\s+to\s+(?:the\s+)?)?next\s+tab", "ctrl+tab"),
    (r"(?:(?:switch|go)\s+to\s+(?:the\s+)?)?previous\s+tab", "ctrl+shift+tab"),
    (r"(?:open\s+)?(?:a\s+)?new\s+tab", "ctrl+t"),
    (r"close\s+(?:(?:this|the|current)\s+)?tab", "ctrl+w"),
    (r"go\s+back(?:\s+a\s+page)?", "alt+left"),
    (r"go\s+forward(?:\s+a\s+page)?", "alt+right"),
    (r"(?:refresh|reload)(?:\s+(?:this|the)\s+page|\s+page)?", "f5"),
    (r"zoom\s+in", "ctrl+="),
    (r"zoom\s+out", "ctrl+-"),
    (r"press\s+(?:the\s+)?enter(?:\s+key)?", "enter"),
    (r"press\s+(?:the\s+)?(?:escape|esc)(?:\s+key)?", "escape"),
    (r"press\s+(?:the\s+)?tab(?:\s+key)?", "tab"),
    (r"press\s+(?:the\s+)?(?:space|spacebar|space\s+bar)(?:\s+key)?", "space"),
)
_KEY_RES = tuple(
    (re.compile(r"^(?:(?:hey\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?)"
                r"(?:" + phrase + r")$", re.I), keys)
    for phrase, keys in _KEY_PHRASES
)


def key_command(text: str) -> "str | None":
    """The keys a plain key phrase means ("next tab" is "ctrl+tab"), else None."""
    t = " ".join((text or "").strip().rstrip(".!?").split())
    t = re.sub(r"\s+please$", "", t, flags=re.I)
    return next((keys for pattern, keys in _KEY_RES if pattern.match(t)), None)


# ─── Transport commands ──────────────────────────────────────────────────────
# "pause this video I am watching" is a Windows media-session call, not a script
# and not a vision loop. This is the one definition of what counts as such a
# command; `pre_route`, the intent post-correction guard and the code-executor
# handler all call `transport_command`, so they cannot disagree.
#
# It claims too little on purpose. A phrase with another object, a conjunction,
# or a bare "stop" (TENKA's abort) returns None and takes the old route. The app
# filter is whatever the user said after "on"; no app is named in this pattern.
_TRANSPORT_DET = r"(?:this|that|the|my|it)"
_TRANSPORT_NOUN = r"(?:video|song|track|music|playback|audio|movie|podcast|stream|episode)"
_TRANSPORT_RE = re.compile(
    r"^(?:(?:hey\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?)"
    r"(?:"
    r"(?P<pause>pause)(?:\s+(?:" + _TRANSPORT_DET + r"\s+" + _TRANSPORT_NOUN + r"|this|that|it|" + _TRANSPORT_NOUN + r"))?"
    r"|(?P<resume>resume|unpause)(?:\s+(?:" + _TRANSPORT_DET + r"\s+" + _TRANSPORT_NOUN + r"|this|that|it|" + _TRANSPORT_NOUN + r"))?"
    r"|(?P<play>play)(?:\s+(?:it|this|that))?"
    r"|(?P<skipto>play)\s+(?:the\s+)?(?P<dir>next|previous|prev)(?:\s+(?:song|track))?"
    r"|(?P<next>next(?:\s+(?:song|track))?|skip(?:\s+(?:" + _TRANSPORT_DET + r"\s+" + _TRANSPORT_NOUN + r"|" + _TRANSPORT_NOUN + r"))?)"
    r"|(?P<prev>(?:previous|prev)(?:\s+(?:song|track))?)"
    r"|(?P<stop>stop)\s+" + _TRANSPORT_DET + r"?\s*" + _TRANSPORT_NOUN +
    r")"
    r"(?:\s+that\s+i\s*(?:am|'m)\s+(?:watching|listening(?:\s+to)?)|\s+i\s*(?:am|'m)\s+(?:watching|listening(?:\s+to)?))?"
    r"(?:\s+(?:on|in|from)\s+(?P<app>[a-z0-9][a-z0-9.+_-]*(?:\s+[a-z0-9.+_-]+)?))?"
    r"(?:\s+please)?$",
    re.I,
)
# "make sure this video is paused": asks for a state, not a press. Windows knows
# whether something is playing, so this needs no screen and no model, and asking
# twice changes nothing. Only media nouns: "the download" is not the player.
_TRANSPORT_ENSURE_RE = re.compile(
    r"^(?:(?:hey\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?)"
    r"(?:make\s+sure|ensure)\s+(?:that\s+)?"
    r"(?:(?:" + _TRANSPORT_DET + r"\s+)?" + _TRANSPORT_NOUN + r"\s+is|(?:it|this|that)\s+is|it's)"
    r"\s+(?P<state>paused|playing)$",
    re.I,
)
_TRANSPORT_CONJ = re.compile(r"\b(and|then|also|after|before|while)\b", re.I)
# Words that make the text after "on/in/from" something other than an app name:
# a determiner, a time or place, or a trailing adverb. Plain English, no brands.
# A phrase like "pause the music in five minutes" or "play it on repeat" is not a
# transport command, and an app named "spotify now" would match no session and
# answer a false "nothing was playing".
_TRANSPORT_APP_REJECT = frozenset({
    "the", "a", "an", "my", "your", "our", "his", "her", "their", "some", "this", "that",
    "these", "those", "now", "again", "too", "me", "you", "us", "quick", "quickly", "real",
    "later", "soon", "today", "tomorrow", "tonight", "repeat", "loop", "shuffle", "back",
    "away", "off", "up", "down", "beginning", "start", "end", "minute", "minutes", "second",
    "seconds", "hour", "hours", "one", "two", "three", "four", "five", "six", "seven",
    "eight", "nine", "ten", "phone", "room",
})
# "pause spotify": a verb and an app word, no preposition. Only for the verbs that
# cannot mean something else ("stop <app>" may mean quit, "play <app>" may mean
# open or start something), and only when the word resolves through KNOWN_APPS at
# runtime: a new app is a data row, never code, and "pause download" or "pause
# timer" stay with the old route.
_TRANSPORT_BARE_RE = re.compile(
    r"^(?:(?:hey\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?)"
    r"(?P<verb>pause|resume|unpause)\s+(?:the\s+)?"
    r"(?P<words>[a-z0-9][a-z0-9.+_-]*(?:\s+[a-z0-9.+_-]+){0,2})$",
    re.I,
)
_TRANSPORT_BARE_TAIL = frozenset({"music", "player", "app", "playback", "media", "audio", "video"})
_TRANSPORT_VERB = {"pause": "pause", "resume": "play", "play": "play", "next": "next",
                   "prev": "previous", "stop": "stop"}


def _bare_app_command(t: str) -> "tuple[str, str] | None":
    m = _TRANSPORT_BARE_RE.match(t)
    if not m:
        return None
    words = m.group("words").lower().split()
    for k in (2, 1):                      # a two-word name first ("<word> <word>")
        if len(words) >= k and set(words[k:]) <= _TRANSPORT_BARE_TAIL \
                and resolve_app(" ".join(words[:k])):
            return ("pause" if m.group("verb").lower() == "pause" else "play"), " ".join(words[:k])
    return None


# "rewind 5 seconds": moving within what is playing. A bare "rewind" or "fast
# forward" means a few seconds; every other verb needs a number and a unit, since
# "go back" and "skip" on their own mean something else.
_SEEK_DEFAULT_SECS = 10
_SEEK_RE = re.compile(
    r"^(?:(?:hey\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?)"
    r"(?P<verb>rewind|fast[\s-]?forward|(?:go|skip|jump|seek)\s+(?:back(?:wards?)?|ahead|forward)"
    r"|skip|forward)"
    r"(?:\s+(?:(?:" + _TRANSPORT_DET + r"\s+)?" + _TRANSPORT_NOUN + r"|this|that|it))?"
    r"(?:\s+(?:by\s+)?(?P<n>\d{1,4})(?:\s*(?P<unit>seconds?|secs?|s|minutes?|mins?|m))?)?"
    r"(?:\s+(?:back|ahead|forward))?"
    r"(?:\s+(?:in|on)\s+(?:" + _TRANSPORT_DET + r"\s+)?" + _TRANSPORT_NOUN + r")?$",
    re.I,
)


def seek_command(text: str) -> "int | None":
    """Seconds to move by, negative for back, else None."""
    t = re.sub(r"\s+", " ", (text or "").strip().rstrip(".!?, ")).strip()
    m = _SEEK_RE.match(re.sub(r"\s+please$", "", t, flags=re.I))
    if not m:
        return None
    verb, number, unit = m.group("verb").lower(), m.group("n"), m.group("unit")
    plain = verb == "rewind" or verb.startswith("fast")
    if not plain and not (number and unit):
        return None
    amount = int(number) if number else _SEEK_DEFAULT_SECS
    if unit and unit.lower().startswith("m"):
        amount *= 60
    return -amount if verb == "rewind" or "back" in verb else amount


def transport_command(text: str) -> "tuple[str, str] | None":
    """`(verb, app)` for a plain transport command, else None.

    `verb` is one of media_control.TRANSPORT_VERBS (kept in sync by a test, not
    an import: this module is below automation/). `app` is the user's own word
    after "on", lower-cased, or "".
    """
    t = re.sub(r"\s+", " ", (text or "").strip().rstrip(".!?, ")).strip()
    t = re.sub(r"\s+please$", "", t, flags=re.I)   # a courtesy word is not an app name
    m = _TRANSPORT_ENSURE_RE.match(t)
    if m:
        return ("pause" if m.group("state").lower() == "paused" else "play"), ""
    m = _TRANSPORT_RE.match(t)
    if not m:
        return _bare_app_command(t)
    app = (m.group("app") or "").lower()
    if app and (_TRANSPORT_CONJ.search(app)
                or any(w in _TRANSPORT_APP_REJECT or w.isdigit() for w in app.split())):
        return None
    if m.group("skipto"):
        return ("previous" if m.group("dir").lower().startswith("prev") else "next"), app
    for group, verb in _TRANSPORT_VERB.items():
        if m.group(group):
            return verb, app
    return None


# Browser extension setup — bidirectional. The verb and the noun can
# appear in either order, separated by up to ~40 chars of intervening words.
# Critical safety net: this fires BEFORE intent classification, so a goal
# like "set up chrome" can never fall through to computer_task → vision loop.
# `set it up` / `set that up` are ordinary English and the old pattern missed
# them: it required "set" and "up" to be adjacent. The optional pronoun is
# bounded to one word so this cannot swallow a whole clause.
_EXT_SETUP_VERBS = (r"set\s*(?:it\s+|that\s+|them\s+)?up|setup|configure|enable"
                   r"|prepare|prep|activate|connect")
# No brand name. The old pattern matched "chrome" and "cdp" because the
# mechanism was Chrome-only; this one drives whatever browser is open, so
# naming one would be both wrong and a THE-rule violation.
_EXT_NOUNS = r"browser\s+extension|extension|drover|browser\s+control"
_EXT_SETUP_RE = re.compile(
    rf"\b(?:{_EXT_SETUP_VERBS})\b[\w\s,'\"-]{{0,40}}\b(?:{_EXT_NOUNS})\b"
    rf"|"
    rf"\b(?:{_EXT_NOUNS})\b[\w\s,'\"-]{{0,40}}\b(?:{_EXT_SETUP_VERBS})\b",
    re.I,
)

# Undo requires an unambiguous noun (not a bare browser name — that
# would catch "remove chrome" meaning uninstall the browser).
_EXT_UNDO_VERBS = r"undo|reverse|unset|revert|restore|deactivate|disconnect"
_EXT_UNDO_NOUNS = r"browser\s+extension|extension|drover|browser\s+control"
_EXT_UNDO_RE = re.compile(
    rf"\b(?:{_EXT_UNDO_VERBS})\b[\w\s,'\"-]{{0,40}}\b(?:{_EXT_UNDO_NOUNS})\b"
    rf"|"
    rf"\b(?:{_EXT_UNDO_NOUNS})\b[\w\s,'\"-]{{0,40}}\b(?:{_EXT_UNDO_VERBS})\b",
    re.I,
)

_EXT_PREVIEW_MARKERS = ("preview", "show me", "what would", "what will", "dry run", "dry-run")

# Recording
_START_REC_RE = re.compile(
    r"^(?:start|begin)\s+(?:a\s+)?recording$", re.I,
)
_STOP_REC_RE = re.compile(
    r"^(?:stop|end|finish)\s+(?:the\s+)?recording$", re.I,
)

# Reminders — knowledge-graph C-Q1: require time anchor OR 'to <verb>' clause to avoid
# false positives on statements like "remind me Aanya works at X" which are
# meant as memory store, not reminders.
_REMINDER_TIME_ANCHOR = (
    r"(?:"
    r"\btoday\b|\btomorrow\b|\btonight\b|"
    r"\bnext\s+(?:week|month|year|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
    r"\bon\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"january|february|march|april|may|june|july|august|september|october|november|december)\b|"
    r"\bat\s+\d|"
    r"\bin\s+\d+\s+(?:minute|hour|day|week|month)|"
    r"\b\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.)\b"
    r")"
)
_REMINDER_RE = re.compile(
    r"^remind(?:\s+me)?\s+"
    rf"(?=.*(?:\bto\s+\w+|{_REMINDER_TIME_ANCHOR}))"
    r"(.+)$",
    re.I,
)
_CANCEL_REMINDER_RE = re.compile(
    r"(?:cancel|stop|delete|remove|clear)\s+(?:(?:the|my|all)\s+)?reminder",
    re.I,
)

# Web search
_SEARCH_RE = re.compile(
    r"^(?:search(?:(?:\s+(?:(?:the\s+)?(?:web|internet)|online))?\s+for)?"
    r"|google|look\s+up|find)\s+(.+)$",
    re.I,
)
# A query pointing back at something said earlier ("more about him") cannot be
# searched as written. This router has no memory of the last topic; the
# classifier is handed it. Over-declining costs one model call.
_BACK_REFERENCE_RE = re.compile(
    r"\b(?:it|its|this|that|these|those|he|him|his|she|her|they|them|their)\b",
    re.I,
)
_FILE_EXT_RE = re.compile(r"\.\w{1,5}(?:\s|$)")
_FILE_KEYWORDS = frozenset({
    "file", "files", "folder", "folders", "directory", "desktop",
    "documents", "downloads", "drive",
    # Bare format nouns: "my tax return pdf" carries no dot, so _FILE_EXT_RE
    # cannot see it. Generic formats only -- never a product name.
    "pdf", "pdfs", "docx", "xlsx", "csv", "png", "jpg", "jpeg", "webp",
    "zip", "txt", "screenshot", "screenshots", "spreadsheet",
})

# Create note (file)
_NOTE_OPENER = (
    r"(?:note\s+(?:that|down)?|write\s+down(?:\s+that)?|"
    r"make\s+a\s+note(?:\s+that)?|create\s+a\s+note)"
)

# The words that introduce a name, and the words that introduce a body. Kept as
# named pieces because both regexes below need them and the *absence* of the
# second one is itself a decision -- see `_NOTE_TITLE_ONLY_RE`.
_NOTE_TITLE_MARK = r"(?:called|titled|named|for)"
_NOTE_BODY_MARK = r"(?:saying|that\s+says|which\s+says|with|containing|about|:)"

# "make a note called groceries saying milk and eggs" -> title + content.
#
# Live test, 2026-08-25: this phrasing hit `_NOTE_RE` below, whose single
# capture group took everything after the opener. The note was written to
# `untitled.txt` containing "called groceries saying milk and eggs" -- the
# structure was right there in the sentence and the fast path dropped it, then
# stored the words that described it as though they were the body.
#
# Non-greedy on the title so "called a saying b saying c" takes the first body
# marker rather than the last: a title is short and a body is not, and getting
# that backwards puts half the body in the filename.
_NOTE_TITLED_RE = re.compile(
    r"^" + _NOTE_OPENER + r"\s+" + _NOTE_TITLE_MARK + r"\s+(.+?)\s+"
    + _NOTE_BODY_MARK + r"\s+(.+)$",
    re.I,
)

# A title marker with no body marker: "make a note called groceries". The old
# pattern claimed this too and wrote a note whose *content* was "called
# groceries", which is worse than not matching -- the fast path never asks a
# second opinion, so an over-claim here is final. Detected so `pre_route` can
# decline and let the classifier, which can read the whole sentence, decide
# whether that means an empty note named groceries or something else entirely.
_NOTE_TITLE_ONLY_RE = re.compile(
    r"^" + _NOTE_OPENER + r"\s+" + _NOTE_TITLE_MARK + r"\s+\S+",
    re.I,
)

_NOTE_RE = re.compile(
    r"^" + _NOTE_OPENER + r"\s+(.+)$",
    re.I,
)

# Forget / delete a stored fact — must precede _REMEMBER_FACT_RE so
# "forget that cilantro is bad" doesn't match "don't forget that ..."
# Forget / delete a stored fact.
#
# The qualifier is optional after `forget` and MANDATORY after the generic
# verbs, because the two are not equally memory-flavoured. `forget X` is
# almost always about something she was told; `delete X` is almost always
# about a file, a window, or a monitor. The single pattern that treated them
# alike claimed every utterance beginning with any of the four verbs, so
# `delete "C:/.../notes.txt"` answered "I don't have anything about that"
# while the classifier -- asked one turn later about the identical path --
# got it right as `file_task`. Measured 2026-08-22.
#
# Widening either branch is the failure mode, so both directions are pinned
# in tests/test_routing_overclaim.py: the memory phrasings this must still
# claim, and the file work it must decline.
_MEMORY_QUALIFIER = r"(?:that\s+|the\s+(?:fact|memory)\s+(?:that\s+)?|about\s+)"
_FORGET_MEMORY_RE = re.compile(
    r"^(?:"
    rf"forget\s+{_MEMORY_QUALIFIER}?"          # `forget` alone is enough
    rf"|(?:delete|remove|erase)\s+{_MEMORY_QUALIFIER}"   # these need saying so
    r")(.+)$",
    re.I,
)

# Store fact to memory — all "remember X" variants.
# Falls through to LLM if content contains "and" — multi-fact sentences
# like "remember X and I hate Y" need the planner to split into steps.
# Single-list "and" ("allergic to peanuts and shellfish") pays one LLM
# call but never misroutes — acceptable tradeoff.
_REMEMBER_FACT_RE = re.compile(
    r"^(?:remember\s+(?:that\s+)?|keep\s+in\s+mind\s+(?:that\s+)?|don'?t\s+forget\s+(?:that\s+)?)\s*(.+)$",
    re.I,
)

# "remember my face" / "remember my voice" — these are camera/mic actions, not facts
_REMEMBER_ACTION_RE = re.compile(
    r"^(?:remember|don'?t\s+forget)\s+(?:my|this|the)\s+(?:face|voice)\b",
    re.I,
)

# Memory query — only unambiguous recall patterns.
# "what's my X" is too broad (matches "what's my IP address?" which needs
# code_executor). The LLM + Guard 5 handle the ambiguous "my X" cases.
# Memory recall.
#
# `remember` and `recall` are memory verbs. `know` is not -- "do you know X"
# is ordinary English for any question at all, so the old pattern claimed
# "do you know how to code?" and "do you know the capital of France?" as
# memory queries. Found by tools/routing_differential.py on 2026-08-22, which
# caught `do you know who created you?` going to memory_query instead of
# small talk.
#
# So `do you know` claims only when what follows is about the *user* -- the
# only thing a memory lookup could answer. First-person possessives are the
# generic signal; anything else falls through to the classifier.
_FIRST_PERSON_RE = re.compile(r"\b(?:my|mine|me|i|our|us|we)\b", re.I)
_MEMORY_RE = re.compile(
    r"^(?:what\s+do\s+you\s+(?:know|remember)\s+about"
    r"|do\s+you\s+remember"
    r"|recall)\s+(.+)$",
    re.I,
)
# `do you know X` -- claimed only when X is about the user. Separate pattern
# rather than a branch, so the two can be reasoned about independently.
_MEMORY_KNOW_RE = re.compile(r"^do\s+you\s+know\s+(.+)$", re.I)

# knowledge-graph livetest follow-up: first-person commitment / promise recall.
# Without this, "what did I commit to this week" was getting routed to
# web_search by the LLM intent classifier — the classifier doesn't know
# we have a kg_commitments table, so it treated the question as a
# general-knowledge query. Fast-path here so the recall always lands on
# memory_query, where _is_commitment_query then surfaces OPEN PROMISES.
# Third-party variants ("what does Aanya owe me") are NOT covered — they
# need the LLM classifier to learn about KG entities (v1.1).
_COMMITMENT_RECALL_RE = re.compile(
    r"^what\s+(?:did|do|have|had|am)\s+i\s+"
    r"(?:promised?|commit(?:ted)?(?:\s+to)?|owe[d]?|agreed?(?:\s+to)?|"
    r"pledged?|supposed\s+to(?:\s+\w+)?)\b",
    re.I,
)

# Preference statements — route to small_talk so the LLM doesn't
# interpret "I prefer Chrome" as "set default browser to Chrome".
_PREFERENCE_STMT_RE = re.compile(
    r"^i\s+(?:prefer|like|enjoy|love)\s+(?:using\s+|to\s+use\s+)?\w+",
    re.I,
)


# ─── Procedure Management ────────────────────────────────────────────────────

_PROC_LIST_RE = re.compile(
    r"^(?:(?:list|show)\s+(?:(?:my|all)\s+)*(?:procedures?|routines?)"
    r"|(?:what|which)\s+(?:procedures?|routines?)\s+(?:do\s+I\s+have|are\s+there|exist))",
    re.I,
)

_PROC_DELETE_RE = re.compile(
    r"^(?:delete|remove|forget|forgot|drop)\s+(?:the\s+)?"
    r"(?:(?:procedure|routine)\s+(.+)|(.+?)\s+(?:procedure|routine))\s*$",
    re.I,
)

_PROC_RENAME_RE = re.compile(
    r"^(?:rename|change)\s+(?:the\s+)?(?:procedure|routine)\s+"
    r"(.+)\s+(?:to|into)\s+(.+)$",
    re.I,
)

_PROC_EDIT_RE = re.compile(
    r"^(?:edit|modify|update|re-?teach|redo)\s+(?:the\s+)?"
    r"(?:(?:procedure|routine)\s+(.+)|(.+?)\s+(?:procedure|routine))\s*$",
    re.I,
)

# ─── Event monitors ─────────────────────────────────────────
_MONITOR_LIST_RE = re.compile(
    r"^(?:list|show)\s+(?:(?:my|all)\s+)?(?:event\s+)?monitors?", re.I
)
_MONITOR_CRUD_RE = re.compile(
    r"^(?:pause|disable|resume|enable|unpause|delete|remove|cancel|clear)\s+(?:.*?)monitor",
    re.I,
)

# ─── Scheduled Tasks ────────────────────────────────────────
_SCHEDULE_CREATE_RE = re.compile(
    r"^schedule\s+.+", re.I
)
_SCHEDULE_LIST_RE = re.compile(
    r"^(?:list|show)\s+(?:(?:my|all)\s+)?schedules?", re.I
)
_SCHEDULE_CANCEL_RE = re.compile(
    r"^(?:cancel|delete|remove)\s+(?:.*?)schedule", re.I
)
_SCHEDULE_PAUSE_RE = re.compile(
    r"^(?:pause|disable)\s+(?:.*?)schedule", re.I
)
_SCHEDULE_RESUME_RE = re.compile(
    r"^(?:resume|enable)\s+(?:.*?)schedule", re.I
)


def match_procedure_command(text: str) -> IntentResult | None:
    """
    Detect procedure management commands (list/delete/rename/edit).
    Must run BEFORE match_trigger() to prevent false procedure execution.
    Zero LLM cost.
    """
    t = text.strip()

    if _PROC_LIST_RE.match(t):
        return IntentResult(
            intent="manage_procedure", response=t,
            params={"action": "list"},
        )

    m = _PROC_DELETE_RE.match(t)
    if m:
        name = (m.group(1) or m.group(2)).strip()
        return IntentResult(
            intent="manage_procedure", response=t,
            params={"action": "delete", "name": name},
        )

    m = _PROC_RENAME_RE.match(t)
    if m:
        name = m.group(1).strip()
        new_trigger = m.group(2).strip()
        return IntentResult(
            intent="manage_procedure", response=t,
            params={"action": "rename", "name": name, "new_trigger": new_trigger},
        )

    m = _PROC_EDIT_RE.match(t)
    if m:
        name = (m.group(1) or m.group(2)).strip()
        return IntentResult(
            intent="manage_procedure", response=t,
            params={"action": "edit", "name": name},
        )

    return None


# ─── manifest pre-route ────────────────────────────────────────────────

def _try_manifest_match(phrase: str, response_text: str) -> IntentResult | None:
    """Consult the manifest phrase registry. Returns IntentResult or None.

    Caller must pass the lowercased, stripped utterance — does not normalize.
    `response_text` is the (stripped, original-case) text used for IntentResult.response.

    Returns a match only when (a) a phrase exactly matches AND (b) the
    active window matches the manifest's `match` clause. Otherwise falls
    through to existing regex patterns / LLM classifier.

    Note: callers should batch utterances within ~1s — detect_active_app()
    is uncached and may hit win32 APIs on every call.
    """
    from .automation.manifest_registry import get_singleton
    from .automation.router import detect_active_app

    reg = get_singleton()
    if reg is None:
        return None
    if not reg.all_manifests():  # In-memory cache snapshot; skip per-utterance SQLite hit when none loaded.
        return None

    candidates = reg.lookup_phrase(phrase)
    if not candidates:
        return None

    active = detect_active_app()
    # F12: a process can have multiple manifests (e.g. two manifests both
    # matching notepad.exe with different intents). The previous single-
    # returning get_for_active_app() silently dropped any manifest that
    # wasn't the first match — so a phrase belonging to manifest B was
    # invisible whenever manifest A happened to load first. Walk ALL
    # matching manifests and route to whichever one OWNS the phrase.
    active_manifests = reg.get_all_for_active_app(active)
    if not active_manifests:
        # Phrase matched but no active app — let the classifier handle
        # the ambiguity (spec §4.1)
        return None

    active_app_ids = {am.app_id for am in active_manifests}
    for app_id, intent_id in candidates:
        if app_id in active_app_ids:
            return IntentResult(
                intent="manifest_dispatch",
                response=response_text,
                params={"app_id": app_id, "intent_id": intent_id, "slots": {}},  # TODO(manifest-based Session 4+): wire slot_extraction.extract_slots() here.
            )
    return None


# ─── Router ──────────────────────────────────────────────────────────────────

def pre_route(text: str) -> IntentResult | None:
    """
    Try to match text against known patterns without an LLM call.
    Returns IntentResult on match, None to fall through to classifier.
    """
    t = text.strip()
    tl = t.lower()
    # STT (Whisper) routinely appends ".", "?", "!" to short utterances —
    # "Exit." → would miss _SHUTDOWN_PHRASES{"exit"} and get LLM-classified
    # as computer_task with goal "Exit", triggering a vision-loop runaway.
    # Strip once and reuse for every exact-phrase set check below.
    tl_norm = tl.rstrip(".?!,;: ")

    # ── Browser extension setup — checked first so the goal can never fall
    # through to computer_task (which would route to the vision loop and
    # type the literal goal string into search bars in a runaway). Undo
    # is checked before setup because "undo chrome setup" contains both
    # the undo-verb and the setup-verb.
    if _EXT_UNDO_RE.search(tl):
        return IntentResult(intent="browser_extension_setup", response=t, params={"mode": "undo"})
    if _EXT_SETUP_RE.search(tl):
        mode = "preview" if any(p in tl for p in _EXT_PREVIEW_MARKERS) else "setup"
        return IntentResult(intent="browser_extension_setup", response=t, params={"mode": mode})

    # ── Exact phrase sets — zero regex overhead ───────────────────────────
    # Use tl_norm so STT-appended terminal punctuation doesn't bypass these.
    if tl_norm in _TIME_PHRASES:
        return IntentResult(intent="get_time", response=t, params={})

    chosen = _SELECTION_RE.match(tl_norm)
    if chosen:
        named = any(chosen.group(g) for g in ("named", "named2", "named3"))
        params = {"selection": t, "named": named}
        if chosen.group("named3"):
            params["read"] = True       # the words themselves, not an answer
        return IntentResult(intent="read_screen", response=t, params=params)

    if tl_norm in _SCREEN_PHRASES:
        return IntentResult(intent="read_screen", response=t, params={})

    if tl_norm in _HIDE_PHRASES:
        return IntentResult(intent="hide_avatar", response=t, params={})

    if tl_norm in _SHOW_PHRASES:
        return IntentResult(intent="show_avatar", response=t, params={})

    if tl_norm in _SHUTDOWN_PHRASES:
        return IntentResult(intent="shutdown", response=t, params={})

    if tl_norm in _RESTART_PHRASES:
        return IntentResult(intent="shutdown", response=t, params={"restart": True})

    # try manifest phrase before URL/play/app routing. Placed AFTER
    # the safety-critical exact-phrase sets above (shutdown/hide/show/etc.)
    # so a manifest can never silently capture system-level commands even
    # if a background process happens to match its `process_names`.
    manifest_match = _try_manifest_match(tl, t)
    if manifest_match is not None:
        return manifest_match

    # ── One keystroke said plainly: before URL and app-launch claims ──────
    if key_command(t):
        return IntentResult(intent="computer_task", response=t, params={"goal": t})

    # ── URL navigation — before "open" app check ─────────────────────────
    # open_browser = webbrowser.open() — just opens the tab.
    # browse_url = Jina scrape + LLM summary — only for explicit "read this page" requests.
    m = _GOTO_RE.match(t)
    if m:
        _goto_target = m.group(1).strip()
        if not _COMPOUND_ACTION_RE.search(_goto_target):
            return IntentResult(intent="open_browser", response=t, params={"url": _goto_target})

    # Bare URL (1-3 tokens that look like a URL)
    if len(t.split()) <= 3 and _URL_RE.match(t):
        return IntentResult(intent="open_browser", response=t, params={"url": t})

    # ── Music transport controls only ──────────────────────────────────────
    # "play {X}" is intentionally NOT shortcut-routed here — see the note on
    # _MUSIC_CTRL_RE above. Bare transport verbs ("pause", "next song", …)
    # have no browser-context ambiguity and stay on the fast path.
    if transport_command(t) or seek_command(t) or _MUSIC_CTRL_RE.match(t):
        return IntentResult(intent="code_executor", response=t, params={"goal": t})

    # ── Recording — before app-launch to prevent "start recording" → app ─
    if _START_REC_RE.match(t):
        return IntentResult(intent="start_recording", response=t, params={})
    if _STOP_REC_RE.match(t):
        return IntentResult(intent="stop_recording", response=t, params={})

    # ── App launching — "open/launch/start {X}" ──────────────────────────
    m = _OPEN_APP_RE.match(t)
    if m:
        target = m.group(1).strip()
        target_lower = target.lower()
        # If the target itself looks like a URL, open it in the browser
        if _URL_RE.match(target):
            return IntentResult(intent="open_browser", response=t, params={"url": target})
        # Block file/link/page words — those belong to other intents
        target_words = set(target_lower.split())
        if target_words.isdisjoint(_NON_APP_WORDS) and not _FILE_NAME_RE.search(target):
            return IntentResult(intent="computer_task", response=t, params={"goal": t})

    # ── Reminders — cancel before set to avoid prefix collision ──────────
    if _CANCEL_REMINDER_RE.search(tl):
        return IntentResult(intent="cancel_reminder", response=t, params={"goal": t})

    m = _REMINDER_RE.match(t)
    if m:
        return IntentResult(intent="set_reminder", response=t, params={"goal": t})

    # ── Web search ────────────────────────────────────────────────────────
    m = _SEARCH_RE.match(t)
    if m:
        query = m.group(1).strip()
        query_lower = query.lower()
        query_words = set(query_lower.split())
        if _BACK_REFERENCE_RE.search(query):
            return None
        if not (_FILE_EXT_RE.search(query) or
                query_words & _FILE_KEYWORDS or
                query_words & config.BROWSER_NAMES):
            return IntentResult(intent="web_search", response=t, params={"query": query})

    # ── Durable-state CRUD must precede _FORGET_MEMORY_RE ─────────────────
    # "delete all monitors", "remove the song monitor", "delete that schedule"
    # all begin with a verb that pattern claims, so whichever block is tested
    # first wins. That is not a judgement about English; it is line order.
    #
    # The monitor half was hoisted here when someone hit it. The schedule half
    # was left below and hit the same wall: `delete that schedule` routed to
    # `forget_memory` and answered "I don't have anything about that", while
    # `delete scratchpad schedule` worked -- the difference being only whether
    # the words after the verb happened to satisfy the forget pattern's
    # qualifier. Both halves live here now, for one reason rather than two.
    #
    # `_SCHEDULE_CREATE_RE` comes along even though `^schedule ...` cannot
    # collide with a forget pattern: splitting a block across two places in a
    # long function is how the second half gets forgotten, which is exactly
    # what happened.
    if _MONITOR_LIST_RE.match(t):
        return IntentResult(intent="manage_monitor", response=t, params={"goal": t})
    if _MONITOR_CRUD_RE.match(t):
        return IntentResult(intent="manage_monitor", response=t, params={"goal": t})
    if _SCHEDULE_LIST_RE.match(t):
        return IntentResult(intent="manage_schedule", response=t, params={"action": "list"})
    if _SCHEDULE_CANCEL_RE.match(t):
        return IntentResult(intent="manage_schedule", response=t, params={"goal": t, "action": "cancel"})
    if _SCHEDULE_PAUSE_RE.match(t):
        return IntentResult(intent="manage_schedule", response=t, params={"goal": t, "action": "toggle"})
    if _SCHEDULE_RESUME_RE.match(t):
        return IntentResult(intent="manage_schedule", response=t, params={"goal": t, "action": "toggle"})
    if _SCHEDULE_CREATE_RE.match(t):
        return IntentResult(intent="manage_schedule", response=t, params={"goal": t, "action": "create"})

    # ── Forget / delete a stored fact ──────────────────────────────────────
    m = _FORGET_MEMORY_RE.match(t)
    if m:
        content = m.group(1).strip()
        # File-shaped content declines even when the qualifier is present:
        # "remove that screenshot from the desktop" reads as memory phrasing
        # and is file work. Same vocabulary `_SEARCH_RE` already applies to
        # "find X" -- one definition of "looks like a file", two consumers.
        #
        # Quotes are stripped first, and separators flattened to spaces:
        # `_FILE_EXT_RE` needs whitespace or end-of-string after the
        # extension, so a quoted path failed the extension check on its
        # trailing quote alone, and a backslash path is a single "word" that
        # no keyword can match.
        #
        # A false decline costs one classifier call. A false claim answers
        # from the wrong handler and never asks. The asymmetry is why this
        # guard is deliberately eager.
        _bare = content.strip("'\"")
        _words = set(_bare.lower().replace("\\", " ").replace("/", " ").split())
        if _FILE_EXT_RE.search(_bare + " ") or (_words & _FILE_KEYWORDS):
            return None
        if not re.match(r"(?:my|this|the)\s+(?:face|voice)\b", content, re.I):
            return IntentResult(
                intent="forget_memory",
                response=t,
                params={"content": content},
            )

    # ── Store fact to memory ─────────────────────────────────────────────
    # Skip "remember my face/voice" — those are camera/mic enrollment actions
    # Skip sentences with "and" — may be multi-fact, let LLM/planner decide
    if not _REMEMBER_ACTION_RE.match(t):
        m = _REMEMBER_FACT_RE.match(t)
        if m and " and " not in m.group(1).lower():
            return IntentResult(
                intent="store_memory",
                response=t,
                params={"content": m.group(1).strip()},
            )

    # ── Create note ───────────────────────────────────────────────────────
    # Titled form first: it is the more specific pattern, and the plain one
    # below would otherwise swallow the title words into the body.
    m = _NOTE_TITLED_RE.match(t)
    if m:
        return IntentResult(
            intent="create_note",
            response=t,
            params={"title": m.group(1).strip(), "content": m.group(2).strip()},
        )

    # A name with nothing to put in it. Declining is the point: this fast path
    # never asks a second opinion, so claiming the turn here means storing the
    # words "called groceries" as the note's contents forever.
    if _NOTE_TITLE_ONLY_RE.match(t):
        return None

    m = _NOTE_RE.match(t)
    if m:
        return IntentResult(
            intent="create_note",
            response=t,
            params={"content": m.group(1).strip()},
        )

    # ── Memory query ──────────────────────────────────────────────────────
    m = _MEMORY_RE.match(t)
    if m:
        return IntentResult(intent="memory_query", response=t, params={"query": m.group(1).strip()})

    # `do you know X` only when X is about the user. "do you know how to
    # code?" and "do you know the capital of France?" are not memory lookups,
    # and claiming them answered a general question from the fact store.
    m = _MEMORY_KNOW_RE.match(t)
    if m:
        _q = m.group(1).strip()
        if _FIRST_PERSON_RE.search(_q):
            return IntentResult(intent="memory_query", response=t,
                                params={"query": _q})

    # first-person commitment recall fast-path. Passes the FULL text
    # as the query so memory_search._is_commitment_query can detect the
    # commitment shape (it greps for the verb, not the captured tail).
    if _COMMITMENT_RECALL_RE.match(t):
        return IntentResult(intent="memory_query", response=t, params={"query": t})

    # ── Preference statements — not action requests ──────────────────────
    if _PREFERENCE_STMT_RE.match(tl):
        return IntentResult(intent="small_talk", response=t, params={})

    return None
