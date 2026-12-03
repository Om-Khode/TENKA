"""
extension_ws.py — the socket the browser extension dials in on.

The extension is the client and dials out; this is the server. That direction
is not a preference: an extension cannot hold a listening port, and a server
dialling into a browser would have to know which browser and when.

## What authenticates, and in which order

Four checks, cheapest and least trusting first:

1. **protocol version** — no negotiation. A driver that half-speaks a protocol
   fails in the middle of a task, which is worse than not connecting.
2. **`domQuerySha256`** — the extension reports the digest of the query file it
   shipped; it must equal our vendored copy. MV3's CSP forbids sending the file
   over the wire, so two copies exist and are compared rather than trusted.
3. **token** — compared in constant time against the one
   `browser_extension_setup` minted.
4. **`Origin`** — must be `chrome-extension://` or `moz-extension://`.

The order matters in one direction only: **`Origin` is checked before the token
is examined for validity**, so a non-extension client learns nothing about
whether a token it guessed was close. The version and digest checks run first
because they are decidable without any secret at all, and because answering
"your build is wrong" to a client that also has a bad token is the more useful
of the two answers.

## One client, and the first one keeps the socket

A second connection is refused; the existing one stays serving. The reverse —
letting a newcomer displace the incumbent — means anything that can reach the
port can silently take over an in-flight task, and the operator's browser goes
quiet with no error anywhere.

## Authority

This listener's `ListenerPolicy` has an empty ceiling, so no HTTP route on this
port answers at all (`policy.py`). That is not a belt-and-braces measure around
this file; it is the reason this file can hold its own token check without also
becoming a second front door into the API. The extension is a target, not a
principal: it never asks TENKA to run an intent, and nothing here can.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ...core import drover_protocol as proto

logger = logging.getLogger("api.extension_ws")

#: Bumped when the on-disk shape changes. An older marker is rejected rather
#: than migrated — a token store this small is cheaper to re-mint than to
#: upgrade, and a half-understood credential file is worse than none.
TOKEN_SCHEMA_VERSION = 1

_DEFAULT_CALL_TIMEOUT = 30.0


class ExtensionTokenError(RuntimeError):
    """The stored extension credential is missing or unreadable."""


# ─── The credential ───────────────────────────────────────────────────────


def token_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home() / ".tenka"
    return base / "extension_token.json"


def mint_token(home: Path | None = None) -> str:
    """Create and store a new extension credential, replacing any existing one.

    `token_urlsafe(32)` — 256 bits. The token is pasted by hand into a popup, so
    it is deliberately not longer than that; what protects it is that the socket
    it opens is loopback-only and grants no intent authority, not its length.
    """
    path = token_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    payload = {"schema_version": TOKEN_SCHEMA_VERSION, "token": token}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return token


# ─── Refusal logging ─────────────────────────────────────────────────────────
#
# The extension reconnects on a backoff for as long as it is refused. A stale
# token is not something waiting fixes, so the same refusal arrived five times a
# minute and filled the log with one sentence until someone restarted a browser.
# The first occurrence is the event; the rest are the same event again, so they
# go to DEBUG with a count, and a line at WARNING resurfaces every interval so a
# refusal that is still happening is never wholly silent.

_REFUSAL_LOG_INTERVAL_S = 600.0
_refusals: dict[tuple, tuple[float, int]] = {}


def note_refusal(key: tuple, *, now: float | None = None) -> tuple[bool, int]:
    """Should this refusal be logged loudly, and how many were held back?

    Returns `(loud, suppressed)`. `suppressed` is the number of identical
    refusals swallowed since the last loud one, so the line that does appear can
    say how much it stands for.
    """
    import time

    now = time.monotonic() if now is None else now
    last, held = _refusals.get(key, (None, 0))
    if last is not None and now - last < _REFUSAL_LOG_INTERVAL_S:
        _refusals[key] = (last, held + 1)
        return False, 0
    _refusals[key] = (now, 0)
    return True, held


def _reset_refusal_log() -> None:
    """For tests: forget what has been logged."""
    _refusals.clear()


def read_token(home: Path | None = None) -> str | None:
    """The stored credential, or `None` if there is not a usable one.

    Every failure — absent, unparseable, wrong schema version, empty — returns
    `None`, and `None` refuses. A token store that cannot be read must never
    become a socket that accepts anything.
    """
    path = token_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("schema_version") != TOKEN_SCHEMA_VERSION:
        logger.warning(
            f"[DROVER] ignoring extension token with schema_version="
            f"{raw.get('schema_version')!r} (expected {TOKEN_SCHEMA_VERSION}); "
            f"re-run the extension setup to mint a current one"
        )
        return None
    token = raw.get("token")
    return token if isinstance(token, str) and token else None


def clear_token(home: Path | None = None) -> bool:
    """Remove the stored credential. True if there was one to remove."""
    path = token_path(home)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning(f"[DROVER] could not remove {path}: {e}")
        return False


# ─── Handshake decisions, as a pure function ─────────────────────────────


@dataclass(frozen=True)
class HandshakeVerdict:
    """Accept, or refuse with a code and a reason.

    Separated from the socket so the ordering of the checks can be tested
    without a transport. The ordering is the security-relevant part, and a test
    that has to stand up a WebSocket to assert it will be written once and then
    quietly not extended.
    """

    ok: bool
    code: int | None = None
    reason: str = ""


def evaluate_handshake(
    hello: Any,
    *,
    origin: str | None,
    expected_token: str | None,
    expected_digest: str,
    occupied: bool,
) -> HandshakeVerdict:
    """Decide a `hello` frame. Pure; no I/O, no state."""
    if not isinstance(hello, dict) or hello.get("type") != proto.Frame.HELLO:
        return HandshakeVerdict(False, proto.Err.PROTOCOL_MISMATCH, "first frame was not hello")

    # Origin first among the credential-ish checks: a client that is not an
    # extension learns nothing about the token from how we answer.
    if origin is None or not origin.startswith(proto.EXTENSION_ORIGIN_SCHEMES):
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "origin is not a browser extension",
        )

    version = hello.get("protocolVersion")
    if version != proto.PROTOCOL_VERSION:
        return HandshakeVerdict(
            False, proto.Err.PROTOCOL_MISMATCH,
            f"protocol {version!r} != {proto.PROTOCOL_VERSION}",
        )

    digest = hello.get("domQuerySha256")
    if not isinstance(digest, str) or not hmac.compare_digest(digest, expected_digest):
        return HandshakeVerdict(
            False, proto.Err.HASH_MISMATCH,
            f"dom_query.js digest {digest!r} != {expected_digest}",
        )

    token = hello.get("token")
    if not expected_token:
        # Fail closed: no stored credential means nothing may connect, rather
        # than everything.
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "no extension credential has been minted on this machine",
        )
    if not isinstance(token, str) or not hmac.compare_digest(token, expected_token):
        return HandshakeVerdict(False, proto.Err.UNAUTHORIZED, "bad token")

    # Last, so a would-be second client cannot use "occupied" as an oracle that
    # its token was otherwise correct... and equally, so a legitimate extension
    # reconnecting into an occupied slot is told the real reason.
    if occupied:
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "another extension is already connected",
        )

    return HandshakeVerdict(True)


# ─── The live connection ──────────────────────────────────────────────────


@dataclass
class DroverConnection:
    """One connected extension, and the calls in flight on it."""

    send_json: Callable[[dict], Any]
    browser_name: str = "other"
    protocol_version: int = proto.PROTOCOL_VERSION
    extension_version: str = ""
    connected_at: float = field(default_factory=time.monotonic)

    _next_id: int = 1
    _pending: dict[int, asyncio.Future] = field(default_factory=dict)
    _event_callbacks: list[Callable[[dict], None]] = field(default_factory=list)
    _closed: bool = False

    @property
    def connected(self) -> bool:
        return not self._closed

    def on_event(self, callback: Callable[[dict], None]) -> None:
        self._event_callbacks.append(callback)

    def remove_event_callback(self, callback: Callable[[dict], None]) -> None:
        # A source that reconnects must be able to detach, or every reconnect
        # doubles the dispatch.
        if callback in self._event_callbacks:
            self._event_callbacks.remove(callback)

    async def call(
        self, method: str, params: dict | None = None, *, timeout: float = _DEFAULT_CALL_TIMEOUT
    ) -> dict:
        """Send one request and await its reply.

        Raises `DroverCallError` on an error frame, `TimeoutError` on silence,
        and `DroverDisconnected` if the socket is gone. It never returns a
        sentinel: `.claude/rules/automation.md` records what happened when a
        failure came back as `"__FALLBACK__"` — a string that is not a failure
        report but an instruction to escalate a tier.

        The pending slot is released in `finally`, so a thousand timed-out calls
        leak nothing.
        """
        if self._closed:
            raise DroverDisconnected("the extension is not connected")

        call_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[call_id] = future

        try:
            await self.send_json({
                "type": proto.Frame.REQUEST,
                "id": call_id,
                "method": method,
                "params": params or {},
            })
            frame = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as e:
            raise TimeoutError(
                f"{method} did not answer within {timeout}s"
            ) from e
        finally:
            self._pending.pop(call_id, None)

        if not frame.get("ok"):
            raise DroverCallError(
                frame.get("code", proto.Err.INTERNAL),
                str(frame.get("message", "")),
                method=method,
            )
        return frame.get("result") or {}

    def handle_frame(self, frame: dict) -> None:
        """Route one inbound frame. Never raises into the socket loop."""
        kind = frame.get("type")
        if kind == proto.Frame.RESPONSE:
            future = self._pending.get(frame.get("id"))
            if future is not None and not future.done():
                future.set_result(frame)
            return
        if kind == proto.Frame.EVENT:
            for callback in list(self._event_callbacks):
                try:
                    callback(frame)
                except Exception as e:
                    # One bad subscriber must not take the transport down.
                    logger.warning(f"[DROVER] event callback raised: {type(e).__name__}: {e}")
            return
        if kind == proto.Frame.PING:
            # Nothing to do and nothing to say. Its only job is to have been
            # sent: the traffic is what keeps the extension's background
            # context from being suspended. Handled explicitly so it does not
            # land in the "unexpected frame" path and log every twenty seconds.
            return
        logger.debug(f"[DROVER] ignoring unexpected frame type {kind!r}")

    def close(self, reason: str = "closed") -> None:
        """Tear down, failing every call still waiting.

        Waiters are failed rather than left pending: a call that will never be
        answered must raise, not hang until its own timeout with no reason.
        """
        self._closed = True
        for call_id, future in list(self._pending.items()):
            if not future.done():
                future.set_exception(DroverDisconnected(f"extension disconnected: {reason}"))
            self._pending.pop(call_id, None)
        self._event_callbacks.clear()


class DroverDisconnected(RuntimeError):
    """The extension is not connected, or went away mid-call."""


class DroverCallError(RuntimeError):
    """The extension answered with an error frame."""

    def __init__(self, code: int, message: str, *, method: str = "") -> None:
        super().__init__(f"{method or 'call'} failed [{code}]: {message}")
        self.code = code
        self.raw_message = message
        self.method = method


# ─── The registry ─────────────────────────────────────────────────────────
# One process, one extension. Module-level rather than app-state because the
# automation tier reaches for it and must not import the ASGI app to do so.

_connection: DroverConnection | None = None

#: Called whenever an extension connects. Push, not poll: a consumer that had
#: to check periodically would miss events for up to its polling interval every
#: time the browser restarted, and would spend the rest of the time asking a
#: question whose answer had not changed.
_on_connect: list[Callable[[DroverConnection], None]] = []


def on_connect(callback: Callable[[DroverConnection], None]) -> None:
    """Subscribe to connections. Idempotent -- the same callable registers once.

    Idempotent because the natural caller is an event source's `start()`, and
    `start()` runs again on every reload. A list that accepted duplicates would
    dispatch each browser event once per reload.
    """
    if callback not in _on_connect:
        _on_connect.append(callback)


def remove_connect_callback(callback: Callable[[DroverConnection], None]) -> None:
    if callback in _on_connect:
        _on_connect.remove(callback)


def current_connection() -> DroverConnection | None:
    return _connection if (_connection is not None and _connection.connected) else None


def is_occupied() -> bool:
    return current_connection() is not None


async def evict_if_dead(*, timeout: float = 2.0) -> bool:
    """Free the slot if whoever holds it is no longer answering.

    Returns True when a dead incumbent was evicted.

    **Why this is needed at all.** "The first connection keeps the socket" is
    the right rule, and it silently assumed the incumbent is alive. A browser
    that reloads its background page, or is killed, can leave a socket that is
    open to the operating system and attached to nothing -- the server's
    `receive_text()` simply waits forever. `is_occupied()` then stays true and
    refuses the extension's own reconnect, with "another extension is already
    connected", about itself. Observed exactly that: one UUID, refused every
    few seconds, until the daemon restarted.

    Liveness is asked, not assumed: one cheap round trip the incumbent must
    answer. A live one answers in milliseconds on loopback; a ghost answers
    never and is dropped.

    The security property is unchanged. A newcomer can displace a **dead**
    incumbent, never a live one -- and a caller holding a valid token could
    already have waited for the dead socket to be noticed some other way.
    """
    conn = current_connection()
    if conn is None:
        return False
    try:
        await conn.call(proto.Rpc.TABS_LIST, {}, timeout=timeout)
        return False
    except Exception as e:
        logger.info(
            f"[DROVER] evicting a connection that stopped answering "
            f"({type(e).__name__}); the slot is free"
        )
        unregister(conn, "stopped answering")
        return True


def register(connection: DroverConnection) -> None:
    global _connection
    _connection = connection
    for callback in list(_on_connect):
        try:
            callback(connection)
        except Exception as e:
            # A subscriber that throws must not refuse the connection. The
            # socket is already up; what fails here is one consumer's wiring.
            logger.warning(
                f"[DROVER] on-connect callback raised: {type(e).__name__}: {e}"
            )


def unregister(connection: DroverConnection, reason: str = "closed") -> None:
    global _connection
    connection.close(reason)
    if _connection is connection:
        _connection = None


@dataclass(frozen=True)
class DroverState:
    """What the affordance snapshot and the router ask about.

    Mirrors the shape the removed `cdp_state_snapshot()` had, because the same
    callers ask the same question: can the browser tier drive a real browser
    right now?
    """

    connected: bool
    browser_name: str = ""
    extension_version: str = ""
    protocol_version: int = 0


def drover_state_snapshot() -> DroverState:
    conn = current_connection()
    if conn is None:
        return DroverState(connected=False)
    return DroverState(
        connected=True,
        browser_name=conn.browser_name,
        extension_version=conn.extension_version,
        protocol_version=conn.protocol_version,
    )


def reset_state_for_test() -> None:
    """Test helper. Never call from production code."""
    global _connection
    if _connection is not None:
        _connection.close("test reset")
    _connection = None
    _on_connect.clear()
