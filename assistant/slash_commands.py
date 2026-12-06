"""
slash_commands.py — Runtime Config Slash Commands

Zero-LLM-cost command parser for user-facing runtime config. Recognized at
the very top of the text pipeline, before teaching/shortcuts/intent.

Grammar:
    /help                          → show command list
    /config                        → list every registered setting + value
    /config <key>                  → show one setting's value + description
    /set <key> <value>             → write a value (persists across sessions)
    /reset <key>                   → revert a setting to its default
    /<key>                         → shortcut for /config <key>
    /<key> <value>                 → shortcut for /set <key> <value>

Reserved command names (cannot collide with setting keys): help, config, set, reset.
Every other /word is treated as a setting shortcut.
"""

import sys
from typing import Optional

from . import config, settings


RESERVED = {"help", "config", "set", "reset", "compress", "promote", "studio", "activity"}


# ─── Resolving the running `assistant.main` ────────────────────────────────


def _resolve_running_main():
    """Return the actual running `assistant.main` module object, not a
    second, disconnected import of it.

    `start_assistant.bat` launches the daemon as `python -m assistant.main`.
    Running a module with `-m` executes it under the name `__main__` --
    Python does **not** additionally register it in `sys.modules` under its
    dotted name `"assistant.main"`. So when this module later does a plain
    `import assistant.main as main_mod`, Python finds nothing under that
    dotted name and imports `assistant/main.py` a *second* time, producing
    a brand-new module object whose globals (`_studio_pair_store`,
    `_compression_cache`, ...) sit at their initial values forever --
    permanently disconnected from the one the daemon is actually running.
    Writes through that second object vanish; reads from it are always
    stale. This is exactly the bug that made `/studio pair` insist the
    daemon "is not running" while it was serving requests.

    No unit test can see this by accident: every test imports
    `assistant.main` normally (`import assistant.main` or
    `from assistant import main`), which *does* register it under its
    dotted name on first import, so a test process only ever has one
    module object. The split only happens when the *entry point itself*
    -- the process's `__main__` -- was launched with `-m`.

    The discriminator: a module executed via `-m` is reachable as
    `sys.modules["__main__"]`, and Python stamps its `__spec__.name` with
    the dotted name it was launched under (`"assistant.main"` here).
    Nothing else sets that reliably. So:

    - If `__main__` exists, has a `__spec__`, and that spec's name is
      `"assistant.main"` -- `__main__` *is* the running daemon; return it.
    - Otherwise -- `__main__` absent, `__spec__` missing/`None` (REPL,
      frozen build), or `__main__` is some *other* program that merely
      imports this assistant as a library -- fall back to a plain import.
      That import is correct in all of those cases: under pytest, under
      `python assistant/main.py` (no `-m`), and when embedded elsewhere,
      `assistant.main` was (or will be) imported normally, so the plain
      import returns the one true module object.
    """
    main_as_entry = sys.modules.get("__main__")
    spec = getattr(main_as_entry, "__spec__", None)
    if spec is not None and getattr(spec, "name", None) == "assistant.main":
        return main_as_entry

    import assistant.main as main_mod
    return main_mod


# ─── Background task strong-refs ───────────────────────────────────────────
# asyncio's _all_tasks is a WeakSet, so a fire-and-forget create_task() can
# be garbage-collected before it completes, silently killing the cycle with
# no log entry. Holding our own strong references in this set — and using
# the standard discard-on-done callback — prevents that.
_background_tasks: set = set()


HELP_TEXT = """Runtime config commands:
  /config                    — list all settings
  /config <key>              — show one setting's value + description
  /set <key> <value>         — set a value (persists across sessions)
  /reset <key>               — revert to default
  /compress                  — compress conversation history
  /promote                   — trigger a manifest-based promotion cycle (background)
  /activity                  — what TENKA thinks you are doing
  /studio devices            — list Studio device tokens
  /studio pair [label]       — mint a pairing code + QR for a new device
  /studio revoke <device_id> — revoke one Studio device
  /studio revoke all confirm — revoke every Studio device (re-pairing required)
  /help                      — this message

Shortcuts:
  /<key> <value>             — same as /set <key> <value>
  /<key>                     — same as /config <key>"""


class ConsoleOnly(str):
    """A response that prints in full but must not be shown anywhere else.

    Still a `str`, so every caller that prints or speaks it is unchanged.
    `notch` is what the desktop notch shows in its place -- a line saying
    where the rest is, never the part that must stay on the console.
    """

    notch: str

    def __new__(cls, text: str, notch: str) -> "ConsoleOnly":
        obj = super().__new__(cls, text)
        obj.notch = notch
        return obj


def notch_text(response: str) -> str:
    """What the notch may show for a slash command's `response`."""
    return response.notch if isinstance(response, ConsoleOnly) else response


def is_slash_command(text: str) -> bool:
    """True if `text` should be routed to handle() instead of intent detection."""
    stripped = text.lstrip()
    return stripped.startswith("/") and len(stripped) > 1


def handle(text: str) -> str:
    """Parse and execute a slash command. Always returns a non-empty response string."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "Not a slash command."

    # Split into at most 3 parts: cmd, key_or_value, rest
    parts = stripped[1:].split(maxsplit=2)
    if not parts:
        return HELP_TEXT

    cmd = parts[0].lower()

    if cmd == "help":
        return HELP_TEXT

    if cmd == "config":
        if len(parts) == 1:
            return _format_all_settings()
        return _format_one_setting(parts[1])

    if cmd == "set":
        if len(parts) < 3:
            return "Usage: /set <key> <value>"
        return _set_setting(parts[1], parts[2])

    if cmd == "reset":
        if len(parts) < 2:
            return "Usage: /reset <key>"
        return _reset_setting(parts[1])

    if cmd == "compress":
        return _compress_context()

    if cmd == "promote":
        return _promote_me1()

    if cmd == "studio":
        return _studio_command(parts[1:])

    if cmd == "activity":
        return _activity_summary()

    # Shortcut form: /<key> [value]
    key = cmd
    if key in RESERVED:
        # Shouldn't reach here — RESERVED names match the explicit branches above
        return HELP_TEXT
    if key not in config.RUNTIME_SETTINGS_REGISTRY:
        return (
            f"Unknown setting: {key}. "
            f"Try /config to list available settings."
        )
    if len(parts) == 1:
        return _format_one_setting(key)
    # Join parts[1..] so values with spaces survive (e.g. /response_verbosity very detailed)
    raw_value = " ".join(parts[1:])
    return _set_setting(key, raw_value)


# ─── Formatters ──────────────────────────────────────────────────────────────


def _format_all_settings() -> str:
    stored = settings.list_all()
    if not config.RUNTIME_SETTINGS_REGISTRY:
        return "No runtime settings registered."

    lines = ["Runtime settings  (* = customized, R = needs restart):"]
    for key in sorted(config.RUNTIME_SETTINGS_REGISTRY.keys()):
        meta = config.RUNTIME_SETTINGS_REGISTRY[key]
        if key in stored:
            value = stored[key]
            custom_marker = "*"
        else:
            value = meta["default"]
            custom_marker = " "
        restart_marker = "R" if meta.get("needs_restart") else " "
        lines.append(f"  {custom_marker}{restart_marker} {key} = {value!r}")
    lines.append("")
    lines.append("Use /config <key> for description, /set <key> <value> to change.")
    return "\n".join(lines)


def _format_one_setting(key: str) -> str:
    meta = config.RUNTIME_SETTINGS_REGISTRY.get(key)
    if not meta:
        return f"Unknown setting: {key}"

    stored = settings.get(key)
    is_custom = stored is not None
    current = stored if is_custom else meta["default"]
    cast_name = getattr(meta["cast"], "__name__", str(meta["cast"]))
    description = meta.get("description") or "(no description)"
    restart_note = (
        "\n  note: changes require a restart to take effect"
        if meta.get("needs_restart") else ""
    )

    return (
        f"{key} = {current!r}\n"
        f"  default: {meta['default']!r}\n"
        f"  type: {cast_name}\n"
        f"  source: {'custom' if is_custom else 'default'}\n"
        f"  description: {description}"
        f"{restart_note}"
    )


# ─── Context Compression ────────────────────────────────────────────────────


def _compress_context() -> str:
    """Clear compression cache, forcing re-compression on next turn."""
    try:
        main_mod = _resolve_running_main()
        main_mod._compression_cache = None
        return "Conversation compressed. Fresh summary will be generated on next message."
    except Exception:
        return "Conversation compressed."


# ─── manifest-based Promotion Trigger ─────────────────────────────────────────────────


def _promote_me1() -> str:
    """Schedule a manifest-based promotion cycle on the running event loop.

    Returns immediately. The cycle runs as a background task; its summary
    is logged at INFO level when complete. Never blocks the caller.
    """
    import asyncio
    import logging

    from .automation import promoter as promoter_mod
    from .automation.manifest_registry import get_singleton
    from .automation.promoter import Promoter
    from .storage.db import get_db
    from .storage.repos.automation_cache import AutomationCacheRepo

    logger = logging.getLogger("manifest")

    registry = get_singleton()
    db = get_db()
    if registry is None or db is None:
        return "manifest-based not initialized."

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No running loop — slash_commands.handle() is normally called from
        # inside an async function, but stay defensive for non-standard
        # callers (tests, ad-hoc CLI).
        return "Cannot schedule: no async loop available."

    # Debounce concurrent cycles — the data side is idempotent, but two
    # parallel run_once() calls would each hit find_unpromoted() before
    # either marked rows promoted, duplicating LLM spend.
    if promoter_mod.is_promotion_in_flight():
        return "manifest-based promotion already in progress."

    def _log_result(task: "asyncio.Task") -> None:
        promoter_mod._set_in_flight(False)
        if task.cancelled():
            logger.warning("[manifest promote] /promote task was cancelled")
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                f"[manifest promote] /promote task failed: {exc}", exc_info=exc,
            )
            return
        logger.info(f"[manifest promote] /promote summary: {task.result()}")

    promoter_mod._set_in_flight(True)
    try:
        promoter = Promoter(
            automation_cache_repo=AutomationCacheRepo(db),
            manifest_store=registry.store,
        )
        task = loop.create_task(promoter.run_once())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        task.add_done_callback(_log_result)
    except Exception as e:
        # Release the debounce on the failure path — _log_result never runs
        # if the task was never scheduled.
        promoter_mod._set_in_flight(False)
        logger.warning(
            f"[manifest promote] /promote scheduling failed: {e}", exc_info=True,
        )
        return f"manifest-based promotion scheduling failed: {e}"
    return "manifest-based promotion cycle scheduled. Results will be logged."


# ─── Activity summary ────────────────────────────────────────────────────────


def _activity_summary() -> str:
    """The first line is fixed: a voice-sourced command speaks only that line,
    and what the user is doing must not be read out to the room."""
    import time

    from .brain import world

    first = "Activity shown on console."
    if not config.ACTIVITY_ENABLED:
        return (f"{first}\nActivity awareness is off. "
                "/set activity_enabled true, then restart.")
    state = world.snapshot()
    if state is None:
        return f"{first}\nI don't know what you're doing right now."

    lines = [first, f"app: {state.app}", f"activity: {state.activity}"]
    if state.topic:
        lines.append(f"topic: {state.topic}")
    if state.guess:
        lines.append(f"guess: {state.guess} (guess)")
    now = time.monotonic()
    lines.append(f"for: {int((now - state.since) // 60)} min "
                 f"(last seen {int(now - state.observed_at)}s ago)")
    return "\n".join(lines)


# ─── Studio device revocation ──────────────────────────────────────────────
# Local-only: revocation deliberately has no HTTP route. A route behind
# `system_control` would be reachable by the very token being revoked
# (Milestone 5 issues one token holding every grant), and pairing's trust
# anchor -- "you are physically at the desktop" -- should be the same
# anchor revocation rests on. See the Milestone 5/6 design docs for the
# full reasoning. Per-device revocation from a *paired phone's* own view
# belongs to the future pairing UI (Milestone 6), not here.

_STUDIO_USAGE = (
    "Usage:\n"
    "  /studio devices              — list issued Studio device tokens\n"
    "  /studio pair [label]         — mint a pairing code + QR for a new device\n"
    "  /studio revoke <device_id>   — revoke one device\n"
    "  /studio revoke all confirm   — revoke every device (rotates the "
    "instance secret; every paired device must be re-paired)"
)

# ─── Studio pairing ─────────────────────────────────────────────────────────
# Local-only for a different reason than revocation above: the store this
# reaches is `assistant.main._studio_pair_store`, not a file. See that
# global's docstring in main.py for why a fresh `PairCodeStore()` here would
# be a trap -- it would mint a code `POST /v1/pair` could never redeem.

_STUDIO_PAIR_LABEL_DEFAULT = "device"


def _studio_pair_default_grants():
    """What a code mints by default, absent any way for this command to
    name a device to intersect against.

    `POST /v1/pair/code` narrows a requested grant set to the *minting
    device's own* grants, so a device holding only SYSTEM_CONTROL can never
    mint a wider code carrying RECALL/FILES/CHAT_SEND (see
    routes/pairing.py). A slash command has no device to intersect against
    -- the restraint has to take a different shape here. Rather than
    defaulting to "everything" (the bootstrap admin token's own choice,
    made once, for the one device that starts the daemon), this refuses
    the two capabilities that let a paired device *act on* the machine
    rather than talk to it.

    EXECUTE matters most, and it is named here rather than inherited. It
    gates every intent that runs code or drives the desktop --
    code_executor, computer_task, find_and_click, shutdown, manage_backup,
    and the four manage_* intents that install something which executes
    later. SYSTEM_CONTROL stays excluded alongside it for the enrolment
    writes (voice, face) it still carries.

    Everything else rides along, so a phone paired this way is still a
    fully useful remote: it watches, recalls, chats, reads files, sees the
    screen. It just cannot make her run something.

    Spelled as an explicit set with a test pinning both names, not as
    `frozenset(Capability)` minus a guess. This site had that shape and it
    inverted the moment EXECUTE joined the enum: the default silently
    widened to include the strongest capability there is, while this
    docstring went on claiming it was narrow because SYSTEM_CONTROL
    "reaches shutdown" -- which by then had moved to EXECUTE. A default
    derived from the enum grants every future capability to every paired
    device the day someone adds one, with nobody having decided that.
    policy.py's `_ALL_CAPABILITIES` was deleted for the same reason.

    A function, not a module-level constant: `Capability` is an `io/`
    type, and this file follows the codebase's deferred-import convention
    for that package (see `_studio_vault()` below) rather than importing it
    at module top.
    """
    from .io.api.vault import Capability
    # Enumerated, not subtracted. The previous spelling was
    # `frozenset(Capability) - {SYSTEM_CONTROL, EXECUTE}`, which reads as
    # narrow and behaves as "everything anyone ever adds to the enum" -- the
    # exact trap that fired when EXECUTE joined, still armed for capability
    # number eight. The docstring above already claimed this was an explicit
    # set while the code was a subtraction, and the regression test only
    # grepped for the literal "Capability.EXECUTE", which a subtraction
    # satisfies. An adversarial review caught all three.
    return frozenset({
        Capability.OBSERVE,
        Capability.RECALL,
        Capability.CHAT_SEND,
        Capability.SCREEN,
        Capability.FILES,
    })


def _studio_vault():
    """A fresh TokenVault over the real vault root.

    Deferred import: `io/` follows the codebase convention of importing
    inside the function, not at module top (see `from ..io.audio import
    tts`). Constructing a new instance per call -- rather than reaching
    into `assistant.main`'s running daemon -- means `/studio` works
    whether or not the Studio daemon happens to be running right now, and
    keeps this command testable against an isolated vault root without
    touching the live assistant process.
    """
    from .io.api.vault import TokenVault
    return TokenVault(config.SANDBOX_DIR)


def _studio_command(args: list) -> str:
    if not args:
        return _STUDIO_USAGE
    sub = args[0].lower()
    if sub == "devices":
        return _studio_list_devices()
    if sub == "pair":
        label = " ".join(args[1:]).strip() or _STUDIO_PAIR_LABEL_DEFAULT
        return _studio_pair(label)
    if sub == "revoke":
        return _studio_revoke(args[1] if len(args) > 1 else "")
    return _STUDIO_USAGE


def _studio_list_devices() -> str:
    vault = _studio_vault()
    devices = vault.devices()
    if not devices:
        return "No Studio devices issued."

    lines = ["Studio devices:"]
    for device in sorted(devices, key=lambda d: d.created_at):
        grants = ", ".join(sorted(g.value for g in device.grants))
        # `last_seen_at` is `None` for a device that authenticated at
        # issue time only and never made a second request -- printing the
        # literal "None" would read as a bug; "never" reads as a fact.
        last_seen = device.last_seen_at if device.last_seen_at else "never"
        lines.append(
            f"  {device.device_id}  {device.label!r}  [{grants}]  "
            f"created {device.created_at}  last seen {last_seen}"
        )
    return "\n".join(lines)


def _studio_pair(label: str) -> str:
    """Mint a pair code + QR into the *running daemon's* store.

    Reaches `assistant.main._studio_pair_store` rather than constructing a
    `PairCodeStore()` of its own -- see that global's docstring for why the
    latter would print a code `POST /v1/pair` could never redeem. When the
    daemon has never started (or isn't running), there is no store at all,
    and a code that cannot be redeemed is worse than an honest refusal.
    """
    main_mod = _resolve_running_main()

    store = main_mod._studio_pair_store
    if store is None:
        return ("The Studio daemon is not running, so there is no pairing "
                "store to mint a code into. Start TENKA with the daemon "
                "enabled, then try /studio pair again.")

    try:
        pair_code = store.mint(label, _studio_pair_default_grants())
    except ValueError:
        # Unreachable today -- _studio_pair_default_grants() is never
        # empty -- but mint() raises ValueError on an empty grant set, and
        # that must never surface as a raw traceback on the console.
        return "Could not mint a pair code: no capabilities to grant."

    import time as _time
    from datetime import datetime, timedelta, timezone

    remaining = max(0.0, pair_code.expires_at - _time.monotonic())
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=remaining)

    # Same payload shape `POST /v1/pair/code` encodes into its SVG
    # (`endpoint/pair#code`) -- a phone scanning either QR lands on the
    # same pairing URL, with the code in the fragment so it is never sent
    # to a server, proxy, or tunnel in between.
    #
    # The endpoint is a running transport's published URL when there is one.
    # It used to be loopback unconditionally, so a phone that scanned the QR
    # tried its own 127.0.0.1 and reported "refused to connect" -- a code
    # that could never be redeemed from the device it was minted for.
    endpoint, reachable_off_machine = _pairing_endpoint(main_mod)
    ascii_qr = _pair_code_ascii_qr(f"{endpoint}/pair#{pair_code.code}")
    reach = (
        "" if reachable_off_machine else
        "That address only works on this machine. For a phone, start the "
        "tailnet transport in Studio (Settings), then run /studio pair again.\n"
    )

    # The code is deliberately NOT on the first line. main.py speaks (and,
    # before this task, logged) only `response.split("\n", 1)[0]` for every
    # non-"chat" source -- so a code sitting on line one would ride straight
    # into `tts.speak()`'s log line the moment this command is ever reached
    # by voice. `redact_secrets()` cannot be trusted to catch it either: at
    # 9 characters it clears none of that function's thresholds (the bare
    # path wants >=24, the labelled path wants a recognised role noun
    # immediately before the value, and "Pair code for 'x':" is neither).
    # Keeping the code off line one means the one line TTS ever sees never
    # contains it, regardless of source -- structurally, not by relying on
    # a heuristic to strip it back out after the fact.
    _show_pair_code_card(pair_code.code, f"{endpoint}/pair", reach.strip(),
                         remaining)

    return ConsoleOnly(
        f"Pair code minted for {label!r} -- see below. "
        f"Expires at {expires_at.isoformat()} (~{int(remaining)}s from now).\n"
        f"Code: {pair_code.code}\n"
        f"Scan at {endpoint}/pair or enter the code manually.\n"
        f"{reach}"
        f"{ascii_qr}",
        notch=(f"Pair code minted for {label!r}. The code and QR are on a "
               f"private card and in the console."),
    )


STUDIO_PAIR_CARD = "pairing:studio"
_pair_card_timer = None


def _show_pair_code_card(code: str, url: str, reach: str,
                         remaining: float) -> None:
    """The live pair code on the notch's private card, with its QR.

    One card: a new code replaces the last one (the store keeps only the
    newest), and the card closes when the code expires."""
    global _pair_card_timer
    import threading

    from .io.ui_bus import ui_bus

    if _pair_card_timer is not None:
        _pair_card_timer.cancel()
    note = f"Scan the code with the new device, or open {url} and enter it."
    if reach:
        note = f"{note} {reach}"
    ui_bus.secret(STUDIO_PAIR_CARD, "pairing", "Pair a device", code, [],
                  note=note, qr=f"{url}#{code}")
    timer = threading.Timer(max(1.0, remaining), ui_bus.close_card,
                            args=(STUDIO_PAIR_CARD, "expired"))
    timer.daemon = True
    timer.start()
    _pair_card_timer = timer


def _pairing_endpoint(main_mod) -> "tuple[str, bool]":
    """Where a pairing QR should point, and whether a phone can reach it.

    A running transport that may carry a pairing (`policy.pairable`, a field and
    not a name comparison) wins, in the order the listener map declares them --
    so the tailnet is offered before a public funnel. With none running the
    answer is the loopback address and `False`: that still serves a browser on
    this machine, and the caller says plainly that it will not serve a phone.

    Reads `running()`, which is already filtered to sessions that are serving
    and have published a hostname, so a transport that is mid-start never
    yields a URL nothing answers on.
    """
    from .io.api.listeners import LISTENER_OFFSETS
    from .io.api.policy import POLICIES

    loopback = f"http://127.0.0.1:{config.STUDIO_API_PORT}"
    manager = getattr(main_mod, "_studio_transports", None)
    try:
        running = manager.running() if manager is not None else {}
    except Exception:
        return loopback, False

    for name in sorted(running, key=lambda n: LISTENER_OFFSETS.get(n, 1 << 30)):
        policy = POLICIES.get(name)
        url = getattr(running[name], "url", None)
        if policy is not None and policy.pairable and url:
            return url, True
    return loopback, False


def _pair_code_ascii_qr(payload: str) -> str:
    """Render `payload` as a block-character QR code a terminal can show.

    `qr_svg()` (io/api/qr.py) renders `<svg>...<svg>`, which is exactly
    right for a browser dialog and useless in a console. `qrcode`'s own
    `print_ascii()` writes straight to a stream rather than returning a
    string, so it is rendered into an `io.StringIO` and read back.
    """
    import io as _io

    import qrcode

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload)
    qr.make(fit=True)
    buffer = _io.StringIO()
    qr.print_ascii(out=buffer)
    return buffer.getvalue()


def _studio_revoke(raw_target: str) -> str:
    vault = _studio_vault()
    tokens = raw_target.split()
    if not tokens:
        return _STUDIO_USAGE

    if tokens[0].lower() == "all":
        if len(tokens) == 1:
            return (
                "Revoking all devices rotates the instance secret and is "
                "irreversible: every paired device (phone, browser, anything "
                "holding a Studio token) stops working immediately and must "
                "be re-paired from scratch. To proceed: /studio revoke all confirm"
            )
        if len(tokens) == 2 and tokens[1].lower() == "confirm":
            vault.reset()
            return (
                "All Studio devices revoked -- instance secret rotated. "
                "Every previously issued token is now invalid; re-pair each device."
            )
        return _STUDIO_USAGE

    if len(tokens) > 1:
        return _STUDIO_USAGE

    device_id = tokens[0]
    from .io.api.vault import VaultUnavailableError
    try:
        revoked = vault.revoke(device_id)
    except VaultUnavailableError:
        # Either half of a lock: devices.json could not be read (so whether
        # device_id exists is genuinely unknown) or could not be written back
        # (so the revoke did not happen even though the read that preceded it
        # may have succeeded). Reporting "nothing was revoked" for either
        # would be a guess dressed up as an answer, on the one command that
        # has to tell the truth about whether a device is actually gone.
        return ("Could not read or write the Studio device list right now -- "
                "something else may have it open. Try again in a moment.")
    if revoked:
        return f"Revoked Studio device {device_id}."
    return f"No Studio device found with id {device_id!r} -- nothing was revoked."


# ─── Mutators ────────────────────────────────────────────────────────────────


def _coerce(raw_value: str, cast) -> "tuple[bool, object]":
    """Return (ok, value). Bool is parsed from common truthy/falsy tokens."""
    try:
        if cast is bool:
            token = raw_value.strip().lower()
            if token in ("true", "1", "yes", "on"):
                return True, True
            if token in ("false", "0", "no", "off"):
                return True, False
            return False, None
        return True, cast(raw_value)
    except (ValueError, TypeError):
        return False, None


def _set_setting(key: str, raw_value: str) -> str:
    meta = config.RUNTIME_SETTINGS_REGISTRY.get(key)
    if not meta:
        return f"Unknown setting: {key}. Try /config to list available settings."

    ok, value = _coerce(raw_value, meta["cast"])
    if not ok:
        cast_name = getattr(meta["cast"], "__name__", str(meta["cast"]))
        return f"Invalid value for {key}: expected {cast_name}, got {raw_value!r}"

    # Special handling for personality switching
    if key == "personality":
        from assistant import personality as _pers
        result = _pers.switch_personality(str(value))
        if result.startswith("Unknown"):
            return result
        try:
            main_mod = _resolve_running_main()
            main_mod._compression_cache = None
        except Exception:
            pass
        settings.set(key, value, source="user")
        return result

    settings.set(key, value, source="user")
    config.reload_runtime_settings()
    suffix = (
        " Restart required for this to take effect."
        if meta.get("needs_restart") else ""
    )
    return f"Set {key} = {value!r}. Persists across sessions.{suffix}"


def _reset_setting(key: str) -> str:
    meta = config.RUNTIME_SETTINGS_REGISTRY.get(key)
    if not meta:
        return f"Unknown setting: {key}"

    existed = settings.delete(key)
    config.reload_runtime_settings()
    if existed:
        return f"Reset {key} to default ({meta['default']!r})."
    return f"{key} was already at default ({meta['default']!r})."
