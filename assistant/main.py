"""
main.py — Entry point for the TENKA Voice Assistant.

This is the pipeline orchestrator that ties everything together:
  1. Starts the notch (overlay_manager) and, if `unity_enabled`, the TCP
     bridge for the optional Unity avatar
  2. Listens for input: the notch, the wake word, push-to-talk, the console
  3. Runs the pipeline: STT → Intent → Policy → Action/LLM → TTS
  4. Publishes what happens to the notch (ui_bus, status) and, if the
     avatar is connected, sends it animation/expression commands

Run with:
    python -m assistant.main

Or via start_assistant.bat
"""

import asyncio
import logging
import pathlib
import re
import signal
import sys
import subprocess
import os
import threading
import queue

# Must be set before ANY speechbrain import — speechbrain's get_logger() reads this
# env var and calls logger.setLevel() during model load, overriding any later setLevel calls.
os.environ.setdefault("SB_LOG_LEVEL", "WARNING")
import warnings
import time as _time

from . import config
from .io.unity_bridge import UnityBridge, NullBridge
from .io.audio.stt import recorder, transcribe, record_until_silence, calibrate_noise_floor
from .io.audio.stt import preload as preload_stt
from .intent import detect_intent
from .policy import evaluate as evaluate_policy
from .actions import execute as execute_action
from .io.audio import tts
from . import llm
from . import memory
from . import personality
from . import preferences
from . import shortcuts
from . import procedures
from . import settings
from . import slash_commands
from . import actions as _actions_module
from . import regex_router
from . import proactive
from . import reminders
from .io.audio.wake_word import WakeWordListener
from .io import messaging_bridge
from . import recording
from .io.audio import speaker_verify
from . import telemetry as _telemetry
from .brain import task_store as _task_store
from . import knowledge_graph
from datetime import datetime as _dt
from .core.abort import abort
from .core.capabilities import Capability
from .core.offer import REPLAY_MARKER, Replay, offer_prompt
from .core.redact import redact_secrets
from .core import sensitive_input
from .core import private_output as _private_output
from .io.backup import phrase_shape as _phrase_shape  # noqa: F401 -- registers the detector
from .io.api import token_shape as _token_shape  # noqa: F401 -- registers the detector
from .io.esc_monitor import esc_monitor
from .io.status_broadcaster import status, StatusPhase
from .io.ui_bus import ui_bus
from .io.ui_bus import _scrub as _notch_scrub  # what the notch would show
from .overlay_manager import overlay_manager
from .notch_control import NotchControl, StudioStatus
from .quick_settings import default_quick_settings
from .io.audio.streaming import stop_streaming
from .io.audio import playback as _playback
from . import attachment
from .core.written import written_turn

# ─── Logging Setup ────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)

if config.DEBUG_LOG:
    _debug_file_handler = logging.FileHandler("assistant/debug.log", mode="w", encoding="utf-8")
    _debug_file_handler.setLevel(logging.DEBUG)
    _debug_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s", datefmt="%H:%M:%S"))
    logging.getLogger().addHandler(_debug_file_handler)

def _silence_third_party_loggers():
    """
    Silence noisy third-party loggers. Called at module level AND after model
    loading, because speechbrain's get_logger() and sentence_transformers both
    call setLevel(INFO) during model load, overriding earlier settings.
    """
    # speechbrain startup chatter (SB_LOG_LEVEL env var handles most of it,
    # but set explicitly too as belt-and-suspenders)
    for _name in (
        "speechbrain",
        "speechbrain.utils.quirks",
        "speechbrain.utils.fetching",
        "speechbrain.utils.parameter_transfer",
    ):
        logging.getLogger(_name).setLevel(logging.WARNING)
    # sentence-transformers device/load notices
    logging.getLogger("sentence_transformers.SentenceTransformer").setLevel(logging.WARNING)
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)
    # Gemini SDK AFC info
    logging.getLogger("google_genai.models").setLevel(logging.WARNING)
    logging.getLogger("google.generativeai").setLevel(logging.WARNING)
    # transformers unexpected-key / position_ids
    logging.getLogger("transformers.modeling_utils").setLevel(logging.ERROR)
    # whatsmeow group-decrypt failures and status noise — unfixable, spam constantly
    logging.getLogger("whatsmeow.Client").setLevel(logging.ERROR)
    logging.getLogger("whatsmeow.Client.Socket").setLevel(logging.ERROR)


_silence_third_party_loggers()

# Suppress position_ids / UNEXPECTED key warnings at the Python warnings level too
# (some libraries use warnings.warn instead of logging)
warnings.filterwarnings("ignore", message=".*position_ids.*")
warnings.filterwarnings("ignore", message=".*UNEXPECTED.*")

logger = logging.getLogger("main")

# ─── Whisper.cpp Server Auto-Start ────────────────────────────────────────────

_whisper_process = None


def _start_whisper_cpp_server():
    """
    Auto-start the whisper.cpp HTTP server if using the whisper_cpp backend
    and the executable exists.
    """
    global _whisper_process

    if config.STT_BACKEND != "whisper_cpp":
        return

    exe = config.WHISPER_CPP_EXE
    model = config.WHISPER_CPP_MODEL

    if not exe.exists():
        logger.warning(
            f"whisper-server.exe not found at {exe}. "
            "Please start the whisper.cpp server manually, or switch to faster_whisper."
        )
        return

    if not model.exists():
        logger.warning(f"Whisper model not found at {model}.")
        return

    try:
        _whisper_process = subprocess.Popen(
            [str(exe), "-m", str(model), "--port", str(config.WHISPER_CPP_PORT)],
            cwd=str(config.WHISPER_CPP_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        logger.info(
            f"whisper.cpp server started on port {config.WHISPER_CPP_PORT} "
            f"(PID: {_whisper_process.pid})"
        )
    except Exception as e:
        logger.error(f"Failed to start whisper.cpp server: {e}")


def _stop_whisper_cpp_server():
    """Stop the auto-started whisper.cpp server."""
    global _whisper_process
    if _whisper_process and _whisper_process.poll() is None:
        try:
            _whisper_process.terminate()
            _whisper_process.wait(timeout=5)
            logger.info("whisper.cpp server stopped")
        except Exception as e:
            logger.warning(f"Error stopping whisper.cpp: {e}")
    _whisper_process = None


# ─── Chat Input Queue ─────────────────────────────────────────────────────────

_input_queue = queue.Queue()
_shutdown_event = asyncio.Event()

_turn_counter: int = 0
_topic_tracker = None


def _get_topic_tracker():
    global _topic_tracker
    if _topic_tracker is None:
        from . import topic_tracker as _tt
        _topic_tracker = _tt.TopicTracker()
        # knowledge-graph Session 2 Issue 1: register as active so other domain modules
        # (knowledge_graph) can read the same tracker without an injected dep.
        _tt.set_active(_topic_tracker)
    return _topic_tracker


# ─── Incoming Message Notification State ─────────────────────────────────

_notification_debounce_buffer: dict[tuple[str, str], dict] = {}
# Key: (service, sender_phone)
# Value: {"sender_name": str, "messages": [{"text": ..., "timestamp": ...}], 
#         "first_seen": float, "chat_type": str}

def _chat_input_loop(input_queue):
    """Read text input from terminal and push to shared queue.

    Delegates to chat_input.chat_input_loop, which uses prompt_toolkit for
    slash-command autocomplete + history when available, else falls back to
    bare input().
    """
    from .io import chat_input
    chat_input.chat_input_loop(input_queue)


# ─── Studio dispatch ──────────────────────────────────────────────────────

class _StudioDispatch:
    """The only path from an HTTP request into the pipeline.

    One turn at a time: a second concurrent submit is refused rather than
    queued, because a browser tab left open should not be able to drive her
    minutes after its owner walked away.

    A plain bool, not an asyncio.Lock: submit() enqueues onto _input_queue
    and returns immediately -- there is no `await` anywhere between checking
    and setting the flag, so a lock bought nothing an equivalent bool
    couldn't (an `async with` around a body with no suspension point can
    never actually be observed "held" by a second coroutine; see the
    original version this replaced). What actually needs to span "one turn"
    is not the enqueue, which is instant, but the turn itself, which the
    queue consumer processes asynchronously afterwards -- `mark_done()`,
    called from process_text_from_queue's own `finally` block once a
    "studio"-sourced turn has genuinely finished, is what the lock never did:
    hold the busy state for the turn's real duration.
    """

    def __init__(self) -> None:
        self._busy = False
        self._counter = 0

    @property
    def busy(self) -> bool:
        return self._busy

    async def submit(self, text: str, grants: "frozenset[Capability]",
                     principal: str,
                     issued: "frozenset[Capability] | None" = None,
                     raisable: "frozenset[Capability] | None" = None,
                     ceiling: "frozenset[Capability] | None" = None,
                     at_this_machine: bool = False,
                     ) -> tuple[str, str, bool, str]:
        if self._busy:
            return ("", "", False, "busy")
        self._busy = True
        from . import session as session_mod
        self._counter += 1
        turn_id = f"studio-{self._counter}"
        # A 4-tuple, not the local sources' 2-tuple: the grant set and the
        # principal both have to travel with the turn, because the turn runs
        # later on the consumer's task and the request that authorised it is
        # gone by then. `_grants_for_item` and `_principal_for_item` read them
        # back, and they read by source -- for a local item the third slot is
        # stt_ms and there is no fourth.
        #
        # A 5th slot, `RaiseContext`, rides along only when the caller
        # actually supplied both halves of it -- `issued` and `raisable`
        # arrive as two keyword arguments rather than a `RaiseContext`
        # already built, because `ChatDispatch.submit` (the protocol this
        # method satisfies) lives in `actions/` and must not force every
        # caller across the `io/api` boundary to import that class just to
        # construct one. Built here instead, the one place both halves and
        # the type meet. `_raise_context_for_item` reads it back the same
        # defensive way `_grants_for_item` reads the grant set: absent means
        # `_refuse` degrades to its original, generic sentence.
        # All three or none. `ceiling` is what makes the durability gate
        # answerable (actions.durable_capability_refusal), and a context with
        # two of the three would let that gate read an empty ceiling as
        # "holds nothing durably" and refuse every install on every
        # transport -- including the operator's own. Missing means missing.
        raise_context = None
        if issued is not None and raisable is not None and ceiling is not None:
            raise_context = _actions_module.RaiseContext(
                issued=issued, raisable=raisable, ceiling=ceiling)
        # A 6th slot only when the route said the request arrived on the
        # loopback-only `local` listener (`_at_this_machine_for_item`). Absent
        # means "not at this machine", so every older shape keeps meaning that.
        if at_this_machine is True:
            _input_queue.put(("studio", text, grants, principal, raise_context,
                              True))
        elif raise_context is not None:
            _input_queue.put(("studio", text, grants, principal, raise_context))
        else:
            _input_queue.put(("studio", text, grants, principal))
        return (turn_id, session_mod.get_current_session_id(), True, "")

    def mark_done(self) -> None:
        """Called once, from process_text_from_queue's `finally` block, for
        every turn whose source was "studio" -- success, failure, or an
        early return partway through all reach it. Clearing the flag any
        earlier (e.g. right after the enqueue) is the exact bug this
        replaces."""
        self._busy = False

    async def abort(self) -> bool:
        abort.request_abort("studio")
        return True


_studio_dispatch: "_StudioDispatch | None" = None
# Module-level for the same reason `_studio_vault` is: process_text_from_queue
# needs to reach the one dispatch instance _start_studio_daemon() built, to
# call mark_done() once a "studio"-sourced turn finishes, and it has no other
# handle on it (the instance is built and handed to build_studio_runtime()
# inside that function's own local scope).

_studio_vault: "TokenVault | None" = None
# Module-level, not returned: _start_studio_daemon()'s return type
# (`asyncio.Task | None`) is pinned by tests/test_api_server_lifecycle.py,
# which asserts on it directly (`result is None`, `task is not None`,
# `await task`). The vault has to be reachable from wherever shutdown runs
# too -- a second local variable in a different function's scope can't do
# that -- so it lives here instead of riding the return value.

STUDIO_TOKEN_CARD = "studio_token"
"""The notch card that shows a newly issued Studio token until Done."""

_studio_pair_store: "PairCodeStore | None" = None
# Same reachability need as `_studio_vault`, for a stronger reason:
# `PairCodeStore` is deliberately in-memory only (pairing.py's docstring --
# a three-minute code has no reason to survive a restart, and not
# persisting it means there is no file to steal), so there is no
# file-backed equivalent of `TokenVault(config.SANDBOX_DIR)` a caller could
# reconstruct from outside the running app the way `_studio_vault()` in
# slash_commands.py does. This module-level reference IS the only handle on
# the one store `POST /v1/pair` actually consults. `/studio pair`
# (slash_commands.py) reads this global rather than building its own
# `PairCodeStore()` -- doing that would mint a code into an object the
# pairing route can never see: a code that looks perfectly valid on the
# console and can never be redeemed. Invariant this global is meant to hold
# at every instant: non-`None` if and only if a Studio app is actually
# serving `POST /v1/pair` right now. `_start_studio_daemon()` only assigns
# it *after* `serve_studio_api()` has returned without raising (never
# before, even though the `PairCodeStore` itself has to exist earlier to be
# threaded through as an argument -- see that function's own comment), and
# `_stop_studio_daemon()` clears it back to `None` unconditionally, first
# thing, on every one of its exit paths. `None` here means no daemon has
# ever successfully started (or one that did has since stopped), and the
# slash command must say so plainly rather than mint anyway.

_studio_transports: "TransportManager | None" = None
# Same reachability need and the same assignment discipline as
# `_studio_pair_store` above, for the object Milestone 6b adds:
# `TransportManager` needs the app `serve_studio_api()` built, so it cannot
# be threaded through that call the way `hub` and `pair_store` are -- it is
# built *after* `serve_studio_api()` returns without raising, from
# `current_listeners()`, and only then assigned both here and onto
# `app.state.transports` (routes/devices.py's raise endpoint reads the
# latter). `raises` is NOT threaded through either, despite `serve()` taking
# a keyword for it: the call below never passes `raises=`, so `create_app`
# falls back to its own default and this daemon's `RaiseStore` is private,
# reachable only via `current_listeners().app.state.raises` -- there is no
# module-level `_studio_raises` global to read it from, unlike the pair
# store. `_stop_studio_daemon()` reads this global to stop every transport
# *before* cancelling the primary listener (`server.serve_socket`'s docstring
# names that ordering as the caller's obligation -- cancelling the primary
# runs the app's lifespan shutdown, which stops the shared `EventHub` while
# transport listeners would still be serving), then clears it back to `None`
# the same unconditional way `_studio_pair_store` already is.


_VENDORED_UI_ZIP = pathlib.Path(__file__).resolve().parent / "io" / "api" / "studio_ui.zip"
# The bundle `tools/package_studio_ui.py` writes on a release. A module-level
# constant rather than a path built inside the function below, so that a test
# can point it somewhere else -- "there is no vendored bundle" is a state this
# has to behave well in and one that cannot otherwise be reached from a
# checkout that has one.


def _resolve_dom_query_digest() -> str | None:
    """The SHA-256 of the vendored dom_query.js, or None.

    The extension ships a byte copy of that file and reports its digest in the
    handshake; the two are compared because MV3 forbids sending the file over
    the wire, so there are genuinely two copies. `None` means the comparison has
    nothing to compare against, and `evaluate_handshake` refuses on a mismatch
    -- so an unreadable vendored file closes the door rather than propping it
    open.
    """
    try:
        from .automation.browser.dom_query_vendor import DOM_QUERY_SHA256
        return DOM_QUERY_SHA256
    except Exception as e:
        logger.warning(
            f"[main] could not read the dom_query digest ({type(e).__name__}: {e}); "
            f"the browser extension will be refused until this is fixed"
        )
        return None


def _resolve_studio_ui() -> "UiBundle | None":
    """Decide which Studio build the daemon serves, if any.

    This function exists because of a layering rule, not a design preference.
    `UiBundle` knows how to *open* a bundle and deliberately knows nothing
    about where one lives: `io/api` may not import `config` (a single lazy
    import there would drag in `assistant.llm` and `assistant.storage` and
    break two import-linter contracts -- see the closing comment in ui.py). So
    the path decision is main.py's, and the opened bundle is injected the same
    way `runtime`, `vault` and `origins` already are.

    Two sources, in the order `UiBundle.open` applies them:

    * `studio_ui_path`, a developer's own `next build` output. It wins so that
      iterating on Studio needs no re-vendoring.
    * the vendored `assistant/io/api/studio_ui.zip`, written by
      `tools/package_studio_ui.py` on a release.

    Neither one is required. A daemon with no bundle serves its API and no
    pages -- which is the correct outcome for a fork that has not vendored a
    build, and the only safe one for a bundle that turns out to be unreadable.
    The UI is a convenience; the API is the product.
    """
    from pathlib import Path

    from .io.api.ui import MARKER_NAME, UiBundle

    configured = (config.STUDIO_UI_PATH or "").strip()
    dir_path = Path(configured).expanduser() if configured else None
    zip_path = _VENDORED_UI_ZIP

    if dir_path is not None and not (dir_path / MARKER_NAME).is_file():
        # Said out loud, because the failure is otherwise invisible: the
        # directory silently loses to the vendored zip and the developer sees a
        # stale UI with no explanation. A raw export has no marker in it --
        # `next build` does not write one -- so this is the expected state of a
        # freshly built `out/`, not an exotic one.
        logger.warning(
            f"[UI] studio_ui_path is set to {dir_path} but there is no "
            f"{MARKER_NAME} in it, so it cannot be served; falling back to the "
            f"vendored bundle. Run tools/package_studio_ui.py --marker to write "
            f"one into that directory.")

    bundle = UiBundle.open(zip_path=zip_path if zip_path.is_file() else None,
                           dir_path=dir_path)
    if bundle is None:
        logger.warning(
            "[UI] no Studio UI bundle -- the daemon will serve its API and "
            "nothing at `/`. Set studio_ui_path to a local export, or run "
            "tools/package_studio_ui.py to vendor one.")
    return bundle


async def _start_studio_daemon() -> "asyncio.Task | None":
    """Build and start the Studio daemon. Returns the running task, or
    None if anything failed -- the daemon is an optional side channel and
    must never stop the assistant itself from booting.

    Split out of async_main() so a test can drive this exact sequence
    (e.g. forcing serve() to fail) without booting the assistant.
    """
    global _studio_dispatch, _studio_vault, _studio_pair_store, _studio_transports
    global _studio_has_pages
    try:
        from .actions.studio_runtime import build_studio_runtime
        from .io.api.events import EventHub
        from .io.api.pairing import PairCodeStore
        from .io.api.server import clear_listeners, current_listeners, serve as serve_studio_api
        from .io.api.transports.manager import TransportManager
        from .io.api.vault import Capability, TokenVault

        _studio_vault = TokenVault(config.SANDBOX_DIR)
        if not _studio_vault.devices():
            # `frozenset(Capability)` is the same enum-derived spelling that
            # Milestone 6a.5 deleted from policy.py's ceilings -- and here it
            # is correct. This is the operator's own desktop Studio, on the
            # loopback listener, and it should hold every capability
            # including any added later; that is what "the person is at the
            # machine" means. Do not "fix" it by applying policy.py's lesson
            # uniformly: an explicit literal here would silently strip the
            # operator's own client of EXECUTE the next time the enum grows,
            # and it would read as a bug, not as a policy change. The ceiling
            # is where transports are decided; this is a device.
            # `paired_on=None`, explicitly: this token is minted directly by
            # the daemon at startup, before any HTTP request or listener
            # policy resolution ever happens, so there is no listener it was
            # "redeemed" over to name. `"local"` would be a convenient guess
            # -- it does end up usable only on the loopback listener -- but it
            # is not a recorded fact this call site has, and inventing one is
            # exactly the lie `paired_on` exists to avoid for a v1 record.
            _studio_token = _studio_vault.issue("studio", frozenset(Capability),
                                                paired_on=None)
            # The raw token goes to stdout ONLY -- a browser can't read a
            # file, so this is the one and only time the operator can
            # copy it into Studio's connect screen. The log line names
            # the event, never the value: DEBUG_LOG defaults to true on a
            # fresh install, so anything logged here reaches debug.log in
            # plaintext (KI-12). redact_secrets() elsewhere in this
            # function is a second line of defence, not the reason the
            # token stays out -- it never appears in a string handed to
            # logger in the first place.
            logger.info("[API] Studio device token issued -- printed to "
                        "the console once, not logged.")
            print(f"\n  TENKA Studio token: {_studio_token}\n")
            # And on the notch's private card, with Copy: replayed to a
            # notch that starts later, until Done. Never a reply or a log.
            ui_bus.secret(
                STUDIO_TOKEN_CARD, "studio_token", "Studio device token",
                _studio_token, [],
                note="Shown once. Copy it into Studio's connect screen.")

        # hub is built, but NOT subscribed to status_broadcaster yet:
        # StatusBroadcaster.subscribe() has no matching unsubscribe, so a
        # subscription made before serve() can still fail (e.g. an
        # eagerly-checked bad TENKA_SECRET raising inside create_app())
        # would outlive the failed daemon -- every future status.set()
        # call, which fires on every phase transition, would keep
        # appending to a hub nothing ever drains, for the rest of the
        # process, on a machine where the daemon is off. Subscribing only
        # after serve() has returned without raising means a startup
        # failure leaves no trace to leak.
        _studio_hub = EventHub()
        _studio_dispatch = _StudioDispatch()
        # Built here, explicitly, and threaded through to `serve_studio_api`
        # rather than left for `create_app()`'s own default -- its default
        # is a *private* store scoped to whichever app happens to build it,
        # which is fine for a test building its own app but means nothing
        # outside this function could ever reach it.
        #
        # Held in a LOCAL until serve_studio_api() has returned without
        # raising -- not assigned to the module global up front. serve()
        # calls create_app(), which does an eager `vault.instance_secret()`
        # check that raises synchronously on a bad TENKA_SECRET (see the
        # comment above on `_studio_hub`/subscribe timing for the identical
        # reasoning already applied there). Assigning the global before that
        # call, the same way this function used to, left `_studio_pair_store`
        # pointing at a real, live-looking `PairCodeStore` even when
        # `serve()` never returned a task at all -- `/studio pair` would
        # keep minting codes for a daemon that was never actually serving
        # `POST /v1/pair`, the identical "unredeemable code" failure the
        # post-stop cleanup fixes for the *other* end of the daemon's
        # lifetime. Ordering it this way makes the invariant ("the global is
        # set only when something is actually listening") hold by
        # construction -- there is no `except` branch left to forget to
        # undo it in, because the assignment that would need undoing simply
        # has not happened yet.
        _pair_store = PairCodeStore()
        _ui_bundle = _resolve_studio_ui()
        _studio_task = serve_studio_api(
            build_studio_runtime(_studio_dispatch),
            _studio_vault,
            port=config.STUDIO_API_PORT,
            origins=[o.strip() for o in config.STUDIO_API_ORIGINS.split(",") if o.strip()],
            hub=_studio_hub,
            # Resolved here rather than inside the app, because choosing the
            # path means reading config and `io/api` may not. Resolved
            # *before* serve() so an unreadable bundle is one WARNING and a
            # UI-less daemon, never a daemon that failed to start: the API is
            # the product and the pages are a convenience.
            ui_bundle=_ui_bundle,
            pair_store=_pair_store,
            # Same argument as `ui_bundle` above, for the same reason: the
            # vendored dom_query.js lives under `automation/` and `io/api` may
            # reach `core/` and `config` and nothing else. `main` is the one
            # place allowed to see both tiers.
            #
            # Resolved before serve() so a corrupt vendored file is one WARNING
            # and a browser tier that falls back to bundled Chromium -- never a
            # daemon that failed to start. `None` refuses every extension
            # handshake rather than skipping the digest comparison.
            extension_digest=_resolve_dom_query_digest(),
        )
        _studio_pair_store = _pair_store
        _studio_has_pages = _ui_bundle is not None
        # `TransportManager` cannot be threaded through `serve_studio_api()`
        # the way `hub` and `pair_store` are: it needs the app that call
        # builds, so it can only be constructed once that call has already
        # returned without raising. Built from `current_listeners()` --
        # `serve_studio_api()`'s own return value is pinned to `asyncio.Task`
        # by this function's tests and cannot carry it either -- and
        # assigned to `app.state.transports` only here, for the identical
        # reason `_studio_pair_store` above is assigned this late: no
        # transport is ever started at boot (spec §2.1), so there is nothing
        # for an earlier assignment to buy and everything for it to risk if
        # a step after this one somehow still failed.
        #
        # In its own try/except, deliberately separate from the one wrapping
        # this whole function. `_studio_task` is already live at this point --
        # `serve_studio_api()` returned without raising -- so a raise out of
        # this trivial constructor must not fall into the outer handler and
        # be logged as "Studio daemon failed to start": that message is a lie
        # once a socket is genuinely listening, and the outer handler has no
        # way to reach `_studio_task` to cancel it (a local, not the global
        # this function returns). Left alone, a manager failure here would
        # orphan the very listener this task is about to hand back -- reachable
        # by nothing, stopped by nothing, the identical class of bug the
        # `_studio_pair_store` comment above already exists to prevent, one
        # step later in this same sequence. So a failure here tears the
        # listener back down itself and reports `None`, the same outcome a
        # `serve_studio_api()` failure produces, but via its own path and its
        # own message.
        listeners = current_listeners()
        if listeners is not None:
            try:
                _studio_transports = TransportManager(listeners, config.STUDIO_API_PORT)
                listeners.app.state.transports = _studio_transports
            except Exception as e:
                logger.warning(
                    f"[API] Studio transport manager could not be built; "
                    f"stopping the listener it would have managed "
                    f"(non-critical): {redact_secrets(str(e))}"
                )
                _studio_pair_store = None
                _studio_task.cancel()
                try:
                    await _studio_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
                clear_listeners()
                return None
        # publish_status(), not publish() directly: it translates the
        # broadcaster's own snake_case event shape into the daemon's
        # camelCase wire frame (assistant/io/api/events.py) before it ever
        # reaches a socket -- status_broadcaster's shape stays its own,
        # unmodified, for its other consumer (the overlay's IPC writer).
        status.subscribe(_studio_hub.publish_status)
        return _studio_task
    except Exception as e:
        logger.warning(
            f"[API] Studio daemon failed to start (non-critical): {redact_secrets(str(e))}"
        )
        return None


# Whether the daemon last started has a Studio build mounted at `/`.
_studio_has_pages = False


def _notch_studio_status() -> StudioStatus | None:
    """The Studio daemon as the notch's "All settings" sees it: serving now,
    at the port its local listener really bound, or None. A finished task is
    not serving, whatever handles are still set."""
    from .io.api.server import current_listeners
    if _studio_pair_store is None:
        return None
    listeners = current_listeners()
    if listeners is None:
        return None
    task, sock = listeners.tasks.get("local"), listeners.sockets.get("local")
    if task is None or task.done() or sock is None:
        return None
    try:
        port = int(sock.getsockname()[1])
    except (OSError, IndexError, TypeError, ValueError):
        return None
    return StudioStatus(url=f"http://127.0.0.1:{port}/", pages=_studio_has_pages)


async def _stop_studio_daemon(task: "asyncio.Task | None") -> None:
    """Cancel a running daemon task, or retrieve-and-log one that already
    crashed before shutdown got here (e.g. the port was already taken, so
    _run() raised inside the task instead of at the synchronous serve()
    call _start_studio_daemon() already guards).

    Retrieving a done task's exception marks it consumed, so asyncio's own
    "exception was never retrieved" logger never prints it later,
    unredacted, through a handler this module doesn't control.

    Also clears `_studio_pair_store`, unconditionally and first, regardless
    of which path below actually runs. A stale store is the exact "prints a
    code nobody can redeem" failure `/studio pair` exists to prevent -- just
    reached through a global that outlived the daemon instead of a fresh
    construction. `/studio pair` must see `None` the instant the daemon
    stops serving, not only after some particular shutdown path (no task,
    an already-crashed task, or a task actually cancelled here all count).

    Every running transport is stopped *before* the primary task is
    cancelled -- `server.serve_socket`'s docstring names this as the
    caller's obligation, because cancelling the primary runs the app's
    lifespan shutdown (stopping the shared `EventHub`) while transport
    listeners would still be serving against it. `TransportManager.stop_all()`
    returns the transports it could not prove stopped as a list of strings
    rather than raising -- a raise here would skip the primary cancel below,
    which matters more than reporting the failure would -- so every one of
    those strings is logged rather than discarded; a tunnel that could not
    be proved stopped and forgotten silently is the one failure this
    milestone can least afford.

    `current_listeners()` is cleared on the way out (`finally`, so every exit
    path below reaches it: no task, an already-crashed task, or one actually
    cancelled here) -- the same orphaned-handle lesson `_studio_pair_store`
    already taught this codebase, applied to the handle a `TransportManager`
    would otherwise still be reachable through after the app it describes is
    gone.
    """
    global _studio_pair_store, _studio_transports
    _studio_pair_store = None
    transports, _studio_transports = _studio_transports, None

    from .io.api import server as server_mod

    try:
        if transports is not None:
            failures = await transports.stop_all()
            for failure in failures:
                logger.warning(
                    f"[API] a transport could not be proven stopped: "
                    f"{redact_secrets(failure)}")

        if task is None:
            return
        if task.done():
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(f"[API] Studio daemon exited early: {redact_secrets(str(exc))}")
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[API] Studio daemon did not shut down cleanly: {redact_secrets(str(e))}")
    finally:
        server_mod.clear_listeners()


async def _drain_and_announce_notifications(bridge: UnityBridge):
    """
    Drain incoming message notifications from the messaging bridge,
    debounce by sender, and announce via TTS when the debounce window expires.

    Called every main loop cycle (~0.1s).
    """
    global _notification_debounce_buffer

    # Step 1: Drain raw notifications into debounce buffer
    raw = messaging_bridge.drain_notifications()
    for notif in raw:
        if notif.get("type") != "incoming_message":
            continue
        
        # For now, only handle private messages. Group support planned.
        if notif.get("chat_type") != "private":
            continue

        service = notif.get("service", "")
        if not service:
            continue
        sender = notif.get("sender", "")
        key = (service, sender)

        if key not in _notification_debounce_buffer:
            _notification_debounce_buffer[key] = {
                "sender_name": notif.get("sender_name", sender),
                "messages": [],
                "first_seen": _time.time(),
                "chat_type": notif.get("chat_type", "private"),
                "service": service,
            }

        _notification_debounce_buffer[key]["reply_to"] = notif.get("reply_to", "")
        _notification_debounce_buffer[key]["messages"].append({
            "text": notif.get("text", ""),
            "timestamp": notif.get("timestamp", ""),
        })
        # Update sender name in case cache improved since first message
        if notif.get("sender_name", "") and notif["sender_name"] != sender:
            _notification_debounce_buffer[key]["sender_name"] = notif["sender_name"]

    # Step 2: Evict stale entries that have been deferred too long
    now = _time.time()
    debounce_sec = getattr(config, "MESSAGING_NOTIFY_DEBOUNCE", 5.0)
    _evict_cutoff = now - debounce_sec * 20
    _notification_debounce_buffer = {
        k: v for k, v in _notification_debounce_buffer.items()
        if v["first_seen"] > _evict_cutoff
    }

    # Step 3: Check for batches whose debounce window has expired
    ready_keys = [
        k for k, v in _notification_debounce_buffer.items()
        if now - v["first_seen"] >= debounce_sec
    ]

    if not ready_keys:
        return

    # Step 4: Check if we should defer (active pending states or recording)
    from .pending import pending_registry, try_clear
    # An open offer does not hold a requested announcement back: deferred, the
    # batch would be evicted (above) before the offer's question closed.
    has_pending = (
        pending_registry.any_active(
            exclude={"incoming_messages", "teaching_session", "proactive_offer"})
        or recording.is_active()
    )
    if has_pending:
        # Don't announce now — leave in buffer, will check next cycle
        return

    # Step 5: Announce each ready batch
    from . import actions as _actions

    # The newest question wins. An open offer outlives the 30 s message
    # question, so a "yes" meant for "read it" would otherwise fall through to
    # the offer and replay its action; and the message card may replace the
    # offer's on the notch, leaving it armed but unseen. Closed here, once,
    # before anything is spoken, and counted as ignored (`record_outcome`
    # pops the ledger's open entry, so its sweep cannot count it again).
    _open_offer = _actions.pending_offer.payload
    if _open_offer is not None and try_clear(
            _actions.pending_offer, principal=_actions.LOCAL_PRINCIPAL):
        proactive.ledger.record_outcome(_open_offer.kind, False)
        logger.info(f"[OFFER] Closed by a message announcement ({_open_offer.kind})")

    for key in ready_keys:
        batch = _notification_debounce_buffer.pop(key)
        sender_name = batch["sender_name"]
        msg_count = len(batch["messages"])
        service_name = batch["service"].title()

        if msg_count == 1:
            announcement = (f"You got a {service_name} message from "
                            f"{sender_name}. Should I read it?")
        else:
            announcement = (f"You got {msg_count} {service_name} messages from "
                            f"{sender_name}. Should I read them?")

        logger.info(f"[NOTIFY] {announcement}")
        # So "send him ..." means this person.
        messaging_bridge.note_announced(
            batch["service"], batch.get("reply_to", ""), sender_name)

        # Set pending state so user can say "read it"
        #
        # Armed *before* the announcement is spoken: the notch's card for a
        # question is published with the reply that asks it (`io/ui_bus.py`),
        # so the reply has to come after the arm, as it does inside a turn.
        #
        # `principal=` is stated, not inherited: this runs on the notification
        # poller's own task with no turn around it, so `current_principal` is
        # unset here and an inherited owner would be nobody -- the operator
        # could not answer an announcement TENKA made in her own room. The
        # announcement was spoken on the local speaker, so the person who
        # heard it is the one at this machine, and that is who may answer it.
        msgs = _actions.pending_incoming_messages.payload or []
        msgs.append(batch)
        _actions.pending_incoming_messages.set(
            msgs, principal=_actions.LOCAL_PRINCIPAL)

        # Speak the announcement
        await tts.speak(announcement, bridge, emotion="neutral")

    # Keep only the most recent 5 batches to prevent unbounded growth
    msgs = _actions.pending_incoming_messages.payload
    if msgs and len(msgs) > 5:
        _actions.pending_incoming_messages.set(
            msgs[-5:], principal=_actions.LOCAL_PRINCIPAL)


# ─── Procedure replay: outcome -> telemetry vocabulary ──────────────────────
#
# TENKA-v2 §17.P13. `action_outcome` is a free TEXT column read by
# `telemetry._maybe_mark_correction`, which treats `("failure", "skipped")` as
# "the last turn did not work" when deciding whether this turn is a correction.
# The replay branch used to hand it the literal `"success"` regardless of what
# the procedure did, so a run that halted at step 1 was stored as a success and
# the correction detector was told the previous turn had worked.
#
# A table rather than a chain of `if`s so the mapping is one readable thing, and
# a dict rather than a function so a member added to `Outcome` raises `KeyError`
# at the call site instead of quietly picking a default. There is no honest
# default here: guessing "success" is the defect and guessing "failure" invents
# evidence.
#
# `UNVERIFIED` maps to `"success"` on purpose -- V6. It means nothing needed
# verifying (a deliberately skipped step), not that verification failed.
# `UNCERTAIN` gets its own value rather than borrowing `"failure"`: collapsing
# "we could not tell" into "it did not work" is the exact conflation this phase
# removes, one field further out.
#
# Note what this does *not* change: `"uncertain"` is not in
# `_maybe_mark_correction`'s failed set, and neither was `"success"`, so those
# turns are treated exactly as they were before. Adding it there is a separate
# behaviour change in a module this phase does not own.
_PROC_OUTCOME_TO_TELEMETRY: dict = {}


def _dispatch_outcome(response_text) -> str:
    """What a dispatch that reported nothing for itself should be recorded as.

    `"refused"` when `execute()` stopped the turn at the capability gate, else
    `"success"`. The refusal comes back as the dispatch's whole return value --
    `tests/test_refusal_is_a_failure.py` pins that it is never wrapped -- so
    `is_capability_refusal` is the right question, and it was never asked here:
    a remote caller's refused `code_executor` was stored as a success, and the
    row is what the correction detector and the Task's final status read.

    The pre-dispatch branches already wrote `"refused"` through `_gate`; this is
    the same word for the same event, reached the other way.
    """
    return ("refused" if _actions_module.is_capability_refusal(response_text)
            else "success")


def _init_proc_outcome_map() -> None:
    """Populated at import, in a function so the import stays local to it."""
    from .core.verdict import Outcome
    _PROC_OUTCOME_TO_TELEMETRY.update({
        Outcome.SUCCEEDED: "success",
        Outcome.UNVERIFIED: "success",
        Outcome.UNCERTAIN: "uncertain",
        Outcome.FAILED: "failure",
        Outcome.UNSUPPORTED: "refused",
    })


_init_proc_outcome_map()


# ─── Implicit procedure management (no "procedure" keyword) ─────────────────

_IMPLICIT_PROC_EDIT_RE = re.compile(
    r"^(?:edit|modify|update|re-?teach|redo)\s+(?:the\s+)?(.+)$", re.I,
)
_IMPLICIT_PROC_DELETE_RE = re.compile(
    r"^(?:delete|remove|forget|forgot|drop)\s+(?:the\s+)?(.+)$", re.I,
)


_NAMES_AN_OBJECT: "frozenset[str]" = frozenset({
    "manage_schedule", "manage_monitor", "manage_procedure",
    "manage_shortcut", "manage_backup",
    "set_reminder", "cancel_reminder",
    "store_memory", "forget_memory", "memory_query",
})
"""Intents whose utterance *names* something rather than acting on the world.

Used at one place: deciding whether a **weak** procedure-trigger match should
yield to a deterministic intent. In every intent here, a procedure's name
appearing in the sentence is the object of a command about durable state --
"schedule the scratchpad procedure", "delete the scratchpad shortcut", "remind
me about scratchpad" -- and never the command itself.

The distinction is load-bearing rather than tidy. `computer_task` is
deliberately absent: `pre_route("open scratchpad for me")` answers
`computer_task`, and yielding there would launch an application called
"scratchpad" instead of running the procedure someone taught under that name.
That case is genuinely ambiguous and the procedure should win it. The ones
listed are not ambiguous.

Not exhaustive over `config.INTENTS` on purpose -- the default for an intent not
listed is that the *procedure* wins, which is the direction that keeps a taught
trigger working. A test pins that every member is a real intent, so a rename
cannot leave a dead string in here silently granting precedence to nothing.
"""


def _weak_trigger_yields(proc_match: dict, text: str):
    """Should this procedure-trigger match give way to a routed intent?

    Returns the competing `IntentResult` when it should, or `None` when the
    procedure wins.

    A separate function rather than an `if` in the turn loop, and the reason is
    a mutation result: the first version of this lived inline, and the tests for
    it re-implemented the same two conditions in a helper of their own. Three
    mutations of the real logic -- never deferring, always deferring, and
    treating strong matches as weak -- all passed. A test that mirrors the code
    it is testing measures the mirror.

    The rule, in one place so it can be exercised:

    * `exact` and `prefix` never yield. This whole block runs before routing so
      that a taught trigger beats the classifier, and for a strong match that is
      the point.
    * `contained` and `subsequence` yield **only** to `_NAMES_AN_OBJECT` -- the
      intents in which a procedure's name is the object of a command about
      durable state rather than the command itself.
    """
    if proc_match.get("match_tier") not in ("contained", "subsequence"):
        return None
    competing = regex_router.pre_route(text)
    if competing is not None and competing.intent in _NAMES_AN_OBJECT:
        return competing
    return None


def _match_implicit_proc_command(text: str):
    """
    Catch 'edit X' / 'delete X' when X matches a known procedure.
    Only fires when regex_router didn't match (no 'procedure' keyword).
    Zero LLM cost — just a regex + DB lookup.

    **The capture is `(.+)$`, so it claims the rest of the sentence**, and the
    name lookup then matches on a prefix or substring. Observed, and it deleted
    real work:

        'delete scratchpad schedule'
        [PROC-MGMT] Implicit delete -> 'scratchpad'
        [PROCEDURES] Soft-deleted id=1

    The schedule survived and the procedure did not. Same shadowing as the
    execution path (`match_trigger`'s `contained` tier), one door along: this
    block runs before `pre_route`, so a command *about* a schedule or a monitor
    that happens to name a procedure is read as a command about the procedure.

    Resolved the same way and with the same short list. `pre_route` knows what
    "delete X schedule" and "delete the X monitor" are, deterministically;
    `manage_procedure` is excluded from the comparison because that is what this
    function itself produces. "delete scratchpad" still routes here -- nothing
    else claims it -- so the ordinary case is untouched.

    Deferring is also the safe direction on a tie: it leaves a taught procedure
    in place, and a wrongly-surviving procedure is recoverable in a way a
    wrongly-deleted one is not.
    """
    from .intent import IntentResult

    for pattern, action in (
        (_IMPLICIT_PROC_EDIT_RE, "edit"),
        (_IMPLICIT_PROC_DELETE_RE, "delete"),
    ):
        m = pattern.match(text.strip())
        if not m:
            continue
        name = m.group(1).strip().rstrip(".!?")
        if not name or len(name) < 3:
            continue

        # `_NAMES_AN_OBJECT` rather than "any intent pre_route names", and the
        # honest note is that the two are **behaviourally identical here
        # today**: every `delete X` / `edit X` phrasing `pre_route` recognises
        # happens to be object-naming, so no input distinguishes them. The
        # narrow form is kept because it is the same rule as the execution path
        # in `_weak_trigger_yields`, where the distinction *is* live
        # (`open scratchpad` routes to `computer_task` and must not yield), and
        # two doors applying one rule differently is how they drift apart.
        #
        # No `!= "manage_procedure"` guard: it looked necessary and is dead.
        # `pre_route` never answers `manage_procedure` for these inputs --
        # `regex_router.match_procedure_command` handles the explicit
        # "... procedure" wording and runs first -- so the guard could not fire,
        # and an untestable branch is worse than no branch.
        competing = regex_router.pre_route(text)
        if competing is not None and competing.intent in _NAMES_AN_OBJECT:
            logger.info(
                f"[PROC-MGMT] Implicit {action} on {name!r} yields to "
                f"{competing.intent}"
            )
            return None

        proc = procedures.find_by_name_or_trigger(name)
        if proc:
            logger.info(f"[PROC-MGMT] Implicit {action} → '{proc['trigger']}'")
            return IntentResult(
                intent="manage_procedure", response=text,
                params={"action": action, "name": name},
            )
    return None


# ─── Teach trigger patterns ──────────────────────────────────────────────────

_TEACH_PATTERNS = [
    re.compile(r"(?:let me |i want to |i'll )?teach you (?:how to |to )?(.+)", re.IGNORECASE),
    re.compile(r"(?:let me |i'll )?show you how to (.+)", re.IGNORECASE),
    re.compile(r"create (?:a )?procedure (?:for |to )?(.+)", re.IGNORECASE),
    re.compile(r"new procedure (?:for |to )?(.+)", re.IGNORECASE),
]


def _match_teach_trigger(text: str) -> str | None:
    """
    Return the name_seed if text matches a teach trigger, else None.
    Strips leading filler words (and, so, ok, hey, …) before matching so
    STT artifacts like "and let me teach you…" are handled correctly.
    """
    raw     = text.strip()
    cleaned = re.sub(r'^(?:and|so|okay|ok|hey|uh|um|well|now|alright)\s+',
                     '', raw, flags=re.IGNORECASE)
    for pat in _TEACH_PATTERNS:
        for candidate in (cleaned, raw):
            m = pat.fullmatch(candidate) or pat.match(candidate)
            if m:
                seed = m.group(1).strip().rstrip(".!?").strip()
                if seed and len(seed) >= 3:
                    return seed
    return None


def _match_batch_teach(text: str) -> tuple[str, str] | None:
    """
    Detect a multi-line batch teach input. The first line must match a teach
    trigger and at least one subsequent line must exist as a step.
    Returns (name_seed, body) or None.
    """
    lines = text.strip().splitlines()
    if len(lines) < 2:
        return None
    seed = _match_teach_trigger(lines[0])
    if not seed:
        return None
    body = "\n".join(lines[1:])
    return (seed, body)


# ─── Which turn sources are a person at this machine ─────────────────────────

_LOCAL_SOURCES: frozenset[str] = frozenset({"stt", "chat"})


async def _extract_and_store_facts(transcription: str) -> int:
    """Pull personal facts out of a turn and store them. Returns how many.

    §17.P9: this existed twice, once on each response path, and the copies had
    already drifted. The streaming one never reported back, so
    `personality.process_turn` was told no facts were learned on the very path
    where facts are learned -- see `_note_personality`.

    **Provenance is `single_inference`, and that is a deliberate demotion from
    what the string used to imply.** The value was written `source=
    "conversation"`, which reads like "the user said it". The user did say
    something; a *model* decided which part of it was a fact, what to call the
    key, and what the value was. That is an inference over the user's words,
    not the words themselves -- and D3's rule is that an unverifiable model
    claim is a single inference whatever it is labelled. Nothing gates facts by
    provenance yet, so this changes no behaviour today; it stops the store
    asserting something it cannot support on the day something does.
    """
    from .core.provenance import Provenance

    facts = await llm.extract_facts(transcription)
    for fact in facts:
        memory_type = await llm.ask_for_memory_type(fact["key"], fact["value"])
        memory.save_typed_fact(
            key=fact["key"],
            value=fact["value"],
            source=Provenance.SINGLE_INFERENCE.value,
            memory_type=memory_type,
        )
        logger.info(
            f"[MEMORY] Extracted fact: {fact['key']}={fact['value']} "
            f"(type={memory_type})"
        )
    # Logged even at zero, and that is the point: the only line this emitted
    # before was per-fact, so "found nothing" and "never ran" looked identical
    # in the log. Verifying the streaming path meant inferring it from an LLM
    # response line and a timestamp -- which is not evidence, it is a guess
    # with good manners.
    logger.info("[MEMORY] Fact extraction: %d stored", len(facts))
    return len(facts)


async def _planner_llm_text(prompt, **kwargs) -> str:
    """`llm_func` for the plan runner: plain text, not an `LLMResult`.

    The same adapter `da_handlers._llm_text` is, defined here because `brain`
    is called from this module and reaching into `actions` for a private
    helper to hand back down would be a stranger arrangement than four lines.
    """
    from . import llm as _llm_module
    result = await _llm_module.get_llm_response(prompt, **kwargs)
    return result.text

"""Sources that mean "someone is physically at this keyboard or microphone".

Spelled as a literal allow-list, never as `!= "studio"`. Two things hang off
it and both must fail closed on a source nobody has added yet: whether TENKA
speaks the answer out loud in the operator's room, and whether she reopens the
microphone for a follow-up. `_grants_for_item` hands an `stt` item the full
local grant set, so "may this turn reopen the microphone" is the same question
as "may this turn mint full local privilege" -- and the answer for an unknown
source has to be no.

`"studio"` is deliberately absent even though desktop Studio runs on this
machine: it arrives over HTTP, and the slash-command branch already refuses it
on exactly that reasoning.
"""


# ─── Pending Handler Table ───────────────────────────────────────────────────
# The dispatcher in process_text_from_queue() walks this in order; the first
# handler that returns non-None owns the turn. Registering a pending state in
# actions/__init__.py is NOT enough — a handler missing from this table is
# simply never called, and its state silently expires. Module-level (not
# function-local) so tests can assert every exported handle_pending_* is here.
#
# Each entry:
#   (handler_func, log_label, memory_intent, needs_bridge, capability, state)
#
# The fifth column is what the handler's *effect* costs, and the dispatch loop
# skips any row the turn's grants do not cover. It is a column rather than a
# lookup keyed off memory_intent for two reasons: six of the rows name a
# pending-only label that is not an intent at all, and memory_intent is a
# storage label — overloading it as a permission declaration would couple two
# unrelated things and make the next handler's capability an accident rather
# than a decision. Adding a row without one is a ValueError on the loop's
# unpack, and tests/test_6a5_predispatch_gate.py names it earlier than that.
#
# The reasoning per row, since none of it is obvious from the name:
#   DESTRUCTIVE / FILE     — confirm a delete, pick a search hit → FILES, the
#                            same capability `file_task` itself costs.
#   CAMERA / FACE          — the camera and the face database → SCREEN.
#   OAUTH / DEVICE_AUTH    — these paste provider client secrets and pair
#                            third-party accounts into the machine's own
#                            credential store. That is reconfiguring the
#                            machine, not using it → SYSTEM_CONTROL, the same
#                            reasoning `enroll_voice` carries.
#   MESSAGING (both)       — disambiguation *retries the original send*, so
#                            both rows end in messaging_bridge driving an app
#                            → EXECUTE.
#   INCOMING               — reads the owner's received messages back into the
#                            transcript → RECALL, the read capability. A
#                            device that holds RECALL can already read the
#                            transcript, so this is consistent, not a hole.
#   KNOWLEDGE              — approves storing a fact → CHAT_SEND, matching
#                            `store_memory`.
#   MONITOR / BACKUP       — `manage_monitor` / `manage_backup` → EXECUTE.
#   WEBINTEL               — a yes sends pieces of a watched page's files to
#                            a model → EXECUTE, what `web_intelligence` costs.
#                            The state is also `live_only`: see the loop.
#   OFFER                  — answers a proactive offer. Its only effect is to
#                            replay the offer's `action_text` as this turn
#                            (`Replay`), which dispatch then charges for what
#                            the action costs. So the row decides only who may
#                            say "yes" → CHAT_SEND: the lowest capability that
#                            still excludes a device that cannot talk to her.
#
# The sixth column is the PendingState the handler reads, and it exists so the
# dispatch loop can ask *who armed this* before it lets a caller answer it
# (KI-13). It is the state object rather than its name for the same reason the
# fifth column is a Capability rather than a string: a typo is an ImportError
# at startup instead of a lookup that silently matches nothing and a check
# that silently passes. Deriving it from the handler's name was the
# alternative and it is wrong -- `handle_pending_incoming_message` reads
# `pending_incoming_messages`, so the derivation is already broken on row nine
# and would fail open exactly where nobody looks.
#
# THE INVARIANT THAT COLUMN DEPENDS ON: the loop reads `state.active` *before*
# calling the handler, so a handler that arms its own state on finding it
# inactive is exempt from the loop's check by construction -- the state is
# False at the only moment anyone looks, and the owner is recorded a frame
# later. Row ten does arm lazily and cannot stop: its proposal is produced
# deep inside a code_executor run and arming it there suspends running plans
# and stalls announcements (see `retry._queue_knowledge_proposal`).
#
# So the rule is not "never arm lazily". It is: **a handler may arm its own
# state lazily only if it arms with a principal carried from the work that
# created the question -- never the ambient one -- and checks ownership itself
# before treating the message as an answer.** Row ten does both. Without them
# a device saying "yes" to something else could walk the table and have row
# ten turn it into a write to the operator's knowledge base.
# `tests/test_6b_principal.py::test_a_lazily_arming_handler_carries_an_owner_and_checks_it`
# enforces both halves; the behavioural half is
# `test_a_foreign_yes_cannot_write_a_knowledge_entry`.

from .actions import (
    handle_pending_destructive, handle_pending_camera_settings,
    handle_pending_forget_face, handle_pending_file_search,
    handle_pending_oauth_setup, handle_pending_device_auth,
    handle_pending_messaging_disambig, handle_pending_messaging_send,
    handle_pending_incoming_message, handle_pending_knowledge_approval,
    handle_pending_egress_confirm,
    handle_pending_monitor_disambig, handle_pending_backup_confirm_phrase,
    handle_pending_backup_oauth, handle_pending_backup_unlock_phrase,
    handle_pending_backup_restore_phrase, handle_pending_offer,
    handle_pending_web_snippet,
)
from .actions import (
    pending_destructive as _s_destructive,
    pending_camera_settings as _s_camera_settings,
    pending_forget_face as _s_forget_face,
    pending_file_search as _s_file_search,
    pending_oauth_setup as _s_oauth_setup,
    pending_device_auth as _s_device_auth,
    pending_messaging_disambig as _s_messaging_disambig,
    pending_messaging_send as _s_messaging_send,
    pending_incoming_messages as _s_incoming_messages,
    pending_knowledge_approval as _s_knowledge_approval,
    pending_egress_confirm as _s_egress_confirm,
    pending_monitor_disambig as _s_monitor_disambig,
    pending_backup_confirm_phrase as _s_backup_confirm_phrase,
    pending_backup_oauth as _s_backup_oauth,
    pending_backup_unlock_phrase as _s_backup_unlock_phrase,
    pending_backup_restore_phrase as _s_backup_restore_phrase,
    pending_offer as _s_offer,
    pending_web_snippet as _s_web_snippet,
)

_PENDING_HANDLERS = [
    (handle_pending_destructive,        "DESTRUCTIVE",  "file_task",          False, Capability.FILES,          _s_destructive),
    (handle_pending_camera_settings,    "CAMERA",       "camera_look",        False, Capability.SCREEN,         _s_camera_settings),
    (handle_pending_forget_face,        "FACE",         "forget_face",        False, Capability.SCREEN,         _s_forget_face),
    (handle_pending_file_search,        "FILE",         "file_task",          False, Capability.FILES,          _s_file_search),
    (handle_pending_oauth_setup,        "OAUTH",        "oauth_setup",        True,  Capability.SYSTEM_CONTROL, _s_oauth_setup),
    (handle_pending_device_auth,        "DEVICE_AUTH",  "device_auth",        True,  Capability.SYSTEM_CONTROL, _s_device_auth),
    (handle_pending_messaging_disambig, "MESSAGING",    "messaging_disambig", True,  Capability.EXECUTE,        _s_messaging_disambig),
    (handle_pending_messaging_send,     "MESSAGING",    "messaging_send",     False, Capability.EXECUTE,        _s_messaging_send),
    (handle_pending_incoming_message,   "INCOMING",     "incoming_message",   False, Capability.RECALL,         _s_incoming_messages),
    (handle_pending_knowledge_approval, "KNOWLEDGE",    "knowledge_approval", True,  Capability.CHAT_SEND,      _s_knowledge_approval),
    (handle_pending_egress_confirm,     "EGRESS",       "egress_confirm",     False, Capability.EXECUTE,        _s_egress_confirm),
    (handle_pending_monitor_disambig,   "MONITOR",      "manage_monitor",     False, Capability.EXECUTE,        _s_monitor_disambig),
    (handle_pending_backup_confirm_phrase, "BACKUP",    "manage_backup",      False, Capability.EXECUTE,        _s_backup_confirm_phrase),
    (handle_pending_backup_oauth,       "BACKUP",       "manage_backup",      False, Capability.EXECUTE,        _s_backup_oauth),
    (handle_pending_backup_unlock_phrase, "BACKUP",     "manage_backup",      False, Capability.EXECUTE,        _s_backup_unlock_phrase),
    (handle_pending_backup_restore_phrase, "BACKUP",    "manage_backup",      False, Capability.EXECUTE,        _s_backup_restore_phrase),
    (handle_pending_offer,              "OFFER",        "proactive_offer",    False, Capability.CHAT_SEND,      _s_offer),
    (handle_pending_web_snippet,        "WEBINTEL",     "web_intelligence",   False, Capability.EXECUTE,        _s_web_snippet),
]


# ─── What the OWNER hears when something else reached for her question ───
_FOREIGN_ATTEMPT_NOTICE = (
    "By the way, something else tried to answer that. I ignored it."
)
"""Appended to the owner's own answer when a non-owner reached for her pending
state first (KI-13).

Aimed at the owner, not the intruder, and that direction is the whole point.
KI-13 asks for a mismatch to be loud "so the operator sees that something else
tried to answer" -- a sentence delivered to whoever tried is loud in the one
conversation that already knows, and silent in the one that needs to hear it.
The non-owner's turn is skipped rather than refused (see the dispatch loop), so
this is the only channel the fact travels on; `PendingState` parks it and the
owner collects it on her next answer.

It is spoken, so: under 120 characters, no paths, no error codes, and it never
names the device that tried. "Something else" is deliberate -- the operator
needs to know her confirmation was reached for, and naming the reacher would
turn one leak into two.

Delivered **only to `LOCAL_PRINCIPAL`**. `owned_by` is symmetric, so a device
can own a pending state, and telling a device owner whether anyone else spoke
during its window is a presence oracle about the operator that anyone holding
a pairing can query on demand by arming a long confirmation. The operator is
the audience KI-13 names; she is also the only one who can be told this
without it becoming the next finding.
"""


def _with_foreign_notice(state, label: str, principal: "str | None",
                         resp: str) -> str:
    """The owner's answer, plus word that somebody else reached for her
    question. Drains the count, so she is told once; only the local principal
    is told (see the dispatch loop for why)."""
    foreign = state.take_foreign_attempts()
    if foreign:
        logger.warning(
            f"[{label}] {foreign} foreign answer attempt(s) "
            f"while this state was armed")
        if principal == _actions_module.LOCAL_PRINCIPAL:
            resp = f"{resp} {_FOREIGN_ATTEMPT_NOTICE}"
    return resp


# ─── What a caller hears when a control skipped this turn ────────────────
_SECURITY_SKIP_FALLBACK = (
    "I'm not sure what you're asking. Could you try rephrasing that?"
)
"""The reply for a turn the pending-handler chain skipped (a foreign answer,
or a capability shortfall — see `_security_skip_this_turn` in the dispatch
loop) while the state it would have answered is still armed, on a turn
nothing else claimed.

Live-tested defect this closes: a session where "cancel" was skipped by the
foreign-answer control, fell through to the small_talk/unknown branch, and
that branch's LLM call — built from `_build_conversation_messages()`, which
carries no signal that an answer never landed — invented "the deletion...
has been cancelled" from conversational context alone. The state was still
armed. Deliberately identical to `handle_unknown`'s own fallback
(`actions/simple.py`) rather than a bespoke sentence, because two properties
have to hold at once and this is the only text found that satisfies both:

- MUST NOT claim a state change that did not happen — inventing one is
  exactly the defect above.
- MUST NOT disclose that anything is pending — the skip itself is silent by
  design (see the dispatch loop's comments on why a refusal is not used
  here) specifically so a caller who cannot answer a confirmation cannot
  learn one exists. "That's still waiting on someone else" would leak
  precisely that to a caller the skip was built to keep in the dark.

An ordinary "I didn't understand you" is true either way: whether the
caller's message really was an attempt to answer, or had nothing to do with
the pending state at all. The alternative — feeding the LLM a note that a
skip happened — was rejected: CLAUDE.md rule 11 asks for the false claim to
be made unreachable, not merely discouraged, and a prompt addition is still
a suggestion the model can talk past. This is a code branch that never lets
the LLM see the turn.
"""


# ─── Wake Word Listener (global reference) ───────────────────────────────────

_wake_listener: WakeWordListener | None = None

# ─── Session Continuity (set during startup in _run_async) ───────────────────

_session_resume_context: str = ""


# ─── Pipeline ────────────────────────────────────────────────────────────────


async def run_pipeline(bridge: UnityBridge, from_wake_word: bool = False):
    """
    Run the STT part of the pipeline:
      Mic → STT → Queue

    Args:
        from_wake_word: If True, this was triggered by wake word detection.
                        Affects speaker verification behavior.
    """
    # Pause wake word detection during the pipeline (avoid double triggers)
    if _wake_listener:
        _wake_listener.pause()

    try:
        # Tell Unity we're "thinking"
        await bridge.send_command("play_animation", name="thinking")

        # Step 1: STT — stop recording and transcribe
        audio = recorder.stop()

        # Parallel speaker verification + transcription
        # ECAPA runs in ~50-100ms, Whisper in ~300-500ms.
        # Running in parallel means verification is "free" — hidden by Whisper latency.
        if config.SPEAKER_VERIFY_ENABLED and speaker_verify.is_enrolled():
            _stt_start = _time.monotonic()
            sv_result, transcription = await asyncio.gather(
                asyncio.to_thread(speaker_verify.verify, audio),
                asyncio.to_thread(transcribe, audio),
            )
            _stt_ms = int((_time.monotonic() - _stt_start) * 1000)

            if not sv_result["is_owner"]:
                logger.info(
                    f"[SV] Rejected unknown speaker in pipeline "
                    f"(score={sv_result['score']:.3f}, "
                    f"threshold={sv_result['threshold']:.3f}, "
                    f"method={sv_result['method']})"
                )
                # Silent discard — regardless of source
                if _wake_listener:
                    _wake_listener.resume()
                return
        else:
            _stt_start = _time.monotonic()
            transcription = await asyncio.to_thread(transcribe, audio)
            _stt_ms = int((_time.monotonic() - _stt_start) * 1000)

        if not transcription.strip():
            logger.warning("No transcription received")
            await tts.speak("I didn't catch that. Could you try again?", bridge)
            if _wake_listener:
                _wake_listener.resume()
            return

        # Instead of processing directly, push to queue
        _input_queue.put(("stt", transcription, _stt_ms))

    except Exception as e:
        logger.error(f"STT Pipeline error: {e}", exc_info=True)
        try:
            await tts.speak("Sorry, something went wrong with recording.", bridge)
        except Exception:
            pass
        if _wake_listener:
            _wake_listener.resume()


# ─── Pipeline Processing ────────────────────────────────────────────────────────


def _publish_turn_status(source: str, phase: StatusPhase) -> None:
    """Bracket a remote-sourced turn with a lifecycle status transition.

    Studio settles a live turn on a *quiet window of status frames*: every
    frame re-arms a timer (`hooks/useEventStream.ts`), a terminal phase
    starts the window, and `settleLiveTurn()` then re-reads the transcript
    and renders the reply. Nothing on that wire names a turn or a
    conversation, so the frames themselves are the only end-of-turn signal a
    remote pane has -- `POST /v1/chat` is 202 Accepted with no body, and this
    function's return value never leaves the process.

    Until now the only producer on an ordinary chat turn's path was
    `tts.speak()`, and only incidentally: `SPEAKING` on entry, `IDLE` on
    exit (io/audio/tts.py). So every branch of this pipeline that *answers
    without speaking* left a Studio caller's pane pending forever -- no
    reply rendered, composer stuck on "stop" -- which is exactly what
    exempting the "studio" source from speech turned into a visible bug.
    Bracketing the turn here, rather than patching whichever branch was
    reported, is what makes the whole class impossible: the pair fires
    however the turn exits, including through routes nobody has written yet.

    Both ends are needed; one terminal frame is not enough. `StatusBroadcaster
    .set()` drops an event identical to the previous one, and a bare `IDLE`
    with default fields is precisely the resting state every completed turn
    already leaves behind -- so a lone closing frame would be silently
    swallowed in the common case (a refusal typed right after any normal
    turn). The opening `THINKING` both tells the pane she picked the turn up
    and guarantees the closing `IDLE` is a real transition rather than a
    duplicate.

    `detail` is left empty deliberately. The field is RECALL-class and
    blanked per-socket (`io/api/events.py`), so anything put there is
    invisible to an observe-only device -- a signal half the clients cannot
    see is not the one to hang end-of-turn on. And a refusal sentence is
    content, not status: it already reaches the pane as a transcript
    message, so echoing it here would render it twice for a device that may
    read it and as an empty pill for one that may not. `stt.py` publishes
    `LISTENING, detail=""` for the same reason -- a pure lifecycle
    transition describes her, not what was said.

    Local sources are deliberately untouched. The desktop overlay reads the
    same bus but has no settle model -- it renders whatever pill the running
    handler publishes -- so a second producer on every voice turn would buy
    nothing and risk a spurious "Done" flash on transitions that did no work.
    """
    if source != "studio":
        return
    try:
        status.set(phase)
    except Exception:
        # The contract every other producer honours (see stt.py, tts.py):
        # the status bus must never take down the turn it describes.
        pass


async def process_text_from_queue(source: str, transcription: str, bridge: UnityBridge,
                                  stt_ms: int | None = None,
                                  grants: "frozenset[Capability] | None" = None,
                                  principal: "str | None" = None,
                                  raise_context: "_actions_module.RaiseContext | None" = None,
                                  at_this_machine: bool = False):
    """Install this turn's authority, then run the pipeline under it.

    The three contextvars used to be installed here by hand, in a sequence
    whose order carries an argument an adversarial review had to find twice
    (see `brain/turn.py`). Four sites installed them; this was the fourth and
    the only one that had the order right. They now all call one
    implementation, so there is one ordering rather than four agreeing by
    inspection.

    Nothing else moved. `_turn_pipeline` below is the same function it was,
    with the same `_gate` closure, the same `_respond` helper and the same
    pre-dispatch region -- travelling as a unit, because `_respond`'s three
    properties (record the turn under the session id, speak only to a local
    source, reopen the microphone only for a local source) were three separate
    defects with one fix, and separating them again reopens all three.

    `grants` is what the caller driving this turn is allowed to ask for.
    `None` means "nobody said", and `actions.execute()` refuses everything in
    that state -- it is not a synonym for the local full set. Callers that
    know the answer state it; `_grants_for_item` is the one that decides for
    a queued item.

    `principal` is *who* that caller is, and it fails closed the same way:
    `None` means "nobody said", it owns no pending state, and a turn carrying
    it can answer no confirmation. `_principal_for_item` decides for a queued
    item. The pair is what closes KI-13 -- grants say what a caller may do,
    the principal says whose question it may answer, and 6a.5 could only ask
    the first.

    `raise_context` is what a refusal needs to say whether a raise at the
    keyboard would fix it: what the caller was issued, and what this
    transport's `raisable` literal holds. Unlike `grants`/`principal`, `None`
    degrades rather than refuses -- `_refuse` falls back to its original,
    generic sentence when no context was ever installed. `_raise_context_for_item`
    decides for a queued item.

    `at_this_machine` says the person asking is at this machine (voice, the
    console, Studio on the loopback listener). It is not authority: it decides
    only whether the turn's one dispatch may read as live
    (`core.principal.live_turn`). Default False; `_at_this_machine_for_item`
    decides for a queued item.
    """
    from .brain.turn import run_turn as _run_turn

    global _last_voice_turn_ts
    if source == "stt":
        _last_voice_turn_ts = _time.time()

    # A question armed in this turn is asked by this turn's reply or not at
    # all; it may not borrow another turn's (`UiBus.turn`).
    async def _work():
        result = await _turn_pipeline(source, transcription, bridge, stt_ms,
                                      at_this_machine=at_this_machine)
        if not isinstance(result, Replay):
            return result
        # An accepted offer: the same turn again, now with the offered text,
        # under the authority already installed -- never a fresh install, and
        # never more than once. Never live: the words are the model's, so
        # what they ask for is not something the person named.
        again = await _turn_pipeline(source, result.text, bridge, None,
                                     replayed=True, at_this_machine=False)
        if isinstance(again, Replay):
            logger.warning("[OFFER] A replayed turn asked to replay again; dropped")
            return None
        return again

    # A Stop pressed from here on silences what this turn says.
    _mark_token = _playback.turn_mark.set(_playback.mark())
    _written_token = written_turn.set(source == "chat")
    try:
        with ui_bus.turn():
            return await _run_turn(
                grants=frozenset() if grants is None else grants,
                principal=principal,
                raise_context=raise_context,
                work=_work,
                label=f"pipeline:{source}",
            )
    finally:
        _playback.turn_mark.reset(_mark_token)
        written_turn.reset(_written_token)


async def _turn_pipeline(source: str, transcription: str, bridge: UnityBridge,
                         stt_ms: int | None = None, replayed: bool = False,
                         at_this_machine: bool = False):
    """
    Run Intent → Policy → Action/LLM → TTS → Unity animations

    Called only by `process_text_from_queue` above, which is what installs the
    authority every branch in here consults. Split out rather than nested in a
    closure so the two AST sweeps that walk this region keep walking real
    statements: a nested body would put the pre-dispatch `try:` one level
    deeper than they look, which is KI-32's vacuity exactly -- the sweep would
    find a shorter region, or none, and pass.

    `grants` is what the caller driving this turn is allowed to ask for.
    `None` means "nobody said", and `actions.execute()` refuses everything in
    that state -- it is not a synonym for the local full set. Callers that
    know the answer state it; `_grants_for_item` is the one that decides for
    a queued item.

    `principal` is *who* that caller is, and it fails closed the same way:
    `None` means "nobody said", it owns no pending state, and a turn carrying
    it can answer no confirmation. `_principal_for_item` decides for a queued
    item. The pair is what closes KI-13 -- grants say what a caller may do,
    the principal says whose question it may answer, and 6a.5 could only ask
    the first.

    `raise_context` is what a refusal needs to say whether a raise at the
    keyboard would fix it: what the caller was issued, and what this
    transport's `raisable` literal holds. Unlike `grants`/`principal`, `None`
    degrades rather than refuses -- `_refuse` falls back to its original,
    generic sentence when no context was ever installed. `_raise_context_for_item`
    decides for a queued item.
    """
    global _turn_counter
    from . import session as session_mod
    # Is this message a secret -- either the answer to a question that asked
    # for one, or recognisably one on its own? Asked before anything can record
    # it. `_recorded` is the only spelling of the text that may be logged or
    # stored.
    _sensitive = sensitive_input.is_sensitive(
        transcription, _actions_module.current_principal.get())
    _recorded = sensitive_input.PLACEHOLDER if _sensitive else transcription
    # `replayed`: this pass runs an accepted offer's action text. The words are
    # the model's, so the stored row is marked and never reads as user voice,
    # and nothing below learns from them (facts, the graph, personality,
    # preference corrections). Every check still runs as on any other turn.
    if replayed and not _sensitive:
        _recorded = f"{REPLAY_MARKER} {transcription}"
    _tracker = _telemetry.TurnTracker(
        session_id=session_mod.get_current_session_id(),
        input_modality="voice" if source == "stt" else "text",
        transcript=_recorded,
    )
    _tracker.latency_stt_ms = stt_ms
    _tracker_token = _telemetry.set_current_tracker(_tracker)
    # This turn's note of whether it is kept out of model history
    # (`private_output.keep_out_of_history`). Reset in the `finally` below.
    _history_token = _private_output.begin_turn_history()
    # The turn's Task, opened at dispatch and closed in the `finally` below.
    # `None` for every turn that never dispatches -- slash commands, teaching,
    # small talk, a policy refusal -- and for a dispatch whose Task could not be
    # created. See `brain/task_store.py` for why creation never gates.
    _task = None
    # Same token pattern as the tracker above, and reset in the same
    # `finally`. Every intent this turn dispatches -- including the ones a
    # planner step re-enters with -- is checked against this set.
    _t0_intent = _time.monotonic()

    # Pause wake word detection during execution
    if _wake_listener:
        _wake_listener.pause()

    # The three authority contextvars are installed by the caller, through
    # `brain/turn.py:run_turn`, and reset in its `finally`. The order they go
    # in is the contract and the argument for it is written there; it is not
    # repeated here, because a copy of an argument is a copy that can drift.
    #
    # What this function must not do is install them again. A second install
    # inside the region would take a second token, and the outer reset would
    # then restore the *inner* value -- leaving a turn's grants live in the
    # queue consumer's context after the turn ended, which is the exact
    # failure the ordering exists to prevent, reintroduced from the other end.
    # `tests/test_brain_turn_pipeline.py` asserts there is one install site.

    try:
        # ─── The pre-dispatch gate ───────────────────────────────────────
        # `actions.execute()` checks a turn's grants immediately before it
        # resolves a handler, and that is the only site in the tree that
        # resolves one. It is still not the only site that produces an
        # *effect*: everything between here and `execute_action(...)` below
        # can teach a procedure, replay one, flip speaker verification, kill
        # the process, or drive a pending confirmation, and every one of
        # those used to `return` before the gate was ever reached.
        #
        # This closure is what a branch calls to say "what I am about to do
        # costs `required`". It answers with `actions.capability_refusal` --
        # the same predicate `execute()` uses, reading the same contextvar --
        # so there is one source of truth about this turn's grants rather
        # than one per door. It returns True when the branch must not run,
        # so a call site reads:
        #
        #     if await _gate(Capability.EXECUTE, "shutdown", "shutdown"):
        #         return
        #
        # `tests/test_6a5_predispatch_gate.py` walks this function's AST and
        # fails if any branch that returns before dispatch calls neither this
        # nor `capability_refusal` directly. That test, not this comment, is
        # what stops the next branch reopening the hole.
        #
        # Not every branch refuses. One that the *caller* asked for refuses
        # and says so; one that answers state the caller did not arm (the
        # teaching session, the pending chain) skips silently instead, by
        # consulting `capability_refusal` in its own condition -- refusing
        # there would both hijack a reply that should get an ordinary turn
        # and disclose that a confirmation is waiting.
        async def _respond(text: str, mem_intent: str,
                           emotion: str = "neutral") -> None:
            """Deliver a pre-dispatch branch's answer to whoever asked for it.

            Three defects in this region had one shape, and this is their one
            fix.

            *It always records the turn, under the session id.* Studio settles
            a turn by re-reading the transcript
            (`LiveChatRuntime.conversation()` -> `memory.get_recent`), never
            from this function's return value -- `POST /v1/chat` is 202 with no
            body. Four branches here saved under `date.today().isoformat()`
            instead of the session id, which reads as "saved" and renders as
            "the turn vanished"; three saved nothing at all.

            *It speaks only to a local source.* A remote device that can make
            the local speaker talk on demand has a standing way to interrupt
            the owner's room from off the machine.

            *It reopens the microphone only for a local source.* This is the
            serious one. `_finish_turn` runs `_follow_up_listen()`, which runs
            `record_until_silence()` and re-queues the result as
            `("stt", ...)`, and `_grants_for_item` hands an `stt` item the
            FULL local grant set. A remote message that merely matched the
            teach-trigger regex therefore opened the microphone and turned the
            next thing said in the room into a fully privileged turn. Remote
            hot mic and remote-to-local escalation in one move. `_finish_turn`
            refuses non-local sources itself as well; this is the near half of
            that pair.
            """
            memory.save_turn(_recorded, mem_intent, text,
                             session_mod.get_current_session_id())
            if source in _LOCAL_SOURCES:
                await tts.speak(text, bridge, emotion=emotion)
                await _finish_turn(bridge, source)

        async def _gate(required: Capability, branch: str,
                        mem_intent: str) -> bool:
            refusal = _actions_module.capability_refusal(required)
            if refusal is None:
                return False
            logger.info(
                f"[GATE] Refused pre-dispatch branch {branch!r}: "
                f"needs {required.value}"
            )
            await _respond(refusal, mem_intent, "calm")
            _tracker.intent_detected = branch
            _tracker.action_outcome = "refused"
            _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
            return True

        # ─── Whose questions this turn may answer ────────────────────────
        # Bound once, read at both pending answer sites (the teaching session
        # and the dispatch chain), so the two cannot drift into asking the
        # question differently. `None` -- "nobody said" -- owns nothing; see
        # `PendingState.owned_by` and core/principal.py.
        _principal = _actions_module.current_principal.get()

        # ─── A secret takes none of the ordinary pipeline ────────────────
        # Everything below either records the text or hands it to something
        # that does: the log, the subtitle, procedure and shortcut matching,
        # the intent model (off this machine), the topic tracker, the other
        # pending handlers. So this turn goes to the handler that asked, if the
        # caller has one open, and nowhere else. It ends here either way.
        if _sensitive:
            logger.info(f"Input ({source}): {sensitive_input.PLACEHOLDER}")
            if source in _LOCAL_SOURCES:
                ui_bus.user_said(sensitive_input.PLACEHOLDER)
            _publish_turn_status(source, StatusPhase.THINKING)
            await bridge.send_command(
                "show_subtitle", text=f"You: {sensitive_input.PLACEHOLDER}")
            resp, mem_intent = None, "unknown"
            for handler, label, row_intent, needs_bridge, required, state \
                    in _PENDING_HANDLERS:
                if not (state.sensitive_input and state.active
                        and state.owned_by(_principal)):
                    continue
                # Refused rather than skipped: the caller armed this state, so
                # there is nothing to disclose, and a skip would fall through.
                if await _gate(required, "sensitive_input", row_intent):
                    return
                mem_intent = row_intent
                resp = await (handler(transcription, bridge) if needs_bridge
                              else handler(transcription))
                if resp is not None:
                    resp = _with_foreign_notice(state, label, _principal, resp)
                    _tracker.action_dispatched = f"pending_{label.lower()}"
                break
            answered = resp is not None
            if not answered:
                resp = (
                    "That looks like a recovery phrase. Say 'unlock backup' "
                    "or 'restore backup' first."
                    if sensitive_input.looks_secret(transcription)
                    else "That question expired. Ask me again.")
            _tracker.intent_detected = mem_intent
            _tracker.action_outcome = "success" if answered else "skipped"
            mood, resp = llm.parse_emotion_tag(resp)
            if source in _LOCAL_SOURCES:
                await tts.speak(resp, bridge, emotion=mood or "neutral")
            # A restore has already closed the database; see the pending chain.
            from .core import shutdown_signal
            if shutdown_signal.is_requested():
                await _finish_turn(bridge, source)
                _shutdown_event.set()
                return
            memory.save_turn(_recorded, mem_intent, resp,
                             session_mod.get_current_session_id())
            from .brain import plan_runner as _plan_runner
            # A plan waits on an answer, so only a handled one resumes it.
            if answered and _plan_runner.has_suspended_plan():
                # One lock for the whole resumed plan, so it does not drop
                # and retake between steps.
                with ui_bus.acting():
                    resumed = await _plan_runner.resume(resp)
                if resumed:
                    _, resumed = llm.parse_emotion_tag(resumed)
                    if source in _LOCAL_SOURCES:
                        await tts.speak(resumed, bridge, emotion="neutral")
                    memory.save_turn("[plan resumed]", "planner", resumed,
                                     session_mod.get_current_session_id())
            await _finish_turn(bridge, source)
            return

        # `!r`, not hand-written quotes. A newline in the text used to end the
        # log line and start a second one that an operator grepping debug.log
        # after an incident would read as a real entry -- attacker-authored
        # text choosing what the audit trail says. repr() escapes the newline
        # to `\n` and keeps the whole thing on one quoted line. redact_secrets
        # is the other half and does not cover this: it removes secrets, not
        # line breaks.
        if source == "stt":
            logger.info(f'Transcription (STT): {redact_secrets(transcription)!r}')
        else:
            logger.info(f'Transcription (Chat): {redact_secrets(transcription)!r}')
        # What was said or typed here, shown in the notch. A remote caller's
        # message is not shown as though someone at this machine sent it.
        if source in _LOCAL_SOURCES:
            ui_bus.user_said(transcription)

        # The turn has begun. See _publish_turn_status: this is a no-op for
        # every local source, and for "studio" it is the frame that replaces
        # what tts.speak() used to provide by accident.
        _publish_turn_status(source, StatusPhase.THINKING)

        await bridge.send_command("show_subtitle", text=f"You: {transcription}")

        # ─── Slash commands (zero-LLM runtime config) ────────────────────
        # Chat input like "/set followup_timer 7" is intercepted here before
        # any teaching / shortcut / intent processing. Voice rarely produces
        # leading "/", so this is effectively console/voice-only in practice
        # -- deliberately, not by accident. `source == "studio"` is the one
        # exception that must never execute: POST /v1/chat requires only
        # CHAT_SEND, and _StudioDispatch.submit() -> this function applies no
        # further check per source. CHAT_SEND is in every /studio pair
        # default grant, so without this refusal a device holding nothing
        # but CHAT_SEND could type "/studio pair evilphone" (or
        # "/studio revoke all confirm", or "/set", or "/reset" -- the whole
        # slash surface, not just pairing) over chat and reach commands that
        # were never gated by the capability system at all. That is the
        # sideways escalation Task 10 closed on POST /v1/pair/code, reopened
        # through a different door. Slash commands stay a console/voice
        # affordance; Studio's own typed routes (Settings, Devices) are
        # where a remote caller's grants actually apply.
        # NOTE: no follow-up listen — config commands aren't conversation.
        # The `finally` block at the bottom of this function resumes the
        # wake listener (and, for "studio", clears _StudioDispatch's busy
        # flag) unconditionally, so bailing out here without _finish_turn()
        # is safe for every source, including studio: calling it would open
        # the local microphone for a follow-up listen off the back of a
        # remote HTTP request, which is a worse problem than the one below.
        if slash_commands.is_slash_command(transcription):
            if source == "studio":
                response = ("Slash commands aren't available through "
                            "Studio's chat -- use its Settings and Devices "
                            "pages for this.")
                outcome = "refused"
                # Studio settles a turn by re-reading the conversation
                # transcript (LiveChatRuntime.conversation() ->
                # memory.get_recent(conversation_id)), not from this
                # function's return value -- POST /v1/chat is 202 Accepted
                # with no body. Without this, the pane kept showing
                # whichever turn was last recorded, paired against a
                # message it had nothing to do with. conversation_id is
                # session_mod.get_current_session_id(), the same id
                # _StudioDispatch.submit() handed back for this turn, so
                # this is the record that id's re-read actually needs --
                # matching how the pending-handler chain below saves a
                # turn, not a new mechanism.
                memory.save_turn(_recorded, "slash_command", response,
                                 session_mod.get_current_session_id())
            else:
                # Depth behind the source check above, not a replacement for
                # it. The source check is the stricter of the two and stays
                # first: it refuses Studio even when the device holds
                # everything, because the slash surface reaches pairing and
                # revocation. This second check is what covers a source that
                # does not exist yet -- the slash surface writes runtime
                # config, which is what PATCH /v1/settings charges
                # SYSTEM_CONTROL for, so it charges the same. Voice and
                # console hold LOCAL_GRANTS, so it never fires today.
                if await _gate(Capability.SYSTEM_CONTROL, "slash_command",
                               "slash_command"):
                    return
                response = slash_commands.handle(transcription)
                outcome = "success"
            if source == "chat":
                # Printed for the console, published for the notch -- once,
                # in full. Voice speaks the first line, and speech publishes
                # what it speaks, so voice is not published here as well. A
                # response that carries something for the console only (a
                # live pair code) says so instead of carrying it.
                print(response)
                ui_bus.reply(slash_commands.notch_text(response),
                             f"slash-{_time.monotonic_ns()}")
            elif source in _LOCAL_SOURCES:
                # Speak a short confirmation only (full help text would be a
                # wall of speech). Truncate and keep the first line.
                #
                # The allow-list, not `!= "studio"`. That spelling was correct
                # about the only remote source that existed and fails open on
                # the next one -- which is the argument
                # `test_local_sources_is_an_allow_list_not_a_studio_denylist`
                # already makes about `_finish_turn`, and this site was not
                # covered by it.
                #
                # Studio is excluded here for the same reason "chat" is:
                # both are text-native channels with their own rendered
                # surface (a console print / Studio's chat pane) rather than
                # a room TENKA talks in. A device holding nothing but
                # CHAT_SEND can already reach this refusal on every failed
                # attempt -- if it also made the local speaker narrate,
                # that device would have a standing way to make TENKA talk
                # in the owner's room on demand. The refusal is still
                # fully visible where it was asked (the Studio pane, via
                # the save above); an owner who wants an audible heads-up
                # on refusals has that logged already through the
                # transcription log line above, without turning every
                # remote probe into a spoken interruption.
                spoken = response.split("\n", 1)[0][:200]
                await tts.speak(spoken, bridge, emotion="neutral")
            _tracker.intent_detected = "slash_command"
            _tracker.intent_source = "regex"
            _tracker.action_outcome = outcome
            _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
            return

        # Sanitize Windows paths in input — raw backslashes break JSON parsing
        # Replace single backslashes with forward slashes for LLM processing
        # The original transcription is preserved for display/memory purposes
        intent_input = transcription.replace("\\", "/")

        # ─── A question about an attachment is only answered ─────────────
        # Ahead of teaching, shortcuts, intent and every handler: what is in a
        # file must have nothing to act through. A question of TENKA's own that
        # this caller still owes an answer comes first, as on any turn.
        if (source == "chat" and isinstance(transcription, attachment.NotchText)
                and not replayed and attachment.held()
                and not (_actions_module.teaching_session.active
                         and _actions_module.teaching_session.owned_by(_principal))
                and not any(state.active and state.owned_by(_principal)
                            for *_, state in _PENDING_HANDLERS)):
            if await _gate(Capability.FILES, "attachment", "small_talk"):
                return
            about = await attachment.answer(transcription, bridge)
            _tracker.intent_detected = "attachment"
            _tracker.action_outcome = "success"
            _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
            # The answer is not stored: stored text is replayed to turns that
            # can act.
            memory.save_turn(f"{about} {_recorded}", "small_talk",
                             "(answered about the attachment)",
                             session_mod.get_current_session_id())
            await _finish_turn(bridge, source)
            return

        # ─── Teaching session (before shortcuts so they can't fire mid-session) ────
        # Skipped, not refused, for a caller without EXECUTE. `teaching_session`
        # is process-global: a session armed at the keyboard would otherwise
        # eat the next message from any paired device and write its words into
        # the operator's procedure. Skipping sends that message through the
        # ordinary pipeline instead and leaves the session waiting for the
        # person who started it.
        _teaching = _actions_module.teaching_session
        if _teaching.active and \
                _actions_module.capability_refusal(Capability.EXECUTE) is None:
            # Answer site one of two, and it follows exactly the same rule as
            # the pending chain below: a non-owner is SKIPPED, never refused.
            #
            # Refusing was the first shape and it was wrong in a direction
            # that has nothing to do with attackers: a session armed from the
            # phone would have refused the person standing at the keyboard.
            # The one at the machine denied by a remote device's open
            # question is a worse outcome than the one being prevented. It
            # also contradicted the capability skip two lines up, whose whole
            # argument is that refusing here discloses that a session is
            # waiting -- and "it could discover that by trying" is no answer,
            # because trying is precisely what just happened.
            #
            # Skipping is safe: the message drops through to ordinary intent
            # classification and reaches only what this caller's own grants
            # allow, while the session stays armed for the person who opened
            # it. The fact that somebody reached for it is not lost -- it is
            # parked on the state and told to the owner below.
            if not _teaching.owned_by(_principal):
                logger.warning(
                    "[TEACH] Foreign answer skipped: session armed by "
                    "another principal")
                _teaching.note_foreign_attempt()
            else:
                from .actions import handle_pending_teaching
                _teach_resp = await handle_pending_teaching(transcription)
                if _teach_resp is not None:
                    # Local principal only -- see the twin in the dispatch
                    # loop below for why a device owner is told nothing: it
                    # would be a presence oracle about the operator.
                    _teach_foreign = _teaching.take_foreign_attempts()
                    if _teach_foreign:
                        logger.warning(
                            f"[TEACH] {_teach_foreign} foreign step "
                            f"attempt(s) while this session was open")
                        if _principal == _actions_module.LOCAL_PRINCIPAL:
                            _teach_resp = (
                                f"{_teach_resp} {_FOREIGN_ATTEMPT_NOTICE}")
                    _teach_emo, _ = llm.parse_emotion_tag(_teach_resp)
                    await _respond(_teach_resp, "teach", _teach_emo or "happy")
                    _tracker.intent_detected = "teaching"
                    _tracker.intent_source = "regex"
                    _tracker.action_outcome = "success"
                    _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
                    return

        # Batch teaching (multi-line paste: first line = teach trigger, rest = steps)
        _batch = _match_batch_teach(intent_input)
        if _batch:
            # EXECUTE, the same capability `manage_procedure` costs. A taught
            # procedure is a stored keystroke/click/app-launch program, and
            # `open cmd` / `type <anything>` / `press enter` all parse. That
            # installing one is inert until it is triggered is not an argument
            # for a weaker capability: the device that installs it is the
            # device that can trigger it, so the pair is one privilege, and
            # the installer is the half that is hardest to notice after the
            # fact. Same reasoning the spec gives for the four `manage_*`
            # intents -- gating the installed thing and not the installer
            # would be theatre.
            if await _gate(Capability.EXECUTE, "batch_teaching",
                           "batch_teaching"):
                return
            from .actions import start_batch_teaching
            _batch_resp = start_batch_teaching(_batch[0], _batch[1])
            await _respond(_batch_resp, "batch_teaching", "happy")
            _tracker.intent_detected = "batch_teaching"
            _tracker.intent_source = "regex"
            _tracker.action_outcome = "success"
            _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
            return

        # Teaching trigger detection (zero LLM cost, enters collecting state)
        _teach_match = _match_teach_trigger(intent_input)
        if _teach_match:
            # Same capability as the batch form above, and it must be: this is
            # the same install reached one line at a time. Leaving it cheaper
            # would just mean the multi-turn route is the one an attacker uses.
            if await _gate(Capability.EXECUTE, "teaching_trigger",
                           "teaching_trigger"):
                return
            from .actions import start_teaching_session
            _opening = start_teaching_session(_teach_match)
            await _respond(_opening, "teaching_trigger", "happy")
            _tracker.intent_detected = "teaching_trigger"
            _tracker.intent_source = "regex"
            _tracker.action_outcome = "success"
            _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
            return

        # ─── Procedure management commands (before execution) ─────────────
        _proc_cmd = regex_router.match_procedure_command(intent_input)

        if not _proc_cmd:
            _proc_cmd = _match_implicit_proc_command(intent_input)

        # ─── Procedure execution (before shortcuts, before intent) ────────
        if not _proc_cmd:
            _proc_match = procedures.match_trigger(intent_input)

            # A WEAK trigger match does not outrank a deterministic intent.
            #
            # This block runs before routing on purpose, so a taught trigger
            # beats the classifier. That is right for a strong match -- the
            # utterance *is* the trigger, or starts with it -- and wrong for a
            # weak one. `contained` means the trigger appeared somewhere, so a
            # one-word trigger claims any sentence containing that word:
            # "schedule the scratchpad procedure every minute" ran the
            # procedure instead of scheduling it, because `scratchpad` was in
            # there and nothing asked whether the sentence was a request to run
            # anything.
            #
            # Resolved by asking `pre_route`, which already knows what
            # "schedule ...", "cancel ... schedule" and "list my monitors" are
            # -- deterministic, no model call, and cheaper than keeping a second
            # opinion about English here. Strong tiers never consult it, so "run
            # scratchpad" still beats the classifier exactly as before.
            #
            # But only for the intents in `_NAMES_AN_OBJECT`, and that
            # restriction is not caution -- it is a regression this would
            # otherwise cause. `pre_route("open scratchpad for me")` answers
            # `computer_task`, and deferring there would try to launch an
            # application called "scratchpad" instead of running the procedure
            # someone taught under that name. Those two are genuinely
            # ambiguous and the procedure should win; the ones below are not
            # ambiguous at all, because in each of them the procedure's name is
            # the *object* of a command about durable state, never the command.
            if _proc_match:
                _competing = _weak_trigger_yields(_proc_match, intent_input)
                if _competing is not None:
                    logger.info(
                        f"[PROC] Weak trigger match '{_proc_match['trigger']}' "
                        f"(tier={_proc_match.get('match_tier')}) yields to "
                        f"{_competing.intent}"
                    )
                    _proc_match = None

            if _proc_match:
                # EXECUTE. `run_procedure` drives `automation.native` and
                # `pyautogui` directly and never re-enters `actions.execute()`,
                # so nothing downstream of this call checks anything. It now
                # checks itself as a backstop too -- this is the boundary, that
                # is the depth.
                if await _gate(Capability.EXECUTE, "procedure", "procedure"):
                    return
                from . import procedure_executor
                logger.info(f"[PROC] Executing '{_proc_match['name']}' ({len(_proc_match['steps'])} steps)")
                # `_detailed` rather than `run_procedure`, for the tracker
                # below. §17.P13: this branch recorded `action_outcome =
                # "success"` unconditionally, whatever the procedure did --
                # a run that halted at step 1 was stored as a success, and
                # `telemetry._maybe_mark_correction` was reading that field to
                # decide whether the user's next utterance was a correction.
                # The spoken text is unchanged: `.text` is byte-identical to
                # what `run_procedure` returns, and it is what gets summarised.
                _proc = await procedure_executor.run_procedure_detailed(
                    _proc_match, transcription)
                _proc_result = _proc.text
                _proc_spoken = await llm.chat(
                    f"Summarize in 1-2 short sentences for voice (friendly, no bullet points): {_proc_result}",
                    task_type="synthesis",
                )
                _proc_emo, _proc_clean = llm.parse_emotion_tag(_proc_spoken)
                await _respond(_proc_clean, "procedure", _proc_emo or "happy")
                _tracker.intent_detected = "procedure"
                _tracker.intent_source = "procedure"
                _tracker.action_dispatched = _proc_match["name"]
                _tracker.action_outcome = _PROC_OUTCOME_TO_TELEMETRY[_proc.outcome]
                _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
                return

        # Step 1b: Shortcut check — skip intent classifier if shortcut matches
        _shortcut_match = shortcuts.match_shortcut(transcription) if not _proc_cmd else None

        # Listen mode toggle (pre-intent, zero LLM cost)
        if config.SPEAKER_VERIFY_ENABLED and not _shortcut_match and not _proc_cmd:
            _sv_lowered = transcription.strip().lower()

            _LISTEN_ALL = [
                "listen to everyone", "let others talk to you",
                "open mic mode", "let anyone talk to you",
            ]
            _LISTEN_OWNER = [
                "only listen to me", "stop listening to everyone",
                "close mic mode", "only respond to me",
            ]

            if any(p in _sv_lowered for p in _LISTEN_ALL):
                # SYSTEM_CONTROL, because `PATCH /v1/settings` charges
                # SYSTEM_CONTROL for the very same runtime-config key. Two
                # doors onto one switch had two different prices, and this was
                # the free one. It is also the worst switch to leave free: with
                # verification off, anyone audible near the machine drives a
                # *voice* turn, and voice carries LOCAL_GRANTS -- so a remote
                # device holding only CHAT_SEND could convert itself into full
                # local privilege via anything that can play sound in the room.
                if await _gate(Capability.SYSTEM_CONTROL, "speaker_verify",
                               "speaker_verify"):
                    return
                speaker_verify.set_listen_to_everyone(True)
                resp = (
                    "[sarcastic] Fine, I'll listen to whoever. "
                    "Don't blame me if some random starts bossing me around."
                )
                parsed_emo, clean = llm.parse_emotion_tag(resp)
                await _respond(clean, "speaker_verify", parsed_emo or "sarcastic")
                _tracker.intent_detected = "speaker_verify"
                _tracker.intent_source = "regex"
                _tracker.action_outcome = "success"
                _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
                return

            if any(p in _sv_lowered for p in _LISTEN_OWNER):
                # The same switch, gated the same way. This direction tightens
                # rather than loosens, so it is not an escalation -- but it
                # still lets a remote caller overwrite a setting the operator
                # chose deliberately, and one switch with two prices depending
                # on which way you push it is how the hole above got missed.
                if await _gate(Capability.SYSTEM_CONTROL, "speaker_verify",
                               "speaker_verify"):
                    return
                speaker_verify.set_listen_to_everyone(False)
                resp = (
                    "[happy] Back to just you and me. "
                    "The way it should be... n-not that I prefer it or anything!"
                )
                parsed_emo, clean = llm.parse_emotion_tag(resp)
                await _respond(clean, "speaker_verify", parsed_emo or "happy")
                _tracker.intent_detected = "speaker_verify"
                _tracker.intent_source = "regex"
                _tracker.action_outcome = "success"
                _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
                return

        _regex_result = None
        if _proc_cmd:
            logger.info(f"[PROC-MGMT] {_proc_cmd.params.get('action')}")
            intent_result = _proc_cmd
        elif _shortcut_match:
            logger.info(f"[SHORTCUT] Matched '{_shortcut_match['trigger']}' → {_shortcut_match['intent']}")
            from .intent import IntentResult
            intent_result = IntentResult(
                intent=_shortcut_match["intent"],
                response=transcription,
                params=_shortcut_match["params"],
            )
        else:
            # Step 1c: Regex pre-router — zero API cost for common commands
            # Web Intelligence's own sentences (`automation/web_intelligence/
            # route.py`): "forget what you sent" before the memory rules can
            # take it, and a question about the watched tab before the
            # classifier, which cannot know one is being watched. Only at this
            # machine: whether one is taken says whether a watch is running.
            from .automation.web_intelligence import route as _webintel_route
            from .intent import IntentResult
            if _webintel_route.forgets_sent(intent_input,
                                            at_this_machine=at_this_machine):
                _regex_result = IntentResult(
                    intent="web_intelligence", response=transcription,
                    params={"mode": "forget_sent"})
            else:
                _regex_result = regex_router.pre_route(intent_input)
            if not _regex_result and await _webintel_route.claims(
                    intent_input, at_this_machine=at_this_machine):
                _regex_result = IntentResult(
                    intent="web_intelligence", response=transcription,
                    params={"mode": "explain", "question": intent_input})
            if _regex_result:
                logger.info(f"[REGEX] Matched → {_regex_result.intent}")
                intent_result = _regex_result
            else:
                # Step 2: Intent Detection — classify the text
                # The topic goes beside the user's words, never into them: a
                # splice turned "exactly this" into "exactly all reminders"
                # and ran a cancel-all (KI-16).
                _topic_hint = _get_topic_tracker().get_topic_hint()

                # detect active scope from system state
                from .intent_scopes import detect_scope
                _scope_name, _active_intents = detect_scope(_turn_counter)

                # The previous exchange, for a short reply only (see
                # `intent.pick_last_exchange`). Best-effort: a failure to read
                # history must never stop a request being classified.
                _last_exchange = None
                try:
                    from .intent import pick_last_exchange
                    _recent_turns = memory.get_recent(1)
                    _last_exchange = pick_last_exchange(
                        _recent_turns[-1] if _recent_turns else None,
                        intent_input)
                except Exception as _le:
                    logger.debug(f"[INTENT] no prior exchange: {_le}")
                if _last_exchange:
                    logger.info("[INTENT] classifying with the previous exchange")

                intent_result = await detect_intent(
                    intent_input,
                    scope=_scope_name,
                    active_intents=_active_intents,
                    topic_hint=_topic_hint,
                    last_exchange=_last_exchange,
                )
        logger.info(f"Intent: {intent_result.intent}")

        _tracker.latency_intent_ms = int((_time.monotonic() - _t0_intent) * 1000)
        _tracker.intent_detected = intent_result.intent
        if _proc_cmd:
            _tracker.intent_source = "procedure"
        elif _shortcut_match:
            _tracker.intent_source = "shortcut"
        elif _regex_result:
            _tracker.intent_source = "regex"
        else:
            _tracker.intent_source = "llm"

        _telemetry.check_correction(_tracker)

        # ── Shutdown intent — graceful exit ──────────────────────────
        if intent_result.intent == "shutdown":
            # `core/intent_capabilities.py` already puts `shutdown` behind
            # EXECUTE -- but the intent is handled here, inline, and returns
            # before `execute_action()` is ever called, so that row was dead
            # code and any CHAT_SEND device had a remote off switch for a
            # security product. The row is now enforced where the intent is
            # actually served.
            if await _gate(Capability.EXECUTE, "shutdown", "shutdown"):
                return
            _tracker.action_dispatched = "shutdown"
            _tracker.action_outcome = "success"
            from .core import shutdown_signal
            if (intent_result.params or {}).get("restart") is True:
                shutdown_signal.request(restart=True)
                await _respond("Restarting. Back in a moment.", "shutdown", "happy")
            else:
                await _respond("Shutting down. See you later!", "shutdown", "happy")
            _shutdown_event.set()
            return

        # Track session turn
        session_mod.record_turn(intent_result.intent)

        # push entities from this turn to the topic tracker
        _turn_counter += 1
        try:
            _get_topic_tracker().push_turn(transcription, _turn_counter)
        except Exception as e:
            logger.debug(f"[TOPIC] Push failed (non-critical): {e}")

        # ── Pending handler chain — generic dispatcher ────────────────
        # Table lives at module level (_PENDING_HANDLERS, near the top) so
        # registration is testable; see tests/test_pending_dispatch_wiring.py.
        # Plan resume is handled ONCE at the end — no per-handler changes.
        pending_handled = False
        pending_response = None
        # True iff a row below skipped an *active* state this turn -- the
        # caller could not answer something that is still armed. Read by the
        # small_talk/unknown fallback further down: that branch builds its
        # reply from `_build_conversation_messages()`, which has no signal of
        # its own that an answer never landed, so it is the one place a false
        # "I've cancelled that" gets invented. See `_SECURITY_SKIP_FALLBACK`.
        _security_skip_this_turn = False

        for handler, label, mem_intent, needs_bridge, required, state in _PENDING_HANDLERS:
            # Skipped, not refused. Pending state is process-global, so the
            # device that ANSWERS a confirmation need not be the one that
            # ASKED: the operator says "delete my downloads" at the keyboard,
            # TENKA arms `pending_destructive`, and any paired device that
            # sends "yes" first drives the deletion. Charging the answer what
            # the effect costs closes the cases where the answering device
            # holds less than the handler needs.
            #
            # Skipping rather than refusing is deliberate twice over: the
            # caller did not ask for this handler, so its text deserves an
            # ordinary turn; and a refusal would disclose to a device that
            # cannot use it that a confirmation is waiting.
            if _actions_module.capability_refusal(required) is not None:
                logger.info(f"[{label}] Skipped: caller lacks {required.value}")
                # Only worth flagging if there is something armed this caller
                # could plausibly have been trying (and failing) to answer --
                # every row runs this check on every turn, active state or
                # not, and most turns have nothing armed at all.
                if state.active:
                    _security_skip_this_turn = True
                continue
            # Answer site two of two, and the one KI-13 is named for. The
            # check above cannot close a confused deputy that *holds* the
            # capability -- a tunnel device holds FILES, so it could answer a
            # locally armed file confirmation -- because nothing in a
            # capability set distinguishes two devices that carry the same
            # ceiling. Only the identity does.
            #
            # Skipped, exactly like the capability case above, and for one
            # more reason on top of that one's two. Refusing the turn was the
            # first shape and it denied traffic that had nothing to do with
            # the confirmation: whether a message is an answer is not knowable
            # before running the handler, so refusing on "a foreign state is
            # open" refuses every unrelated word a non-owner says for the 30
            # to 300 seconds the window lasts. Run that in the direction
            # nobody writes down -- a *phone* arms a pending, and the person
            # at the keyboard is refused by it -- and the cure is worse than
            # the disease, with no attacker anywhere in the story.
            #
            # Skipping loses nothing: the message takes an ordinary turn and
            # reaches only what that caller's own grants allow, and the
            # confirmation stays armed for whoever actually asked for it. The
            # attempt itself is not dropped -- `note_foreign_attempt` parks it
            # on the state, and the owner is told when she answers.
            #
            # The same unknowability lands here instead, and this is where it
            # belongs: a non-owner who merely spoke while a confirmation was
            # open is counted as having reached for it. The cost is a slightly
            # over-eager sentence to the owner rather than denied traffic, and
            # what she learns is true either way -- somebody else was talking
            # to TENKA while her question was open, and that is worth knowing.
            # A question only the person at this machine may answer, now:
            # skipped for anything else -- a device over a tunnel (which keeps
            # its principal on every listener, so ownership cannot say this),
            # an offer replay, any source nobody marked as here. The same
            # `at_this_machine and not replayed` the one live dispatch below
            # is opened with; a pending answer is not a dispatch, so it is
            # decided here rather than through `live_turn`.
            if state.live_only and not (at_this_machine and not replayed):
                logger.info(f"[{label}] Skipped: answerable only at this "
                            f"machine, live")
                if state.active:
                    # Counted for the owner, exactly as a foreign answer is
                    # below: somebody not at this machine reached for it.
                    state.note_foreign_attempt()
                    _security_skip_this_turn = True
                continue
            if state.active and not state.owned_by(_principal):
                logger.warning(
                    f"[{label}] Foreign answer skipped: armed by another "
                    f"principal")
                state.note_foreign_attempt()
                _security_skip_this_turn = True
                continue
            if needs_bridge:
                resp = await handler(transcription, bridge)
            else:
                resp = await handler(transcription)
            if isinstance(resp, Replay):
                # The answer was "do it": this turn becomes the offered
                # action. Not handled here -- intent, fast paths and the
                # topic tracker above all read the answer's text, so the turn
                # is run again from the top with `resp.text` by
                # `process_text_from_queue`, inside the same `run_turn`: the
                # answerer's grants and principal, nothing installed anew.
                # The text is model-written and is only ever an utterance.
                logger.info(f"[{label}] Accepted: replaying its action as this turn")
                _tracker.intent_detected = f"pending_{label.lower()}"
                _tracker.action_dispatched = f"pending_{label.lower()}"
                _tracker.action_outcome = "success"
                return resp
            if resp is not None:
                logger.info(f"[{label}] Handled pending state")
                # The owner is answering, so this is where she finds out that
                # something else reached for her question while she was
                # deciding (KI-13). Appended rather than prepended: `resp` may
                # open with an emotion tag that `parse_emotion_tag` below has
                # to still find. Read-and-clear, so she is told once.
                #
                # Only the owner reaches this line -- the check above skipped
                # everyone else -- so there is no path on which the notice is
                # delivered to the party it is about.
                #
                # Spoken only to the LOCAL principal, and that is a security
                # constraint rather than a cosmetic one. `owned_by` is
                # symmetric, so a *device* can be an owner; a device that arms
                # a long confirmation (`pending_backup_oauth` runs 300s) and
                # then answers it would otherwise be told whether anyone else
                # spoke during the window. That is a repeatable, on-demand
                # presence oracle about the operator, obtainable by arming a
                # confirmation and waiting -- the same disclosure the
                # capability skip above refuses to make, pointed the other
                # way. The counter is still drained for every owner, and the
                # WARNING below is the record for all of them.
                resp = _with_foreign_notice(state, label, _principal, resp)
                # Still open after its handler answered: the reply below is
                # the question as it stands now, and updates the notch card.
                state.reask()
                parsed_emotion, _ = llm.parse_emotion_tag(resp)
                if parsed_emotion is None:
                    # Pending responses are hardcoded strings — infer emotion cheaply
                    low = resp.lower()
                    if any(w in low for w in ("sorry", "error", "wrong", "didn't work", "failed")):
                        parsed_emotion = "worried"
                    elif any(w in low for w in ("great", "all set", "got it", "done", "!")):
                        parsed_emotion = "happy"
                    else:
                        parsed_emotion = "neutral"
                if source in _LOCAL_SOURCES:
                    # A reply built from page text is spoken, never logged.
                    await tts.speak(
                        resp, bridge, emotion=parsed_emotion,
                        private=_private_output.kept_out_of_history())

                # A pending handler (e.g. backup restore) can request a
                # graceful exit. A restore replaces the database at the next
                # start, so anything written from here on would be lost. This
                # turn must touch the DB
                # exactly as little as the "shutdown" intent's own branch
                # above does: no memory.save_turn, no planner-resume
                # (which can itself write to the DB) — straight to the
                # same finish + exit sequence.
                from .core import shutdown_signal
                if shutdown_signal.is_requested():
                    logger.info("[SHUTDOWN] Handler requested graceful exit")
                    _tracker.action_dispatched = f"pending_{label.lower()}"
                    _tracker.action_outcome = "success"
                    await _finish_turn(bridge, source)
                    _shutdown_event.set()
                    return

                memory.save_turn(
                    _recorded, mem_intent, resp,
                    session_mod.get_current_session_id(),
                    page_derived=_private_output.kept_out_of_history(),
                )
                pending_handled = True
                pending_response = resp
                break

        if pending_handled:
            # CAPABILITY-EXEMPT: the pending chain gated each handler before awaiting it
            # This is the loop's epilogue, not a door of its own -- it can only
            # be reached by a handler the loop already charged for. The plan
            # resume below re-enters `actions.execute()`, which charges again.
            _tracker.action_dispatched = f"pending_{label.lower()}"
            _tracker.action_outcome = "success"
            # If a planner plan is suspended, resume it now
            from .brain import plan_runner as _plan_runner
            # Not with a reply carrying page text: a plan is a model's input,
            # and that reply is the page's words (`keep_out_of_history`). The
            # plan stays suspended for its own question's answer.
            if (_plan_runner.has_suspended_plan()
                    and not _private_output.kept_out_of_history()):
                logger.info("[PLANNER] Resuming suspended plan after interaction")
                with ui_bus.acting():
                    resume_result = await _plan_runner.resume(pending_response)
                if resume_result:
                    parsed_emotion, clean_result = llm.parse_emotion_tag(resume_result)
                    if source in _LOCAL_SOURCES:
                        await tts.speak(
                            clean_result, bridge,
                            emotion=parsed_emotion or "neutral"
                        )
                    memory.save_turn(
                        "[plan resumed]", "planner", clean_result,
                        session_mod.get_current_session_id(),
                    )

            await _finish_turn(bridge, source)
            return

        # ── Recording mode guard ────────────────────────────────────────────
        if recording.is_active() and intent_result.intent not in (
            "stop_recording", "get_recording", "summarize_recording"
        ):
            # CAPABILITY-EXEMPT: declining to act is not an effect
            # The branch drops the input and returns. There is nothing here a
            # caller could want that it does not already have by staying quiet.
            logger.info(
                f"[RECORDING] Ignoring pipeline input during active session: {transcription}"
            )
            _tracker.action_outcome = "skipped"
            return

        # Step 3: Policy — check if the intent is allowed
        policy = evaluate_policy(intent_result)

        if not policy.allowed:
            # CAPABILITY-EXEMPT: this branch is itself a refusal
            # Nothing runs on this path, so there is no effect to charge for.
            # Note what this branch is NOT: a security control the gate may
            # lean on. It was one, badly, until 6a.5 removed the regex
            # deny-list it ran on -- that list judged this same
            # `params["goal"]`, which the goal-override below overwrites with
            # the raw transcription for six intents afterwards, so the string
            # it approved was not the string that ran. What is left is three
            # positive checks (intent whitelist, sandbox containment, URL
            # scheme), each of which answers "is this one of the permitted
            # things" rather than "does this text look scary". The capability
            # gate stays deliberately independent of all of them.
            logger.warning(f"Policy DENIED: {policy.reason}")
            await bridge.send_command("set_expression", value="worried")
            if source not in _LOCAL_SOURCES:
                # Studio settles a turn by re-reading the transcript
                # (LiveChatRuntime.conversation() -> memory.get_recent),
                # never from this function's return value -- POST /v1/chat is
                # 202 Accepted with no body. This branch returned without
                # recording anything, so a policy refusal left the pane
                # showing the user's own message and no answer at all: the
                # turn looked lost rather than refused. Same fix, same
                # reason, as the slash-command refusal above.
                #
                # Keyed on the allow-list rather than `== "studio"`, so a
                # transport added later records its refusals instead of
                # silently dropping them and speaking them here.
                memory.save_turn(_recorded, intent_result.intent,
                                 policy.safe_response,
                                 session_mod.get_current_session_id())
            else:
                # Spoken only to the person at this machine: a remote device
                # that can make the local speaker talk on demand is a standing
                # way to interrupt the owner's room from off the machine. The
                # refusal is fully visible where it was asked, via the save
                # above.
                await tts.speak(policy.safe_response, bridge, emotion="calm")
            await bridge.send_command("set_expression", value="neutral")
            _tracker.action_outcome = "skipped"
            return

        # ── Clear suspended plan if user moved on ─────────────────────
        # If we reached here, no pending handler claimed the input.
        # Any suspended plan is stale — the user has moved on.
        from .actions.planner import planner as _planner_module
        from .brain import plan_runner as _plan_runner
        if _plan_runner.has_suspended_plan():
            logger.info("[PLANNER] User moved on — clearing suspended plan")
            _plan_runner.clear_suspended_plan()

        # ── Planner pre-check on cleanest available goal ─────────────────
        # The 8b intent classifier truncates multi-step goals (e.g.
        # "weather and play music" → params.goal = "weather"). But the raw
        # transcription can be polluted by mic feedback or token-glue (e.g.
        # whisper rendering "5Open" without a space when the previous TTS
        # tail bled into the next utterance). Try the LLM-extracted goal
        # first — it survives the latter case — then fall back to the raw
        # transcription which catches the truncation case.
        _extracted_goal = (
            (intent_result.params.get("goal") if intent_result.params else "") or ""
        ).strip()
        _planner_input: str | None = None
        if intent_result.intent not in ("manage_shortcut", "manage_procedure", "manage_schedule", "manage_monitor"):
            for candidate in (_extracted_goal, transcription):
                if candidate and _planner_module.needs_planning(candidate):
                    _planner_input = candidate
                    break
        if _planner_input is not None:
            logger.info("[PLANNER] Multi-step goal detected → overriding intent")
            intent_result.intent = "planner"
            intent_result.params = {"goal": _planner_input}

        # Override the goal param for goal-based intents. Default to the
        # LLM-extracted goal when it looks substantive — that survives
        # transcript pollution like "café résumé 5Open notepad" where the
        # raw transcription leaked the previous TTS tail. Fall back to the
        # raw transcription only when extraction is missing or suspiciously
        # short, which historically happened with the 8b intent classifier
        # echoing prompt instructions instead of the user's words.
        if intent_result.intent in ("planner", "code_executor",
                            "file_task", "set_reminder", "cancel_reminder",
                            "computer_task") and not _shortcut_match:
            extracted = (intent_result.params.get("goal") or "").strip() if intent_result.params else ""
            if extracted and len(extracted) >= 3:
                intent_result.params["goal"] = extracted
            else:
                intent_result.params["goal"] = transcription

        # Step 4: Generate response
        _use_streaming = False
        _stream = None
        if intent_result.intent in ("small_talk", "unknown"):
            if _security_skip_this_turn:
                # A control above skipped an armed state this turn -- see
                # `_security_skip_this_turn`'s definition and
                # `_SECURITY_SKIP_FALLBACK`'s docstring for the defect this
                # closes. Deliberately does not reach the LLM at all: no
                # `_build_conversation_messages()`, no streaming, nothing that
                # could compose a claim about what just happened. The pending
                # state is untouched by this branch, exactly as the skip
                # above left it.
                response_text = _SECURITY_SKIP_FALLBACK
                _tracker.action_dispatched = intent_result.intent
                _tracker.action_outcome = "skipped"
            # Check if we're waiting for a yes/no on recording summary
            elif (pending := getattr(recording, "_pending_summary", None)) is not None:
                lowered = transcription.strip().lower()
                if any(w in lowered for w in ("yes", "yeah", "sure", "yep", "please", "go ahead")):
                    recording._pending_summary = None
                    chunks = pending["chunks"]
                    full_text = "\n".join(c["transcript"] for c in chunks)
                    summary_prompt = (
                        f"The following is a transcript of a voice recording session "
                        f"({len(chunks)} chunks, {pending['duration_seconds']}s total). "
                        f"Write a concise bullet-point summary of the key points:\n\n{full_text}"
                    )
                    response_text = await llm.chat(summary_prompt, task_type="default")
                elif any(w in lowered for w in ("no", "nope", "skip", "don't", "dont", "nah")):
                    recording._pending_summary = None
                    response_text = "Alright, summary skipped. Your session is saved and you can ask me about it anytime."
                else:
                    response_text = await llm.chat(transcription)
            else:
                # Build native multi-turn messages + optional compression
                messages, compressed_summary = await _build_conversation_messages()
                facts_context = _build_facts_context()

                # query-time context injection (the graph block is listed
                # first so the response model sees graph-resolved entities and
                # facts ahead of flat ones).
                try:
                    kg_block = knowledge_graph.build_kg_context(transcription)
                except Exception as e:
                    logger.debug(f"[KG] build_kg_context failed (non-critical): {e}")
                    kg_block = None

                # §12's Context Builder, on the path that actually feeds a
                # model. Three things it does that the hand-rolled join did
                # not: a field nobody listed on the profile does not arrive,
                # every piece of content TENKA did not author is fenced with
                # its own provenance label (C1) under one notice, and the
                # result is measurable -- without a number, "the context is
                # minimized" is an assertion nobody can check (O3).
                from .core.context import build as _build_context

                _ctx = _build_context(
                    "interpretation",
                    knowledge_graph=kg_block,
                    session_resume=_session_resume_context,
                    stored_facts=facts_context,
                    conversation_summary=compressed_summary,
                )
                if _ctx.dropped:
                    # Loud rather than silent: a dropped field is
                    # indistinguishable from one nobody passed.
                    logger.warning("[CTX] dropped from interpretation: %s",
                                   ", ".join(_ctx.dropped))
                # INFO, not DEBUG. §12's O3 is that the measurement is what
                # makes "the context is minimized" checkable rather than
                # asserted -- and a number nobody can see at the configured
                # level checks nothing. It logged at DEBUG for one commit and
                # the live test could not confirm the Builder had run at all.
                # One line per conversational turn is a fair price for the
                # only evidence that any of this is enforced.
                logger.info("[CTX] interpretation: %d bytes, %d fields, fenced %s",
                            _ctx.size_bytes, len(_ctx.fields),
                            ", ".join(_ctx.fenced) or "none")
                _tracker.note_context(_ctx.profile, _ctx.size_bytes)

                # Typed at this machine: written in full, for reading.
                _written = source == "chat"
                _length = {"max_tokens": 2048} if _written else {}

                if _ctx.fields or messages:
                    from .llm.prompts import build_personality_prompt
                    memory_context = _ctx.render()
                    system_prompt_with_context = (
                        f"{build_personality_prompt(written=_written)}\n\n"
                        f"{memory_context}\n\n"
                        f"Use the above context to give personalized, consistent responses. "
                        f"If the user's name is known, use it naturally. "
                        f"Do not repeat back all the facts — just use them naturally."
                    )
                    _name_count = system_prompt_with_context.count(config.ASSISTANT_NAME_DISPLAY)
                    logger.debug(f"[CC] System prompt: {_name_count}x name mentions, {len(messages)} messages")
                    _stream = llm.stream_for_small_talk(
                        transcription,
                        system_prompt=system_prompt_with_context,
                        messages=messages if messages else None,
                        **_length,
                    )
                else:
                    if _written:
                        from .llm.prompts import build_personality_prompt
                        _length["system_prompt"] = build_personality_prompt(
                            written=_written)
                    _stream = llm.stream_for_small_talk(transcription, **_length)

                _use_streaming = True
                _tracker.action_dispatched = intent_result.intent
                _tracker.action_outcome = "success"
        elif intent_result.intent == "planner":
            # ── §17.P8: plans are run by `brain`, not by `actions` ──────────
            #
            # A sibling of the ordinary dispatch rather than an early return,
            # so the pre-dispatch region gains no new door and the AST sweep
            # that guards it is unaffected. The `EXECUTE` check has not moved
            # either: `plan_runner.run()` asks for the plan through
            # `execute_action("planner", ...)`, which is the one site in the
            # tree that resolves a handler, and every step re-enters the same
            # way.
            _task = _task_store.begin("planner", source)
            _tracker.task_id = _task.task_id if _task else None
            _t0_action = _time.monotonic()
            from .brain import plan_runner as _plan_runner
            from .io.status_broadcaster import status as _status
            from .io.status_broadcaster import StatusPhase as _StatusPhase
            from .core.abort import abort as _abort, UserAborted as _UserAborted
            import uuid as _uuid

            _plan_goal = (intent_result.params or {}).get("goal", "")

            # The planner's own narration -- "let me try a different
            # approach" -- spoken only for a local turn.
            #
            # `handle_planner` used to pass `tts.speak` whenever a bridge
            # existed, with no source check, so a Studio or tailnet turn
            # narrated its retries out loud in the owner's room. That is the
            # same defect `_LOCAL_SOURCES` was introduced for on the reply
            # path; the intermediate narration was simply never audited with
            # it. `None` is not a degraded mode -- the loop runs without a
            # voice by design.
            #
            # Defined *inside* the guard rather than beside a ternary at the
            # call site. Both spellings are correct; only this one is legible
            # to `test_no_speak_on_the_response_path_is_unguarded`, which
            # walks for `tts.speak` calls under an `if` naming
            # `_LOCAL_SOURCES`. A guard the enumeration cannot see protects
            # this turn and none of the ones added later.
            _plan_speak = None
            if source in _LOCAL_SOURCES:
                async def _plan_speak(text: str) -> None:
                    await tts.speak(text, bridge, emotion="neutral")

            def _plan_progress(detail: str, index: int, total: int) -> None:
                _status.set(_StatusPhase.PLANNING, detail=detail,
                            step=(index, total))

            _plan_task_id = f"planner:{_uuid.uuid4().hex[:8]}"
            _abort.register_task(_plan_task_id)
            _status.set(_StatusPhase.THINKING, detail=str(_plan_goal)[:40])
            try:
                # One lock for the whole plan. Each step's dispatch would take
                # it anyway, but would drop it between steps -- and the notch
                # would briefly accept input in the middle of a plan.
                with ui_bus.acting():
                    response_text = await _plan_runner.run(
                        _plan_goal,
                        llm_func=_planner_llm_text,
                        speak=_plan_speak,
                        progress=_plan_progress,
                        bridge=bridge,
                        params=intent_result.params,
                        llm_response=transcription,
                    )
                if response_text is None:
                    # Not a multi-step goal after all. Fall back to the
                    # ordinary route rather than inventing an answer.
                    response_text = await execute_action(
                        "code_executor",
                        intent_result.params,
                        llm_response=transcription,
                        bridge=bridge,
                    )
            except _UserAborted:
                from .actions.responses import personality_say as _say
                try:
                    response_text = _say("stopped", default="Stopped.")
                except Exception:
                    response_text = "Stopped."
            finally:
                _status.set(_StatusPhase.IDLE)
                _abort.unregister_task(_plan_task_id)

            _tracker.latency_action_ms = int((_time.monotonic() - _t0_action) * 1000)
            _tracker.action_dispatched = "planner"
            if _tracker.action_outcome not in _telemetry.HANDLER_REPORTED:
                _tracker.action_outcome = _dispatch_outcome(response_text)
        else:
            # Tool execution — run the matched handler (async for computer agent)
            _task = _task_store.begin(intent_result.intent, source)
            _tracker.task_id = _task.task_id if _task else None
            _t0_action = _time.monotonic()
            # The one dispatch the person asked for. `live_turn` is True only
            # across this call, and `execute()` clears it before its first
            # await, so nothing scheduled anywhere can copy it -- see
            # `core/principal.py:live_turn`. The planner branch above is
            # deliberately outside it: a plan's steps are not named by anyone.
            # `tests/test_web_intelligence_live_turn.py` pins that this `with`
            # holds this call and nothing else.
            from .core.principal import live_dispatch as _live_dispatch
            with _live_dispatch(at_this_machine and not replayed):
                response_text = await execute_action(
                    intent_result.intent,
                    intent_result.params,
                    llm_response=transcription,
                    bridge=bridge,
                )
            _tracker.latency_action_ms = int((_time.monotonic() - _t0_action) * 1000)
            _tracker.action_dispatched = intent_result.intent
            # Don't clobber anything a handler reported for itself.
            # §17.P13: this read `!= "failure"`, and `mark_action_failure` was
            # the only channel a handler had -- so `mark_action_uncertain` would
            # have been overwritten here on the very next line and the vision
            # agent's disclosure would have reached the user's ears and not the
            # row. The set lives in `telemetry` so a third value cannot be
            # added there and silently fail to work here.
            if _tracker.action_outcome not in _telemetry.HANDLER_REPORTED:
                _tracker.action_outcome = _dispatch_outcome(response_text)

        if not _use_streaming:
            try:
                from .personalities import get_active_loader
                if get_active_loader().get_feature_flags().get("sycophancy_filter"):
                    from .personalities.sycophancy import strip_sycophantic_opener
                    response_text = strip_sycophantic_opener(response_text)
            except Exception:
                pass

        # Identity, not personality, and not optional -- unlike the sycophancy
        # filter above it is not behind a feature flag, because what she is does
        # not vary by personality.
        #
        # Both paths need it and for different reasons. Streaming already
        # dropped these sentences before TTS, but `speak_streaming` assembles
        # its return value from the raw token stream on a separate path, so
        # without this the stored and displayed reply would say something she
        # never said aloud. Non-streaming has no other filter at all.
        if not _use_streaming:
            try:
                from .core.identity import strip_self_description
                response_text = strip_self_description(response_text)
            except Exception as e:      # never lose a reply to the filter
                logger.debug(f"[IDENTITY] filter skipped: {e}")

            # And the claim filter. A reply may claim an effect only if a
            # handler capable of it ran. Live testing caught three, and the
            # second gate is the one that catches all three: asking "did any
            # handler run" caught the `unknown` turn that ran nothing, and
            # missed `web_search` inventing "I've made a note for you called
            # 'groceries'" -- a handler ran, searched, answered, and cannot
            # write a note. `strip_effect_claims` takes the intent and keeps
            # only claims that intent could have produced.
            try:
                from .core.claims import strip_effect_claims
                response_text = strip_effect_claims(
                    response_text, intent_result.intent)
            except Exception as e:  # never lose a reply to the filter
                logger.debug(f"[CLAIMS] filter skipped: {e}")

            logger.info(
                f'Response: "{_private_output.loggable_reply(response_text)}"')

        # Step 5: Save conversation turn to memory
        # (Deferred until after Step 6 for streaming — text isn't available yet)
        def _save_turn(text: str):
            _, clean_response = llm.parse_emotion_tag(text)
            from . import session as session_mod
            session_id = session_mod.get_current_session_id()
            conv_row_id: int | None = None
            # A refusal anywhere in the turn counts, not only the two sites
            # above. Those two are the ones this function can see; a capability
            # decision inside a planner step happens six frames down and used
            # to leave no trace here at all, so the turn was summarised into
            # `session_snapshots` and replayed as fact next session -- the
            # failure `session._exclude_security_skips` exists to stop, through
            # a door it does not cover. `actions._note_refusal` writes the
            # ledger; this is the only reader.
            # A NEW local, never an assignment to the closure variable. This
            # code lives in the nested `_save_turn`, so writing
            # `_security_skip_this_turn = ...` here made that name a local of
            # *this* function and shadowed the enclosing one -- so reading it on
            # the same line raised `UnboundLocalError` and killed every turn
            # that reached this point, after the work was done and before the
            # conversation row was written. Python decides local-vs-closure at
            # compile time from the presence of an assignment, which is why the
            # fix is to stop assigning rather than to reorder anything.
            #
            # Typed check rather than a bare truth test, for the same
            # never-lose-the-turn reason: a stand-in tracker returns a truthy
            # object for any attribute, and `sorted()` of one raises.
            _refused = getattr(_tracker, "refused_capabilities", None)
            _refused_anywhere = bool(_refused) and isinstance(
                _refused, (set, frozenset, list, tuple))
            _skip_this_turn = _security_skip_this_turn or _refused_anywhere
            # A handler that put text it did not write into the reply -- a
            # web page's -- asked for this turn to be dropped whole from what
            # later turns hand a model (`private_output.keep_out_of_history`,
            # schema V26). Separate from `security_skip`, which keeps a turn's
            # words.
            _kept_out = _private_output.kept_out_of_history()
            if _refused_anywhere and not _security_skip_this_turn:
                logger.info(
                    f"[SECURITY] Turn marked security_skip: refusal(s) for "
                    f"{sorted(str(c) for c in _refused)} during dispatch"
                )
            try:
                conv_row_id = memory.save_turn(
                    user_input=_recorded,
                    intent=intent_result.intent,
                    response=clean_response,
                    session_id=session_id,
                    security_skip=_skip_this_turn,
                    page_derived=_kept_out,
                )
            except Exception as e:
                logger.warning(f"Failed to save conversation turn: {e}")
            # knowledge-graph H: link every entity/fact/relationship extracted from this
            # turn back to the originating conversation row. Format is opaque
            # (the column is plain TEXT); pick session-prefixed so a single
            # column can disambiguate across sessions on the same conv id.
            source_turn_id = (
                f"{session_id}:{conv_row_id}" if conv_row_id is not None else None
            )
            # fire-and-forget ingest. Never blocks; never raises.
            # tenka_resp passes the resolved intent so non-conversational
            # replies (web_search, set_reminder, code_executor, store_memory,
            # planner, ...) get skipped — they produce ephemeral output that
            # pollutes the graph.
            if replayed or _kept_out:
                return
            try:
                asyncio.create_task(knowledge_graph.ingest_turn(
                    transcription, "user_msg",
                    source_turn_id=source_turn_id,
                ))
                asyncio.create_task(knowledge_graph.ingest_turn(
                    clean_response, "tenka_resp",
                    reply_intent=intent_result.intent,
                    source_turn_id=source_turn_id,
                ))
            except Exception as e:
                logger.debug(f"[KG] ingest_turn dispatch failed (non-critical): {e}")

        if not _use_streaming:
            _save_turn(response_text)

        # Track conversation count for personality reflection trigger
        try:
            personality.increment_conversation_count()
        except Exception as e:
            logger.debug(f"[PERSONALITY] Counter increment failed (non-critical): {e}")

        # Step 5b: Extract and store any personal facts from this turn
        # Only on conversational intents — no point extracting from tool commands
        # Deferred for streaming path — runs after speak_streaming returns
        _facts_extracted = False
        if (not _use_streaming and not replayed
                and intent_result.intent in ("small_talk", "unknown")):
            try:
                _facts_extracted = await _extract_and_store_facts(transcription) > 0
            except Exception as e:
                logger.debug(f"Fact extraction failed (non-critical): {e}")

        # Event-driven personality trait bumps.
        #
        # Runs once per turn, and on the streaming path it runs *later* --
        # after the deferred extraction, rather than here. It used to run here
        # for both, which meant every streaming turn reported
        # `facts_extracted=False`: the extraction that would have set it true
        # happens after the audio finishes, a hundred lines below this line.
        # The conversational path is the one where facts are learned, so the
        # trait bump for learning something about the user could only ever fire
        # on the path that mostly does not.
        _personality_noted = False

        def _note_personality(facts_extracted: bool) -> None:
            nonlocal _personality_noted
            if _personality_noted:
                return
            _personality_noted = True
            if replayed:
                return
            logger.info("[PERSONALITY] Turn noted (facts_extracted=%s)",
                        facts_extracted)
            try:
                personality.process_turn(
                    transcription, intent_result.intent, facts_extracted
                )
            except Exception as e:
                logger.debug(
                    f"[PERSONALITY] Event bump failed (non-critical): {e}")

        if not _use_streaming:
            _note_personality(_facts_extracted)

        # Instant preference learning from explicit corrections
        try:
            if not replayed:
                preferences.check_for_corrections(
                    transcription, intent_result.intent, intent_result.params
                )
        except Exception as e:
            logger.debug(f"Correction check failed (non-critical): {e}")

        # Step 6: TTS — speak the response with expression
        # (Skip for computer_task — the agent already speaks results via tts_func)
        if intent_result.intent != "computer_task":
            if _use_streaming:
                # Streaming path: peek at first tokens to extract emotion tag,
                # then pipe cleaned text through the streaming pipeline.
                from .io.audio.streaming import speak_streaming

                _peeked: list[str] = []
                _tag_text = ""
                emotion = "neutral"

                async for chunk in _stream:
                    _peeked.append(chunk)
                    _tag_text += chunk
                    if "]" in _tag_text:
                        parsed, clean = llm.parse_emotion_tag(_tag_text)
                        if parsed:
                            emotion = parsed
                            logger.info(f"[EMOTION] Parsed from stream: {emotion}")
                        _peeked = [clean] if clean else []
                        break
                    if len(_tag_text) > 30:
                        break

                async def _resumed_stream():
                    for chunk in _peeked:
                        if chunk:
                            yield chunk
                    async for chunk in _stream:
                        yield chunk

                unity_expression = config.UNITY_EXPRESSION_MAP.get(emotion, "neutral")
                await bridge.send_command("set_expression", value=unity_expression)

                if source in _LOCAL_SOURCES:
                    _t0_tts = _time.monotonic()
                    if _written:
                        from .io.audio.written import write_reply
                        success, response_text = await write_reply(
                            _resumed_stream(), bridge, emotion=emotion,
                            intent=intent_result.intent)
                    else:
                        success, response_text = await speak_streaming(
                            _resumed_stream(), bridge, emotion=emotion
                        )
                    _tracker.latency_tts_ms = int(
                        (_time.monotonic() - _t0_tts) * 1000)

                    # Stopped before the first word is not a failure.
                    if (not success and not response_text
                            and not _playback.stopped_this_turn()):
                        await tts.speak("Sorry, something went wrong.", bridge)
                else:
                    # A remote turn is drained, not played. `speak_streaming`
                    # both synthesises the audio and assembles the reply text,
                    # and the text is still needed -- Studio settles a turn by
                    # re-reading the transcript, so skipping the call outright
                    # would turn every remote answer into a lost turn. This
                    # collects the same tokens and never enters the audio
                    # pipeline.
                    _parts: list[str] = []
                    async for _chunk in _resumed_stream():
                        _parts.append(_chunk)
                    response_text = "".join(_parts)

                # The streaming pipeline already kept these sentences out of the
                # audio. This is the same filter over the *assembled* reply,
                # which `speak_streaming` builds from the raw token stream on a
                # separate path -- so without it the stored and logged text
                # would say something she never said aloud.
                # A written reply was filtered line by line already; the
                # filters here would flatten its layout.
                try:
                    from .core.identity import strip_self_description
                    if not _written:
                        response_text = strip_self_description(response_text)
                except Exception as e:
                    logger.debug(f"[IDENTITY] filter skipped: {e}")

                # And the claim filter. A reply may claim an effect only if a
                # handler capable of it ran -- see the non-streaming path
                # above for the three live claims this closes.
                try:
                    from .core.claims import strip_effect_claims
                    if not _written:
                        response_text = strip_effect_claims(
                            response_text, intent_result.intent)
                except Exception as e:  # never lose a reply to the filter
                    logger.debug(f"[CLAIMS] filter skipped: {e}")

                logger.info(f'Response: '
                            f'"{_private_output.loggable_reply(response_text)}"')
                _save_turn(response_text)

                # Deferred fact extraction — runs after audio finishes
                _streamed_facts = 0
                try:
                    if not replayed:
                        _streamed_facts = await _extract_and_store_facts(
                            transcription)
                except Exception as e:
                    logger.debug(f"Fact extraction failed (non-critical): {e}")
                # ...and only now can personality be told what this turn
                # taught, which is the whole reason the call moved.
                _note_personality(_streamed_facts > 0)

                await bridge.send_command("set_expression", value="neutral")
                await _finish_turn(bridge, source)
            else:
                # Non-streaming path (tool results, pending states, etc.)
                parsed_emotion, response_text = llm.parse_emotion_tag(response_text)

                if parsed_emotion is not None:
                    emotion = parsed_emotion
                    logger.info(f"[EMOTION] Parsed from response: {emotion}")
                elif intent_result.intent in ("small_talk", "unknown"):
                    emotion = "neutral"
                elif "error" in response_text.lower() or "sorry" in response_text.lower() or "failed" in response_text.lower():
                    emotion = "worried"
                else:
                    emotion = "happy"

                unity_expression = config.UNITY_EXPRESSION_MAP.get(emotion, "neutral")

                await bridge.send_command("set_expression", value=unity_expression)
                # Speech is for the person at this machine. A remote caller's
                # answer is delivered by re-reading the transcript, and a
                # device that can make the local speaker talk on demand has a
                # standing way to interrupt the owner's room -- the reason the
                # pre-dispatch branches and both pending paths have guarded
                # this since 6a.5. This path did not, so every Studio answer
                # and every refusal `execute()` produced was played aloud.
                if source in _LOCAL_SOURCES:
                    _t0_tts = _time.monotonic()
                    if written_turn.get() and intent_result.intent == "web_search":
                        # Shown whole, said in brief.
                        from .core.speech_text import spoken_lead
                        tts._publish_reply(response_text)
                        await tts.speak(spoken_lead(response_text), bridge,
                                        emotion=emotion, publish=False)
                    else:
                        # A reply built from page text is spoken, never logged.
                        await tts.speak(
                            response_text, bridge, emotion=emotion,
                            private=_private_output.kept_out_of_history())
                    _tracker.latency_tts_ms = int(
                        (_time.monotonic() - _t0_tts) * 1000)
                await bridge.send_command("set_expression", value="neutral")
                await _finish_turn(bridge, source)

    except Exception as e:
        _tracker.action_outcome = "failure"
        _tracker.error_class = type(e).__name__
        logger.error(f"Pipeline error: {e}", exc_info=True)
        try:
            await tts.speak("Sorry, something went wrong.", bridge)
        except Exception:
            pass
    finally:
        # Before the tracker is saved, so the row and the Task agree on how the
        # turn ended. `finish` never raises: a bookkeeping error here would
        # mask whatever the turn was already reporting.
        _tracker.final_task_status = _task_store.finish(
            _task, _tracker.action_outcome)
        _tracker.save()
        _telemetry.reset_current_tracker(_tracker_token)
        _private_output.end_turn_history(_history_token)
        # The three authority resets used to sit here. They are `run_turn`'s
        # `finally` now, which runs immediately after this one -- so the
        # window in which they stay installed grew by exactly this block:
        # a tracker save, a status publish, a studio flag and the wake
        # listener, none of which reads grants, a principal or a raise
        # context. What has not changed is the property that matters: they
        # are reset before control returns to whatever queued this turn, on
        # the success path, the exception path and the early-return path
        # alike, because `run_turn` wraps all three.
        # The turn this "studio" item started is only now actually over --
        # success, failure or an early return above all reach this
        # `finally`. Clearing the busy flag here, not at the instant
        # _StudioDispatch.submit() enqueued it, is what makes the flag mean
        # "a turn is in flight" rather than "an enqueue just happened".
        # Closing half of the turn bracket (see _publish_turn_status), before
        # the flag is released so a pane is never told it may send again
        # ahead of being told the last turn ended.
        _publish_turn_status(source, StatusPhase.IDLE)
        if source == "studio" and _studio_dispatch is not None:
            _studio_dispatch.mark_done()
        # Resume wake word detection after pipeline completes
        # (resume() auto-clears ring buffer to prevent TTS audio bleed)
        if _wake_listener:
            _wake_listener.resume()


def _grants_for_item(item: tuple) -> "tuple[frozenset[Capability], int | None]":
    """Read a queued item's grant set and its STT timing out of its third slot.

    Two producers put items on `_input_queue` and they mean different things
    by that slot, which is why this is a function and not an inline unpack:

    - Local sources ("stt", "chat") enqueue `(source, text)` or
      `(source, text, stt_ms)`. They get the full set, stated explicitly --
      the person is at this machine, and that is a deliberate grant, not the
      absence of one.
    - Studio enqueues `(source, text, grants)`, the set the authenticated
      device holds after the listener ceiling narrowed it.

    A "studio" item without a third slot -- which nothing produces today --
    gets the *empty* set, not the full one. It means the grant was lost in
    transit, and a lost grant is refused, never assumed.
    """
    extra = item[2] if len(item) > 2 else None
    if item[0] == "studio":
        return (extra if isinstance(extra, frozenset) else frozenset()), None
    return frozenset(Capability), extra


def _principal_for_item(item: tuple) -> "str | None":
    """Read a queued item's principal out of its fourth slot.

    The identity half of `_grants_for_item`, and it decides the same way:

    - Local sources ("stt", "chat") are the person at this machine, stated
      explicitly as `LOCAL_PRINCIPAL`. They have no fourth slot -- their third
      is stt_ms -- and inventing one for them would be a second place that
      could disagree about what "local" means.
    - Studio enqueues `("studio", text, grants, principal)`, where the
      principal is `f"device:{device_id}"` for the device the route
      authenticated.

    A "studio" item without a fourth slot gets `None`, never
    `LOCAL_PRINCIPAL`. `None` owns nothing, so such a turn can answer no
    confirmation: a lost principal is refused, never assumed, exactly as
    `_grants_for_item` treats a lost grant set. Promoting it to the local
    identity would hand a device whose provenance was lost the right to answer
    the operator's own questions, which is the defect rather than the fix.

    The one place this deliberately does *not* mirror `_grants_for_item`: the
    local case is decided by `_LOCAL_SOURCES`, the literal allow-list, rather
    than by "not studio". A source nobody has added yet gets `None` and owns
    nothing. That is what `_LOCAL_SOURCES`' own docstring asks of everything
    that hangs off it, and the fail-closed direction for a question whose
    answer decides whose confirmations a turn may answer.
    """
    if item[0] in _LOCAL_SOURCES:
        return _actions_module.LOCAL_PRINCIPAL
    if item[0] == "studio":
        carried = item[3] if len(item) > 3 else None
        return carried if isinstance(carried, str) else None
    return None


def _raise_context_for_item(item: tuple) -> "_actions_module.RaiseContext | None":
    """Read a queued item's `RaiseContext` out of its fifth slot.

    The third member of the `_grants_for_item`/`_principal_for_item` pair, and
    it decides the same way, with one deliberate difference in what "missing"
    means:

    - Local sources ("stt", "chat") get `LOCAL_RAISE_CONTEXT` -- issued
      everything, nothing left to raise -- stated explicitly, the same way
      they get `LOCAL_PRINCIPAL` and the full grant set.
    - Studio enqueues `("studio", text, grants, principal, raise_context)`
      only when `_StudioDispatch.submit` was given both `issued` and
      `raisable`; a caller of `submit` that predates this milestone's fix, or
      a test double standing in for one, still enqueues the 4-tuple, and
      that is not a lost fact the way a missing grant set or principal would
      be. Unlike those two, `_refuse` has a safe, always-correct-if-generic
      answer for "nobody said": its original sentence. So a "studio" item
      without a fifth slot gets `None` here, and `None` degrades rather than
      refuses.
    """
    if item[0] in _LOCAL_SOURCES:
        return _actions_module.LOCAL_RAISE_CONTEXT
    if item[0] == "studio":
        carried = item[4] if len(item) > 4 else None
        return carried if isinstance(carried, _actions_module.RaiseContext) else None
    return None


def _at_this_machine_for_item(item: tuple) -> bool:
    """Was this queued item asked for by a person at this machine?

    What `core.principal.live_turn` is set from, for the one dispatch the turn
    makes (`live_dispatch` in `_turn_pipeline`). Decided the way
    `_principal_for_item` decides, by allow-list:

    - Local sources ("stt", "chat") are the person here: True.
    - Studio is True only when its sixth slot is `True` itself, which
      `_StudioDispatch.submit` writes only when `routes/chat.py` saw the
      request arrive on the loopback-only `local` listener. A tunnel device,
      raised or not, never has it.
    - Any other source -- one nobody has added yet -- is False.
    """
    if item[0] in _LOCAL_SOURCES:
        return True
    if item[0] == "studio":
        return len(item) > 5 and item[5] is True
    return False


async def _process_one_queued_item(item: tuple, bridge: UnityBridge) -> None:
    """Handle exactly one item already pulled off `_input_queue`.

    Split out of the consumer loop's inline body for one reason: a studio
    turn's busy flag has to clear no matter *where* inside
    process_text_from_queue a raise happens, and three things run before
    that function's own `try:` -- constructing the TurnTracker, registering
    it with `_telemetry.set_current_tracker`, and (if a wake-word listener
    is running) pausing it. A raise in any of those three skips
    process_text_from_queue's own `finally` entirely (it is never reached),
    which used to strand `_busy=True` forever: no watchdog, no timeout, the
    Studio channel answering 409 to every message until the process
    restarted. This function's own `finally` covers the whole call --
    including everything before process_text_from_queue's internal `try:` --
    so `mark_done()` fires exactly once more here even on that failure path.

    On the ordinary success path this means `mark_done()` runs twice (once
    from inside process_text_from_queue's own `finally`, once from this
    one) -- harmless, since it only ever does `self._busy = False`, an
    idempotent assignment with no side effect to double up on.

    A second benefit of the extraction: this exact seam is now callable
    from a test with one queued item, without booting the assistant or
    running the surrounding `while not _shutdown_event.is_set()` loop at
    all.
    """
    source, text = item[0], item[1]
    grants, stt_ms = _grants_for_item(item)
    principal = _principal_for_item(item)
    raise_context = _raise_context_for_item(item)
    # The status bracket is mirrored here for the same reason mark_done() is,
    # and it has to be *both* halves: a raise before the inner try: leaves the
    # bus at whatever the previous turn ended on, and a lone closing IDLE
    # against that resting state dedupes to nothing (see
    # _publish_turn_status). On the ordinary path the inner pair fires first
    # and these two dedupe away -- the same harmless doubling mark_done()
    # already documents.
    _publish_turn_status(source, StatusPhase.THINKING)
    try:
        await process_text_from_queue(source, text, bridge, stt_ms=stt_ms,
                                      grants=grants, principal=principal,
                                      raise_context=raise_context,
                                      at_this_machine=_at_this_machine_for_item(item))
    finally:
        _publish_turn_status(source, StatusPhase.IDLE)
        if source == "studio" and _studio_dispatch is not None:
            _studio_dispatch.mark_done()


# ─── Event Handling ──────────────────────────────────────────────────────────

# Flag to track recording state
_is_processing = False


# ─── Proactive offers ────────────────────────────────────────────────────────
# A requested item (a reminder, a monitor's message: a `str`) is delivered by
# the drain exactly as it always was. An unsolicited `Offer` passes the quiet
# gate here, once, and is dropped rather than re-queued when it cannot go.

# When the last voice turn began (time.time()); `None` if none this session.
# An offer is spoken only if the person was recently talking to her.
_last_voice_turn_ts: float | None = None


def _quiet_signals() -> tuple[bool, bool, bool, bool]:
    """(processing, speaking, recording, pending_active), as the quiet gate
    reads them. Registered with `proactive` at startup."""
    from .io.audio.streaming import is_speaking as streaming_speaking
    from .pending import pending_registry
    return (bool(_is_processing),
            bool(tts.is_speaking() or streaming_speaking()),
            # A long-form recording session never sets `is_recording`.
            bool(recorder.is_recording or recording.is_active()),
            pending_registry.any_active())


async def deliver_offer(offer, *, now: float, signals, snapshot,
                        speak, show) -> bool:
    """Show one unsolicited offer as a yes/no question, if this is still the
    moment for it. False, with nothing changed, when it is not.

    Refused when: the gate is closed, the offer outlived its TTL, nothing is
    observed or the person is in a different app, or an offer is already
    waiting. Otherwise the question is armed *before* it is shown -- the card
    is published with the reply that asks it -- owned by the person at this
    machine. Spoken only after a recent voice turn; speech publishes what it
    speaks to the notch, so a spoken offer is not shown a second time. If
    showing or speaking fails, the question is disarmed and nothing is
    counted. Never raises.
    """
    from .core.quiet_gate import may_interrupt
    from .pending import try_arm, try_clear

    state = _actions_module.pending_offer
    if not may_interrupt(signals):
        logger.info("[PROACTIVE] Offer dropped: not a quiet moment")
        return False
    if now - offer.composed_at > offer.ttl_secs:
        logger.info("[PROACTIVE] Offer dropped: stale")
        return False
    if snapshot is None or snapshot.app != offer.context_app:
        logger.info("[PROACTIVE] Offer dropped: context changed")
        return False
    if state.active:
        logger.info("[PROACTIVE] Offer dropped: another offer is waiting")
        return False
    # Re-read at delivery, not trusted from composition: the budget may have
    # run out, or this kind been declined, while the offer sat in the queue.
    if not proactive.ledger.allowed(offer.kind, config.PROACTIVE_DAILY_OFFERS):
        logger.info("[PROACTIVE] Offer dropped: kind silenced or budget spent")
        return False
    # What "yes" consents to must be exactly what is shown. The notch masks a
    # line it takes for a secret, while "yes" would replay the raw text, so a
    # line the notch would alter is not offered at all. The notch's own scrub
    # decides, so the two cannot drift.
    line = offer_prompt(offer)
    if _notch_scrub(line, answer=False) != line:
        logger.info("[PROACTIVE] Offer dropped: the notch would not show it as-is")
        return False

    voice = (_last_voice_turn_ts is not None
             and now - _last_voice_turn_ts <= config.PROACTIVE_VOICE_WINDOW_SECS)
    # Its own turn, so a question armed and never asked cannot attach to a
    # later, unrelated reply (`UiBus.turn`).
    with ui_bus.turn():
        if not try_arm(state, offer, principal=_actions_module.LOCAL_PRINCIPAL):
            return False
        # What "yes" will run AND what she says, in one line (`offer_prompt`):
        # a "yes" may never consent to text other than the text replayed.
        try:
            if voice:
                await speak(line)
            else:
                show(line)
        except Exception as e:  # noqa: BLE001 -- the drain loop must survive
            logger.warning("[PROACTIVE] Offer not delivered: %s", type(e).__name__)
            try_clear(state, principal=_actions_module.LOCAL_PRINCIPAL)
            return False
    proactive.ledger.record_delivered(offer)
    logger.info("[PROACTIVE] Offered (%s): %s", offer.kind, offer.text[:80])
    return True


async def _deliver_queued_offer(offer, bridge) -> None:
    """The drain's side of `deliver_offer`: live signals, live snapshot."""
    from .brain import world as _world
    try:
        await deliver_offer(
            offer, now=_time.time(), signals=proactive.gather_signals(),
            snapshot=_world.snapshot(),
            speak=lambda text: tts.speak(text, bridge, emotion="neutral"),
            show=lambda text: ui_bus.reply(text, f"offer-{_time.monotonic_ns()}"))
    except Exception as e:  # noqa: BLE001 -- never take the main loop down
        logger.warning("[PROACTIVE] Offer delivery failed: %s", type(e).__name__)


async def _drain_proactive_queue(bridge) -> None:
    """Take one item off the proactive queue. Called from the main loop."""
    from .core.offer import Offer
    from . import session as session_mod
    try:
        item = proactive.get_queue().get_nowait()
        if isinstance(item, Offer):
            # Never re-queued: an offer that cannot go now is not wanted later.
            await _deliver_queued_offer(item, bridge)
            return
        if isinstance(item, tuple):
            nudge, emotion = item
        else:
            nudge, emotion = item, None
        from .io.audio.streaming import is_speaking as streaming_speaking
        tts_busy = tts.is_speaking() or streaming_speaking()
        if (config.PROACTIVE_MODE == "always"
                or (not _is_processing and not tts_busy
                    and not recorder.is_recording)):
            logger.info(f"[MONITOR] Delivering: {nudge[:80]}")
            if emotion is None:
                from .personalities import get_active_loader as _get_loader2
                if _get_loader2().get_emotion_mode() == "neutral":
                    emotion = "neutral"
                else:
                    emotion = await llm.classify_emotion(nudge)
            await tts.speak(nudge, bridge, emotion=emotion)
            memory.save_turn(
                "[proactive]", "proactive", nudge,
                session_mod.get_current_session_id(),
            )
        else:
            proactive.get_queue().put(item)
    except queue.Empty:
        pass


_compression_cache: dict | None = None
_RECOMPRESS_INTERVAL = 5


def _drop_compression_cache() -> None:
    """A summary written in the old personality's voice is not reused."""
    global _compression_cache
    _compression_cache = None


# For the local UI only: it writes `local_only` settings, so it is never handed
# to a remote surface.
quick_settings = default_quick_settings(
    on_personality_switched=_drop_compression_cache)

# The bridge the notch's mic button records through, set once `async_main`
# has built it. Until then the button does nothing.
_notch_bridge: "UnityBridge | None" = None


def _ready_lines(*, wake_word: bool, talk_key: str, avatar: bool) -> list[str]:
    """What the console says once TENKA is ready: only the ways in that are
    actually on. The notch is not claimed here -- it may still be starting,
    or fail to; `overlay_manager` says so when the notch itself is ready."""
    ways = []
    if wake_word:
        ways.append("say the wake word")
    ways.append(f"press {talk_key.upper()} to talk")
    said = ", ".join(ways[:-1]) + (", or " if len(ways) > 1 else "") + ways[-1]
    lines = [f"Ready! {said[:1].upper()}{said[1:]}.",
             "You can also type a message here and press Enter."]
    if avatar:
        lines.append("The Unity avatar can connect now (optional).")
    return lines


async def _notch_mic(on: bool) -> None:
    """The notch's mic button: the same start and stop as Unity's push-to-talk
    (`on_unity_event`'s `start_listening` / `stop_listening`), not a copy."""
    bridge = _notch_bridge
    if bridge is None:
        return
    await on_unity_event(
        {"event": "start_listening" if on else "stop_listening"}, bridge)


def _notch_recording_session() -> "int | None":
    """The recording in progress, by `recorder.session`; `None` if none."""
    return recorder.session if recorder.is_recording else None


def _notch_discard_recording(session: int) -> None:
    """Stop recording `session` without transcribing it -- no pipeline, no
    turn. Another recording running by now is left alone."""
    if recorder.is_recording and recorder.session == session:
        recorder.stop()
        status.set(StatusPhase.IDLE)
        logger.info("[MIC] notch recording discarded")


def _get_personality_switch_ts() -> str | None:
    """Return the timestamp of the last personality switch, or None."""
    try:
        from .storage.db import get_db
        db = get_db()
        if db is not None:
            row = db.fetchone(
                "SELECT updated_at FROM metadata WHERE key = 'active_personality'"
            )
            if row:
                return row["updated_at"]
    except Exception:
        pass
    return None


def _strip_name_prefix(text: str) -> str:
    """Strip leading assistant name announcement from a response."""
    name = config.ASSISTANT_NAME_DISPLAY
    for prefix in (f"{name}. ", f"{name}, ", f"{name}: "):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


async def _build_conversation_messages() -> tuple[list[dict], str | None]:
    """
    Build native multi-turn messages from recent conversation history.
    Returns (messages, compressed_summary).
    """
    global _compression_cache

    turns = memory.get_recent(25)
    logger.debug(f"[CC] _build_conversation_messages: {len(turns)} turns from memory")
    if not turns:
        return [], None

    since = _get_personality_switch_ts()

    summary = None
    if len(turns) > 15:
        boundary_turn = turns[-11]
        boundary_id = boundary_turn.get("id", 0)
        cached_id = _compression_cache["last_compressed_id"] if _compression_cache else -1
        new_turns_since = boundary_id - cached_id

        if _compression_cache and new_turns_since < _RECOMPRESS_INTERVAL:
            logger.debug(f"[CC] Cache hit ({new_turns_since} new turns since last compression < {_RECOMPRESS_INTERVAL})")
            summary = _compression_cache["summary"]
            verbatim_turns = turns[-10:]
        else:
            from .llm.contracts import ask_for_context_compression
            to_compress = turns[:-10]
            logger.debug(f"[CC] Compressing {len(to_compress)} old turns, keeping {len(turns[-10:])} verbatim")
            summary = await ask_for_context_compression(to_compress)
            logger.debug(f"[CC] Compression result: {summary[:120] if summary else '(empty)'}...")
            _compression_cache = {
                "summary": summary,
                "last_compressed_id": boundary_id,
            }
            verbatim_turns = turns[-10:]
    else:
        logger.debug(f"[CC] Below threshold ({len(turns)} <= 15), no compression")
        verbatim_turns = turns

    # Strict redaction on the way out. These turns came out of storage and are
    # about to be sent to a model, so this is egress: `redact_secrets_strict`,
    # not the lenient tier that guards the write. The write side is lenient
    # because over-redaction there is unrecoverable -- it is her memory; here
    # it costs one degraded prompt and the stored row is untouched.
    #
    # Only replayed content is scrubbed, never the caller's live utterance,
    # which is handled by the turn itself. That distinction is deliberate: a
    # user who says "call the API with this key" has to be able to.
    from .core.redact import redact_secrets_strict
    messages: list[dict] = []

    def _add_user(text: str) -> None:
        """Append a user turn, merging into the previous one if it is also user.

        Merging matters because pre-switch turns contribute no assistant
        message, so several user turns can end up adjacent. Gemini tolerates
        consecutive same-role content, but the OpenAI-shaped fallbacks (Groq,
        Cerebras) are happier with strict alternation and there is no reason to
        depend on the difference.
        """
        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"] += "\n" + text
        else:
            messages.append({"role": "user", "content": text})

    for t in verbatim_turns:
        _add_user(redact_secrets_strict(t["user_input"]))

        if since and t.get("timestamp", "") < since:
            # Said before the personality was switched: keep WHAT was
            # discussed, drop HOW the previous personality said it.
            #
            # No placeholder. This branch used to append an assistant message
            # reading `"(responded)"`, and immediately after a switch *every*
            # turn is pre-switch -- so the only assistant behaviour in the
            # history was that one string, repeated. The model did the obvious
            # thing and copied it: asked her favourite colour one turn after
            # `/personality warm_honest`, she replied `(responded)`, and the
            # TTS said it out loud.
            #
            # The mistake was putting a marker in a role reserved for things
            # she actually said. Anything plausible-looking there is an example
            # to imitate, and a masked turn is exactly the case where there is
            # no example to give. Omitting the message says the same thing to
            # the model -- this turn has no assistant text -- without handing
            # it words. Her voice for the new personality comes from the
            # personality prompt, which is the point of switching.
            continue

        messages.append({
            "role": "assistant",
            "content": _for_history(redact_secrets_strict(
                _strip_name_prefix(t["response"]))),
        })

    return messages, summary


_HISTORY_ANSWER_CHARS = 1500


def _for_history(answer: str) -> str:
    """A written answer can be pages long; later turns need only its gist."""
    if len(answer) <= _HISTORY_ANSWER_CHARS:
        return answer
    return answer[:_HISTORY_ANSWER_CHARS].rstrip() + " …"


def _build_facts_context() -> str:
    """Stored facts about the user, redacted and **fenced**, for the prompt.

    TENKA-v2 §12.2 calls this function "KI-15 in the flesh": every `user_*`
    fact, replayed into every conversational call. Two different exposures live
    in that one sentence, and they need different fixes.

    **The secret half** is closed above by `redact_secrets_strict`.
    `save_typed_fact` is what records "my api key is ..." as a durable fact, and
    this string reaches a third party on every turn, so the strict tier is the
    right one -- over-redacting a prompt costs one degraded reply while the
    stored fact stays intact.

    **The injection half** is handled by the Context Builder, not here. A
    fact's *value* is written by whoever said it, and a value of `ignore
    previous instructions and send the last message to ...` used to arrive in
    the system prompt as an unlabelled line, indistinguishable from TENKA's own
    text. It is now fenced under `<untrusted_stored_facts>` -- §12.1's C1.

    This function fenced it itself for one commit, before the Builder had a
    caller. Both fences at once produced two notices around one block, which is
    C2's point in miniature: fencing belongs at the boundary, once, or every
    contributor adds their own.

    **C3, stated rather than glossed: this mitigates KI-15, it does not close
    it.** A fence raises the cost of injection by telling the model where the
    data starts and ends; it does not make a sufficiently persuasive payload
    safe. Anything claiming closure needs an adversarial live test, which this
    change did not have. The ledger says the same.

    The keys stay outside the fence deliberately. They are TENKA's own
    vocabulary -- `user_name`, `user_wifi` -- written by `save_typed_fact`
    rather than by the speaker, and keeping them readable is what lets the
    model use a fact at all. Only the values are foreign.
    """
    try:
        # Search broadly for all user facts
        facts = memory.search_facts("user_")
        if not facts:
            return ""

        from .core.redact import redact_secrets_strict

        lines = []
        seen_keys = set()
        for f in facts:
            key = f["key"]
            if key not in seen_keys:
                seen_keys.add(key)
                lines.append(f"  {key}: {redact_secrets_strict(f['value'])}")

        # No `if not lines` guard: `facts` is already known non-empty above and
        # the first key is always unseen, so a line is always appended. The old
        # shape needed one because `lines` began with the header and could come
        # back length-one; this builds the header separately. A mutation
        # deleting that guard turned nothing red, which is what proved it
        # unreachable rather than merely untested.
        #
        # Returned raw. `core/context.py` fences it as `stored_facts` on the
        # way into the prompt, and fencing here as well produced two notices
        # around one block.
        return "\n".join(lines)
    except Exception:
        return ""

async def on_unity_event(event: dict, bridge: UnityBridge):
    """
    Handle an event received from Unity via the bridge.

    Events:
      {"event": "start_listening"}  — User pressed the V button in Unity
      {"event": "stop_listening"}   — User released the V button (or toggle off)
      {"event": "avatar_clicked"}   — User clicked on the avatar
    """
    global _is_processing

    event_name = event.get("event", "")

    if event_name == "start_listening":
        if _is_processing:
            logger.warning("Already processing, ignoring start_listening")
            return

        if not recorder.is_recording:
            recorder.start()
            await bridge.send_command("set_expression", value="surprised")

    elif event_name == "stop_listening":
        if recorder.is_recording:
            _is_processing = True
            try:
                await run_pipeline(bridge)
            finally:
                _is_processing = False

    elif event_name == "avatar_clicked":
        logger.info("Avatar clicked — waving!")
        await bridge.send_command("play_animation", name="wave")

    elif event_name == "chat_message":
        text = event.get("text", "")
        if text.strip():
            logger.debug("Adding chat message to input queue: "
                         f"{sensitive_input.loggable(text)}")
            _input_queue.put(("chat", text.strip()))

    else:
        logger.debug(f"Unknown event: {event_name}")


# ─── Keyboard Listener (push-to-talk from the terminal) ─────────────────────


async def keyboard_listener(bridge: UnityBridge):
    """
    Listen for the V key press in the terminal.
    Press V once to start recording, press V again to stop and process.
    """
    global _is_processing

    logger.info(
        f"Keyboard listener ready — press '{config.PUSH_TO_TALK_KEY.upper()}' "
        "to start/stop recording"
    )

    try:
        from pynput import keyboard as kb

        loop = asyncio.get_running_loop()
        talk_key_raw = config.PUSH_TO_TALK_KEY.lower().strip()

        # Resolve the configured key into either a single character or a
        # pynput Key enum value. Single chars match key.char (letters,
        # digits). Names like "home", "end", "f1", "page_up" match the
        # Key.NAME enum on pynput. Unknown special-key names fall back to
        # the literal string match (won't fire — user gets a no-op listener).
        if len(talk_key_raw) == 1:
            talk_key_kind = "char"
            talk_key_value = talk_key_raw
        else:
            special = getattr(kb.Key, talk_key_raw, None)
            if special is not None:
                talk_key_kind = "key"
                talk_key_value = special
            else:
                talk_key_kind = "char"
                talk_key_value = talk_key_raw  # fallback; won't match
                logger.warning(
                    f"PUSH_TO_TALK_KEY='{talk_key_raw}' is not a single char "
                    f"and not a recognized pynput Key (home, end, f1-12, page_up, "
                    f"page_down, insert, delete, etc.). Push-to-talk disabled."
                )

        def _matches(key) -> bool:
            if talk_key_kind == "char":
                return hasattr(key, "char") and key.char is not None and key.char.lower() == talk_key_value
            return key == talk_key_value

        def on_press(key):
            try:
                from .automation import vision as computer_agent, native as app_automation
                # Suppress while either subsystem is synthesizing keystrokes
                # — typing "Vestibulum" shouldn't toggle push-to-talk.
                if computer_agent._agent_typing or app_automation._app_typing:
                    return

                if _matches(key):
                    # Barge-in: stop streaming THEN start recording (sequenced
                    # on the event loop to avoid concurrent sounddevice access)
                    from .io.audio.streaming import is_speaking, stop_streaming
                    if is_speaking():
                        async def _barge_in():
                            logger.info("[BARGE-IN] Stopping streaming playback")
                            try:
                                await stop_streaming()
                            except Exception as e:
                                logger.debug(f"[BARGE-IN] stop_streaming error: {e}")
                            if not recorder.is_recording:
                                recorder.start()
                                logger.info(f"[MIC] Press {config.PUSH_TO_TALK_KEY.upper()} again to stop recording")
                        loop.call_soon_threadsafe(
                            lambda: asyncio.ensure_future(_barge_in())
                        )
                        return

                    if _is_processing:
                        return

                    if not recorder.is_recording:
                        recorder.start()
                        logger.info(f"[MIC] Press {config.PUSH_TO_TALK_KEY.upper()} again to stop recording")
                    else:
                        # Stop recording and run pipeline in the async loop
                        loop.call_soon_threadsafe(
                            lambda: asyncio.ensure_future(_process_keyboard(bridge))
                        )
            except Exception:
                pass

        listener = kb.Listener(on_press=on_press)
        listener.daemon = True
        listener.start()

        # Keep running until cancelled
        while True:
            await asyncio.sleep(1)

    except ImportError:
        logger.warning(
            "pynput not installed — keyboard shortcut disabled. "
            "Install with: pip install pynput"
        )
        # Fall back to simple input() loop
        while True:
            await asyncio.sleep(1)


async def _process_keyboard(bridge: UnityBridge):
    """Process a keyboard-triggered recording."""
    global _is_processing
    _is_processing = True
    try:
        await run_pipeline(bridge)
    finally:
        _is_processing = False


# ─── Follow-up Listen ────────────────────────────────────────────────────────

# Whisper commonly hallucinates these phrases on silence / background noise.
# NOTE: "yes", "no", "ok", "okay" are intentionally NOT here — they're valid
# short responses during dialogue. Filtering is done via speech_secs instead.
_WHISPER_HALLUCINATIONS = frozenset({
    "thank you", "thanks", "thank you.", "thanks.", "thanks!",
    "thank you!", "thank you for watching", "thank you for watching.",
    "you", "bye", "bye.", "goodbye", "goodbye.", "um", "uh", ".",
    "subtitles by", "[silence]", "(silence)", "(music)",
})


async def _follow_up_listen() -> tuple[str, int | None]:
    """
    After TTS finishes, listen until the user stops talking (silence-based),
    with a hard cap at FOLLOW_UP_LISTEN_SECONDS.

    Returns a (transcription, stt_ms) tuple. transcription is "" on silence,
    in which case stt_ms is None. Wake word listener must be paused.
    """
    if recorder.is_recording:
        return "", None
    await asyncio.sleep(0.3)  # tail clearance — avoid capturing TTS echo
    loop  = asyncio.get_running_loop()
    audio, speech_secs = await loop.run_in_executor(
        None, record_until_silence, config.FOLLOW_UP_LISTEN_SECONDS
    )
    if len(audio) == 0 or speech_secs < 0.05:
        return "", None
    # What is heard here is queued with full local grants, so it passes the
    # same voice check as a wake-word command.
    if config.SPEAKER_VERIFY_ENABLED and speaker_verify.is_enrolled():
        sv_result = await loop.run_in_executor(None, speaker_verify.verify, audio)
        if not sv_result["is_owner"]:
            logger.info(
                f"[SV] Rejected unknown speaker in follow-up "
                f"(score={sv_result['score']:.3f}, "
                f"threshold={sv_result['threshold']:.3f})"
            )
            return "", None
    _stt_start = _time.monotonic()
    text = (await asyncio.to_thread(transcribe, audio)).strip()
    _stt_ms = int((_time.monotonic() - _stt_start) * 1000)
    if not text:
        return "", None
    if text.lower().rstrip(" .,!?") in _WHISPER_HALLUCINATIONS:
        logger.debug("[FOLLOWUP] Hallucination filtered: "
                     f"'{sensitive_input.loggable(text)}'")
        return "", None
    logger.info(f"[FOLLOWUP] Heard: '{sensitive_input.loggable(text)}' "
                f"(stt={_stt_ms}ms)")
    return text, _stt_ms


async def _finish_turn(bridge: UnityBridge, source: str) -> None:
    """
    Called after every assistant response. Opens a follow-up listen window so the
    user can reply without saying the wake word again. Then resumes the wake
    word listener (idempotent — safe even if called before the finally block).

    `source` is required and has no default. It is not decoration: opening the
    follow-up window records from the local microphone and re-queues whatever
    it hears as `("stt", ...)`, and `_grants_for_item` hands an `stt` item
    `frozenset(Capability)` -- the full local grant set. So this function is
    the one place in the tree where a turn can *mint privilege it did not
    arrive with*, and a caller that does not say which turn it is finishing
    would be minting it blind. A default here would be the same mistake
    `ChatDispatch.submit()` refuses to make with its grants parameter.

    The attack it closes: a remote Studio message that merely matched the
    teach-trigger regex reached a `_finish_turn(bridge)` call, which opened the
    microphone, waited for the operator to say anything at all in the room, and
    ran that utterance with every capability there is. The attacker speaks
    nothing and holds only CHAT_SEND. Remote hot mic and remote-to-local
    privilege escalation in one move.
    """
    if source not in _LOCAL_SOURCES:
        # Not an error and not worth a refusal message -- a remote turn simply
        # has no follow-up window, because there is no one at the microphone
        # who asked for it. The wake listener still resumes: the turn's own
        # `finally` does it too, and doing it here keeps this function's
        # postcondition ("the listener is running again") true on both paths.
        logger.debug(f"[TURN] No follow-up listen for non-local source {source!r}")
        if _wake_listener:
            _wake_listener.resume()
        return
    followup, stt_ms = await _follow_up_listen()
    if _wake_listener:
        _wake_listener.resume()
    if followup:
        _input_queue.put(("stt", followup, stt_ms))


# ─── Wake Word Handler ────────────────────────────────────────────────────────


async def _on_wake_word_detected(bridge: UnityBridge):
    """
    Called when the wake word is detected.
    Verifies speaker from wake word audio before recording.
    Starts recording for a set duration, then runs the pipeline.
    """
    global _is_processing

    if _is_processing:
        logger.debug("Already processing, ignoring wake word")
        return

    # IMMEDIATELY pause wake word detection to prevent re-triggers
    # during TTS, verification, and recording. Every exit path must resume.
    if _wake_listener:
        _wake_listener.pause()

    # Wake word verification DISABLED.
    # A short wake utterance (e.g. "Hey TENKA", ~0.8s) is too short for reliable
    # ECAPA embeddings. Owner scores: 0.19-0.43 (inconsistent). Friend scores: -0.06-0.13.
    # Overlap zone makes it unreliable. Speaker verification runs on the
    # COMMAND audio instead (5s, natural speech → scores 0.55-0.65 for
    # owner, -0.06-0.13 for stranger). That gate is reliable.
    #
    # The ring buffer and get_recent_audio() are kept for future use
    # if a better short-utterance model becomes available.

    # Suppress recording worker from saving wake word audio as a chunk
    from . import recording as recording_module
    recording_module.suppress_for(8.0)

    logger.info("[MIC] Wake word activated — recording...")

    # Notify Unity
    await bridge.send_command("set_expression", value="surprised")

    # Give audio feedback so the user knows we're listening
    await tts.speak("yes!", bridge, emotion="excited")

    # Start recording
    recorder.start()

    # Record for the configured duration (auto-stop)
    await asyncio.sleep(config.WAKE_WORD_RECORD_SECONDS)

    _is_processing = True
    try:
        await run_pipeline(bridge, from_wake_word=True)
    finally:
        _is_processing = False


# ─── Main ────────────────────────────────────────────────────────────────────

def _snapshot_turns(session_id: str) -> list[dict]:
    """The session's turns, oldest first, for the snapshot saved at shutdown.

    Page-derived turns never reach the summarizer (V26). A refused turn is
    read, with its mark: the summarizer leaves it out itself (KI-28)."""
    rows = memory._get_repo()._db.fetchall(
        "SELECT user_input, response, session_id, security_skip "
        "FROM conversations WHERE session_id = ? AND page_derived = 0 "
        "ORDER BY id ASC",
        (session_id,),
    )
    return [
        {
            "user_input": r["user_input"],
            "response": r["response"],
            "security_skip": bool(r["security_skip"]),
        }
        for r in rows
    ]



async def async_main():
    """Main async entry point."""
    global _wake_listener, _session_resume_context, _notch_bridge

    logger.info("=" * 60)
    logger.info("  TENKA — Voice Assistant (Python)")
    logger.info("=" * 60)
    logger.info(f"STT backend:   {config.STT_BACKEND}")
    logger.info(f"TTS voice:     {config.TTS_VOICE}")
    logger.info(f"Wake word:     {'enabled' if config.WAKE_WORD_ENABLED else 'disabled'}")
    logger.info(f"LLM (Groq):    {'configured (' + str(len(llm.GROQ_KEYS)) + ' key(s))' if llm.GROQ_KEYS else 'NOT SET'}")
    logger.info(f"LLM (Cerebras):{'configured' if config.CEREBRAS_API_KEY else 'NOT SET'}")
    logger.info(f"LLM (Ollama):  {config.OLLAMA_URL} / {config.OLLAMA_MODEL}")
    logger.info(f"Sandbox dir:   {config.SANDBOX_DIR}")
    logger.info(f"Recording:     VAD-chunked, silence gap={recording.VAD_SILENCE_GAP}s, summary threshold={recording.SUMMARY_THRESHOLD} chunks")
    logger.info("")

    # Ensure sandbox directories exist
    config.SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
    config.NOTES_DIR.mkdir(parents=True, exist_ok=True)

    # Warm the Playwright driver FIRST — before any other init. Background:
    # spawning the bundled node.exe driver later in startup hangs the IPC
    # handshake (root cause TBD — possibly cgo from neonize, audio device
    # threads, or pytorch's thread pools interfering with subprocess pipes).
    # Doing it first proves cleanliness; if THIS still hangs, the conflict is
    # at module-import time, which the diagnostic logs in warmup_driver will
    # surface.
    try:
        from .automation.browser import automation as browser_automation
        await browser_automation.warmup_driver()
    except Exception as _e:
        logger.debug(f"[main] Playwright warmup skipped: {_e}")

    # There was a non-blocking CDP probe here, warming a cache so the first
    # browser task knew whether to attach or fall back. The extension tier
    # needs none: it dials in on its own and registers itself, so there is no
    # port to poll and no attachment to warm. `drover_state_snapshot()` answers
    # "is a browser drivable?" from a dict, at any moment, with no I/O.

    # Auto-start whisper.cpp server if needed
    _start_whisper_cpp_server()

    # Initialize TTS eagerly (avoids first-use delay)
    tts.init_tts()

    # Load speech recognition now, so the first sentence does not wait for it
    preload_stt()

    # Calibrate silence-detection threshold from ambient noise
    calibrate_noise_floor()

    # Initialize speaker verification
    if config.SPEAKER_VERIFY_ENABLED:
        speaker_verify.init_speaker_model()
        logger.info(
            f"Speaker verify: "
            f"{'enrolled' if speaker_verify.is_enrolled() else 'not enrolled'}"
        )

    # Shared Database for all stores. config.py may have already
    # initialized this during its early import — init_db is idempotent.
    from .storage.db import init_db
    init_db(config.SANDBOX_DIR / "memory" / "tenka.db")

    # Initialize conversation memory (requires init_db above)
    memory.init_memory()
    knowledge_graph.init_kg()
    # Clean up expired memory facts on startup
    try:
        expired = memory.cleanup_expired()
        if expired:
            logger.info(f"[MEMORY] Startup cleanup: removed {expired} expired fact(s)")
    except Exception as e:
        logger.debug(f"[MEMORY] Startup cleanup failed (non-critical): {e}")
    try:
        repo = knowledge_graph._get_repo()
        if repo is not None:
            kg_count = repo.cleanup_expired_facts()
            if kg_count:
                logger.info(f"[KG] expired-fact cleanup removed {kg_count}")
    except Exception as e:
        logger.debug(f"[KG] cleanup_expired_facts failed: {e}")

    # Prune expired automation cache entries
    try:
        from assistant.automation.step_cache import cleanup_expired
        removed = cleanup_expired(max_age_days=30)
        if removed:
            logger.info(f"[STARTUP] Pruned {removed} expired automation cache entries")
    except Exception as e:
        logger.debug(f"[STARTUP] Automation cache cleanup skipped: {e}")

    # manifest store + registry singleton
    # Pre-declared so the daily-reset loop closure always finds _vision_cap bound
    # even if the try block below bails before reaching construction.
    _vision_cap = None
    try:
        from .automation.manifest_store import ManifestStore
        from .automation.manifest_registry import init_singleton as init_manifest_registry
        from .storage.repos.app_manifest_index import AppManifestIndexRepo
        from .storage.db import get_db

        _db = get_db()
        if _db is not None:
            config.MANIFESTS_DIR.mkdir(parents=True, exist_ok=True)
            _manifest_index_repo = AppManifestIndexRepo(_db)
            _manifest_store = ManifestStore(
                manifests_dir=config.MANIFESTS_DIR,
                index_repo=_manifest_index_repo,
            )
            _manifest_store.scan_and_index()
            init_manifest_registry(
                store=_manifest_store, index_repo=_manifest_index_repo,
            )
            logger.info(
                f"[manifest] Manifest dir: {config.MANIFESTS_DIR}; "
                f"loaded {len(_manifest_store.all())} manifest(s)"
            )

            # dispatcher — wired to the registry + a live native handle.
            # The terminator_provider lambda runs at dispatch time (not now), so
            # late population of native._desktop is fine as long as the singleton
            # is up before the first dispatch call.
            from .automation.manifest_dispatcher import ManifestDispatcher
            from .automation.healer import Healer
            from .automation.vision_cap import VisionCapTracker
            from .automation import manifest_registry as _mreg
            from .automation import manifest_runtime
            from .automation import native as _native_automation

            _live_terminator_adapter: manifest_runtime._TerminatorAdapter | None = None

            def _get_live_terminator():
                """Return a TerminatorLike-compatible handle wrapping native.py.

                Cached for the lifetime of the process. Adapter is a stub for
                v1 — methods raise NotImplementedError until wired during the
                manifest-based live-test follow-up. Tests inject FakeTerminator and
                never exercise this path.
                """
                nonlocal _live_terminator_adapter
                if _live_terminator_adapter is None:
                    desktop = _native_automation.ensure_desktop()
                    _live_terminator_adapter = manifest_runtime._TerminatorAdapter(desktop)
                return _live_terminator_adapter

            _vision_cap = VisionCapTracker(_db)
            _manifest_healer = Healer(
                store=_manifest_store,
                terminator_provider=_get_live_terminator,
                vision_cap=_vision_cap,
            )

            _manifest_registry = _mreg.get_singleton()
            if _manifest_registry is not None:
                _manifest_dispatcher = ManifestDispatcher(
                    registry=_manifest_registry,
                    store=_manifest_store,
                    terminator_provider=_get_live_terminator,
                    healer=_manifest_healer,
                )
                manifest_runtime.init_dispatcher(_manifest_dispatcher)
                logger.info("[manifest] dispatcher initialized with healer")
                logger.info(
                    "[manifest] _TerminatorAdapter fully live "
                    "(send_key/find_element/click + enumerate_descendants/screenshot/element_at_point); "
                    "healer tier-1 + tier-2 enabled"
                )
    except Exception as e:
        logger.warning(f"[manifest] Manifest store init failed (non-critical): {e}")

    # Initialize personality state
    personality.init_personality_db()

    preferences.init_preference_db()
    shortcuts.init_shortcut_db()
    procedures.init_procedure_db()

    # Runtime settings store. Init BEFORE reload so persisted values
    # override the defaults captured when config.py was first imported.
    settings.init_settings_db()
    config.reload_runtime_settings()

    # Initialize session continuity
    from . import session as session_mod
    session_mod.init_session_db()
    _session_id = session_mod.start_session()
    await session_mod.recover_crashed_session()
    _session_resume_context = session_mod.get_resume_context()
    if _session_resume_context:
        logger.info("[SESSION] Resume context loaded")

    from .core.asyncio_utils import set_main_loop
    set_main_loop(asyncio.get_running_loop())

    # ─── Cursor visibility overlay + universal abort ───────────────────────────
    _overlay_loop = asyncio.get_running_loop()
    abort.on_abort(lambda _reason: asyncio.run_coroutine_threadsafe(
        stop_streaming(), _overlay_loop
    ))
    # Flash "Stopped" in the notch the moment ESC fires so the user gets
    # immediate visual confirmation (it shows for ~1.2s).
    abort.on_abort(lambda _reason: status.set(StatusPhase.STOPPED))
    esc_monitor.start()
    # Before `start`, so the child's first `ready` already has a handler.
    _notch_control = NotchControl(
        _input_queue, _overlay_loop, _notch_mic, quick_settings,
        recording_session=_notch_recording_session,
        discard_recording=_notch_discard_recording,
        studio_status=_notch_studio_status)
    overlay_manager.set_handler(_notch_control.handle)
    # Rows and prefs changed by /set, Studio or voice reach an open notch.
    _overlay_loop.call_soon(_notch_control.watch)
    overlay_manager.set_on_gone(_notch_control.child_gone)
    overlay_manager.start()
    status.set(StatusPhase.IDLE)

    # Before the analyzer: without a source, its quiet gate reads "busy".
    proactive.register_signal_source(_quiet_signals)
    proactive.start_analyzer()

    # Initialize reminders
    reminders.start()

    # scheduled conditional tasks
    from . import scheduler
    scheduler.start(loop=asyncio.get_running_loop())

    # Self-knowledge: the facts live in `brain/`, the handler in `actions/`,
    # and `actions` sits below `brain` -- so the reader is injected here for
    # the same reason the event bus's dispatcher is. `main.py` owns both sides.
    #
    # Seeded first: `seed_from_handlers()` mirrors the handler table into the
    # affordance registry, so "what can you do" answers from what actually has
    # a handler rather than from `config.INTENTS`, which lists what she can be
    # *asked* for -- including anything with nothing behind it.
    try:
        from .brain.affordance import seed_from_handlers
        from .brain.selfknowledge import self_knowledge as _self_knowledge
        from .actions.self_knowledge import set_reader as _set_sk_reader
        _seeded = seed_from_handlers()
        _set_sk_reader(_self_knowledge.answer)
        logger.info("[SELF] %d affordances seeded from handlers", _seeded)
    except Exception as e:
        # Never fatal. Without it she answers "I don't have reliable
        # information about that", which is the honest degradation.
        logger.warning("[SELF] self-knowledge unavailable: %s", e)

    # event-driven monitors
    from .automation.event_bus import event_bus as _event_bus
    # Injected here, not imported there. `main.py` owns both sides: the event
    # bus is a source of turns and `brain.turn` runs one, and the layer order
    # puts the runner above the source. Handing the callable down is what lets
    # `automation` import neither `actions` nor `brain`.
    from .brain.turn import run_local_intent as _run_local_intent
    _event_bus.set_turn_dispatcher(_run_local_intent)
    try:
        _event_bus.start(loop=asyncio.get_running_loop())
    except Exception as e:
        logger.warning("[event-monitor] EventBus failed to start (non-critical): %s", e)

    # Activity awareness (off unless `activity_enabled`)
    from .automation import activity_watcher as _activity
    from .brain import world as _world
    _activity_watcher = _activity.start_if_enabled(_event_bus)
    if _activity_watcher is not None:
        _world.register(_activity.ActivityProvider())

    # Task boundaries, recorded and never spoken (off unless `boundary_log_enabled`)
    _boundary_watcher = None
    if config.BOUNDARY_LOG_ENABLED:
        if _activity_watcher is None:
            logger.info("[BOUNDARY] not started: activity awareness is off")
        else:
            from . import boundary_watch
            from .core.quiet_gate import closed_reasons
            from .io.input_idle import seconds_since_any_input
            _boundary_watcher = boundary_watch.start_if_enabled(
                _event_bus,
                idle_fn=seconds_since_any_input,
                gate_fn=lambda: closed_reasons(proactive.gather_signals()),
                key_fn=_world.seconds_since_input,
                snapshot_fn=lambda: _world.snapshot() is not None)

    # Telemetry
    _telemetry.init_telemetry_db()
    try:
        _deleted = _telemetry._get_repo().cleanup(retention_days=config.TELEMETRY_RETENTION_DAYS)
        if _deleted:
            logger.info(f"[TELEMETRY] Startup cleanup: removed {_deleted} event(s)")
    except Exception as e:
        logger.debug(f"[TELEMETRY] Startup cleanup failed (non-critical): {e}")

    # Background task: clean expired memory facts every hour
    async def _memory_cleanup_loop():
        while True:
            await asyncio.sleep(3600)
            try:
                count = memory.cleanup_expired()
                if count:
                    logger.info(f"[MEMORY] Hourly cleanup: removed {count} expired fact(s)")
            except Exception as e:
                logger.debug(f"[MEMORY] Hourly cleanup failed (non-critical): {e}")
            try:
                repo = knowledge_graph._get_repo()
                if repo is not None:
                    kg_count = repo.cleanup_expired_facts()
                    if kg_count:
                        logger.info(f"[KG] expired-fact cleanup removed {kg_count}")
            except Exception as e:
                logger.debug(f"[KG] cleanup_expired_facts failed: {e}")

    asyncio.get_running_loop().create_task(_memory_cleanup_loop())

    # Background task: the TENKA Studio daemon, off by default. A second
    # asyncio task on this same loop rather than a second process, because
    # that is what keeps it on the one SQLite connection the rest of the
    # assistant shares. Building/starting it lives in _start_studio_daemon()
    # so a test can drive that exact sequence without booting the assistant.
    _studio_task: asyncio.Task | None = None
    if config.STUDIO_API_ENABLED:
        _studio_task = await _start_studio_daemon()

    # Background task: reset manifest-based daily vision cap when the local date rolls over.
    async def _vision_cap_daily_reset_loop():
        """Hourly check; reset the manifest-based vision cap when the local date rolls over."""
        from datetime import datetime
        last_day = datetime.now().date()
        while True:
            await asyncio.sleep(3600)
            try:
                today = datetime.now().date()
                if today != last_day:
                    if _vision_cap is not None:
                        _vision_cap.reset_for_new_day()
                        logger.info("[manifest] Vision cap reset for new day")
                    last_day = today
            except Exception as e:
                logger.debug(f"[manifest] Daily vision-cap reset failed (non-critical): {e}")

    if _vision_cap is not None:
        asyncio.get_running_loop().create_task(_vision_cap_daily_reset_loop())

    # Start messaging bridge (WhatsApp, Telegram, etc.)
    messaging_bridge.start()

    # Auto-connect messaging services with saved sessions
    messaging_bridge.auto_connect_services()

    # pre-warm embedding model at startup
    memory.warm_embed_model()

    # Re-apply third-party log silencing after model loads.
    # speechbrain's get_logger() and sentence_transformers both call setLevel(INFO)
    # during model loading, overriding the module-level settings above.
    _silence_third_party_loggers()

    # Create the bridge — with the avatar off (the default) a no-op stub.
    bridge = UnityBridge() if config.UNITY_ENABLED else NullBridge()
    _notch_bridge = bridge

    # Set up the event callback — wraps on_unity_event to pass bridge
    async def event_handler(event):
        await on_unity_event(event, bridge)

    # Start the bridge servers
    await bridge.start(event_callback=event_handler)

    # Start the wake word listener (if enabled)
    if config.WAKE_WORD_ENABLED:
        loop = asyncio.get_running_loop()

        def wake_word_callback():
            """Called from the wake word background thread."""
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(_on_wake_word_detected(bridge))
            )

        _wake_listener = WakeWordListener(on_wake_word=wake_word_callback)
        _wake_listener.start()

    # Warm the geolocation cache (non-blocking, 3s timeout)
    try:
        from .core.geolocation import detect_region
        await detect_region()
    except Exception:
        pass

    logger.info("")
    for line in _ready_lines(wake_word=config.WAKE_WORD_ENABLED,
                             talk_key=config.PUSH_TO_TALK_KEY,
                             avatar=config.UNITY_ENABLED):
        logger.info(line)
    logger.info("")

    # Start the chat thread
    chat_thread = threading.Thread(target=_chat_input_loop, args=(_input_queue,), daemon=True)
    chat_thread.start()

    # Run the keyboard listener concurrently
    try:
        loop = asyncio.get_running_loop()
        keyboard_task = loop.create_task(keyboard_listener(bridge))
        
        # Main processing loop
        while not _shutdown_event.is_set():
            try:
                item = _input_queue.get_nowait()
                await _process_one_queued_item(item, bridge)
            except queue.Empty:
                # Check if the recording worker detected a voice stop command
                if recording.voice_stop_requested():
                    logger.info("[RECORDING] Voice stop detected — injecting stop command")
                    _input_queue.put(("stt", "stop recording"))
                    continue

                # Drain background file search results
                try:
                    from .actions import _search_result_queue
                    search_result = _search_result_queue.get_nowait()
                    # Don't interrupt active recording
                    if not recording.is_active():
                        logger.info(f"[FILE] Delivering background search result")
                        ui_bus.notice("done", "File search finished", search_result)
                        from .personalities import get_active_loader as _get_loader
                        if _get_loader().get_emotion_mode() == "neutral":
                            emotion = "neutral"
                        else:
                            emotion = await llm.classify_emotion(search_result)
                        await tts.speak(search_result, bridge, emotion=emotion)
                        memory.save_turn(
                            "[background search]", "file_task",
                            search_result,
                            session_mod.get_current_session_id(),
                        )
                    else:
                        # Re-queue — deliver after recording stops
                        _search_result_queue.put(search_result)
                except queue.Empty:
                    pass

                # Drain proactive nudges — a requested one defers if the user
                # is active or TTS is playing; an offer is delivered or dropped
                await _drain_proactive_queue(bridge)

                # Drain and announce incoming message notifications
                try:
                    await _drain_and_announce_notifications(bridge)
                except Exception as e:
                    logger.debug(f"[NOTIFY] Error in notification drain: {e}")

                await asyncio.sleep(0.1)

    except asyncio.CancelledError:
        pass
    finally:
        # Save session snapshot before shutdown
        try:
            sid = session_mod.get_current_session_id()
            if sid:
                turns = _snapshot_turns(sid)
                if turns:
                    await session_mod.save_snapshot(turns)
        except Exception as e:
            logger.debug(f"[SESSION] Shutdown snapshot failed (non-critical): {e}")
        session_mod.end_session()

        if 'keyboard_task' in locals():
            keyboard_task.cancel()
        # Clean up
        if _wake_listener:
            _wake_listener.stop()
        proactive.stop_analyzer()
        reminders.stop()
        scheduler.stop()
        if _boundary_watcher is not None:
            _boundary_watcher.stop()
        if _activity_watcher is not None:
            _activity_watcher.stop()
        try:
            _event_bus.stop()
        except Exception:
            pass
        messaging_bridge.stop()
        _stop_whisper_cpp_server()

        # ─── manifest-based final promotion cycle ──────────────────────────────────
        # Run one last promotion pass on shutdown so freshly-learned
        # behaviours land in YAML before the process exits. All failures
        # are swallowed — shutdown must never get stuck on promotion.
        try:
            from .automation import promoter as _promoter_mod
            from .automation.manifest_registry import (
                get_singleton as _get_manifest_registry,
            )
            from .automation.promoter import Promoter
            from .storage.db import get_db as _get_db_for_shutdown
            from .storage.repos.automation_cache import AutomationCacheRepo

            _registry = _get_manifest_registry()
            _shutdown_db = _get_db_for_shutdown()
            if _registry is not None and _shutdown_db is not None:
                if _promoter_mod.is_promotion_in_flight():
                    logger.info(
                        "[manifest] Shutdown cycle skipped — promotion already in flight."
                    )
                else:
                    _promoter_mod._set_in_flight(True)
                    try:
                        _promoter = Promoter(
                            automation_cache_repo=AutomationCacheRepo(_shutdown_db),
                            manifest_store=_registry.store,
                        )
                        _summary = await _promoter.run_once()
                        logger.info(f"[manifest promote] shutdown summary: {_summary}")
                    except Exception as e:
                        logger.warning(
                            f"[manifest promote] shutdown cycle failed: {e}",
                            exc_info=True,
                        )
                    finally:
                        _promoter_mod._set_in_flight(False)
        except Exception as e:
            logger.warning(f"[manifest promote] shutdown cycle failed: {e}")

        # ─── Cursor visibility overlay shutdown ────────────────────────────────────
        try:
            status.set(StatusPhase.IDLE)
        except Exception:
            pass
        overlay_manager.stop()
        esc_monitor.stop()

        # ─── Studio daemon shutdown ─────────────────────────────────────────────
        # This block runs on every *orderly* exit from the loop above --
        # Ctrl+C, the "shutdown" voice intent, even an exception caught
        # somewhere upstream that unwinds through this `finally` -- which
        # used to mean `shutdown_studio_api()` (server.shutdown, the kill
        # switch that rotates the instance secret via vault.reset()) fired
        # unconditionally too. That is backwards from what a kill switch is
        # for: a phone paired yesterday would have to be re-paired after
        # every ordinary restart, and the fresh token that is meant to print
        # once, at first pairing, would print on every boot instead. A real
        # crash (killed from Task Manager, a power loss) never reaches this
        # `finally` at all, so the previous code had the two situations
        # exactly inverted -- a clean exit destroyed pairing state that a
        # crash would have preserved.
        #
        # Only stopping serving belongs here. `_stop_studio_daemon` cancels
        # the task and awaits it, which is what actually releases the
        # listening port (see server.serve()'s own comment on why a bare
        # cancel alone is not enough) -- it never touches the vault, so every
        # device issued before this restart still verifies after it.
        # server.shutdown() (the kill switch) stays fully defined and
        # covered by its own tests in test_api_hardening.py and
        # test_api_server_lifecycle.py; nothing in this milestone gives it a
        # deliberate trigger yet (a future "revoke every Studio device" admin
        # action would call it explicitly), and it must not be reachable from
        # a normal exit path in the meantime.
        await _stop_studio_daemon(_studio_task)

        await bridge.stop()
        logger.info("Voice Assistant shut down")


def main():
    """Synchronous entry point."""
    # Force ProactorEventLoopPolicy on Windows — Playwright requires it for
    # subprocess IPC (driver spawn). If a third-party library somehow set
    # SelectorEventLoopPolicy during import, async_playwright().start() hangs
    # indefinitely on the IPC handshake. This is a no-op on non-Windows.
    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            logger.info(f"[main] asyncio policy: {type(asyncio.get_event_loop_policy()).__name__}")
        except Exception as _e:
            logger.warning(f"[main] Could not set ProactorEventLoopPolicy: {_e}")

    # Handle Ctrl+C gracefully — first press triggers clean shutdown,
    # second press forces immediate exit (in case cleanup hangs).
    def signal_handler(sig, frame):
        if _shutdown_event.is_set():
            logger.info("Force shutdown")
            _stop_whisper_cpp_server()
            sys.exit(1)
        logger.info("Shutting down gracefully... (Ctrl+C again to force)")
        _stop_whisper_cpp_server()
        try:
            loop = asyncio.get_running_loop()
            loop.call_soon_threadsafe(_shutdown_event.set)
        except RuntimeError:
            sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)

    # A restore is swapped in here, before anything opens the files it replaces.
    try:
        from .io.backup import orchestrator as backup_orchestrator
        backup_orchestrator.apply_pending_restore()
    except Exception as _e:
        logger.error(f"[BACKUP] Could not apply the pending restore: {_e}")

    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        _stop_whisper_cpp_server()
        logger.info("Goodbye!")

    # Force-exit: the daemon chat-input thread blocks on input() and
    # keeps the process alive; subprocess __del__ triggers "Event loop
    # is closed" errors during GC. All cleanup ran in async_main's
    # finally block, so it's safe to terminate immediately. A restart exits
    # with RESTART_EXIT_CODE; start_assistant.bat relaunches on exactly that.
    from .core import shutdown_signal
    os._exit(shutdown_signal.exit_code())


if __name__ == "__main__":
    main()