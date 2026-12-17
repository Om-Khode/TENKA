"""
webintel_ws.py — the socket the Web Intelligence add-on dials in on.

The server end of `core/webintel_protocol.py`. `extension_ws.py` holds the
reasoning for the shape — the add-on dials out, one client, the first one keeps
the socket — and the connection class is that module's. What is separate is the
credential, the slot and the handshake, so that neither add-on can stand in for
the other.

## Handshake order

`Origin` first, then protocol version, token and occupancy. There is no file
digest: this add-on ships no code that TENKA also holds a copy of.

## Authority

The `webintel` listener grants nothing and serves no HTTP (`policy.py`,
`listeners.py`). The add-on is a target, not a principal: nothing it sends is a
request for TENKA to do anything.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
from pathlib import Path
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from ...core import webintel_protocol as proto
from ...core.drover_protocol import EXTENSION_ORIGIN_SCHEMES
from .extension_ws import (
    DroverCallError,
    DroverConnection,
    DroverDisconnected,
    HandshakeVerdict,
    note_refusal,
)

__all__ = [
    "DroverCallError", "DroverConnection", "DroverDisconnected",
    "HandshakeVerdict", "clear_token", "current_connection",
    "evaluate_handshake", "mint_token", "read_token", "serve_session",
]

logger = logging.getLogger("api.webintel_ws")

#: Bumped when the on-disk shape changes. An older marker is rejected.
TOKEN_SCHEMA_VERSION = 1


# ─── The credential ───────────────────────────────────────────────────────


def token_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home() / ".tenka"
    return base / "webintel_token.json"


def mint_token(home: Path | None = None) -> str:
    """Create and store a new credential, replacing any existing one."""
    path = token_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    payload = {"schema_version": TOKEN_SCHEMA_VERSION, "token": token}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return token


def read_token(home: Path | None = None) -> str | None:
    """The stored credential, or `None` if there is not a usable one.

    `None` refuses every handshake.
    """
    try:
        raw = json.loads(token_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("schema_version") != TOKEN_SCHEMA_VERSION:
        logger.warning(
            f"[WEBINTEL] ignoring a token with schema_version="
            f"{raw.get('schema_version')!r} (expected {TOKEN_SCHEMA_VERSION}); "
            f"mint a current one"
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
        logger.warning(f"[WEBINTEL] could not remove {path}: {e}")
        return False


# ─── Handshake decisions, as a pure function ─────────────────────────────


def evaluate_handshake(
    hello: Any,
    *,
    origin: str | None,
    expected_token: str | None,
    occupied: bool,
) -> HandshakeVerdict:
    """Decide a `hello` frame. Pure; no I/O, no state."""
    if not isinstance(hello, dict) or hello.get("type") != proto.Frame.HELLO:
        return HandshakeVerdict(False, proto.Err.PROTOCOL_MISMATCH, "first frame was not hello")

    # Before the token is looked at: a client that is not an extension learns
    # nothing about the token from how it is answered.
    if origin is None or not origin.startswith(EXTENSION_ORIGIN_SCHEMES):
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED, "origin is not a browser extension",
        )

    version = hello.get("protocolVersion")
    if version != proto.PROTOCOL_VERSION:
        return HandshakeVerdict(
            False, proto.Err.PROTOCOL_MISMATCH,
            f"protocol {version!r} != {proto.PROTOCOL_VERSION}",
        )

    if not expected_token:
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "no Web Intelligence token has been minted on this machine",
        )
    token = hello.get("token")
    # Compared as bytes: `compare_digest` raises on a non-ASCII `str`.
    if not isinstance(token, str) or not hmac.compare_digest(
        token.encode("utf-8", "surrogatepass"), expected_token.encode("utf-8"),
    ):
        return HandshakeVerdict(False, proto.Err.UNAUTHORIZED, "bad token")

    if occupied:
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED, "another add-on is already connected",
        )

    return HandshakeVerdict(True)


# ─── The registry ─────────────────────────────────────────────────────────

_connection: DroverConnection | None = None


def current_connection() -> DroverConnection | None:
    return _connection if (_connection is not None and _connection.connected) else None


def is_occupied() -> bool:
    return current_connection() is not None


def register(connection: DroverConnection) -> None:
    global _connection
    _connection = connection


def unregister(connection: DroverConnection, reason: str = "closed") -> None:
    global _connection
    connection.close(reason)
    if _connection is connection:
        _connection = None


async def evict_if_dead(*, timeout: float = 2.0) -> bool:
    """Free the slot if whoever holds it is no longer answering.

    True when a dead incumbent was evicted. See `extension_ws.evict_if_dead`
    for why a ghost socket can hold the slot. An error reply counts as alive:
    something was there to send it.
    """
    conn = current_connection()
    if conn is None:
        return False
    try:
        await conn.call(proto.Rpc.WATCH_STATUS, {}, timeout=timeout)
        return False
    except DroverCallError:
        return False
    except Exception as e:
        logger.info(
            f"[WEBINTEL] evicting a connection that stopped answering "
            f"({type(e).__name__}); the slot is free"
        )
        unregister(conn, "stopped answering")
        return True


def reset_state_for_test() -> None:
    """Test helper. Never call from production code."""
    global _connection
    if _connection is not None:
        _connection.close("test reset")
    _connection = None


# ─── One socket, start to finish ──────────────────────────────────────────


async def _close_quietly(websocket: WebSocket) -> None:
    """Close, tolerating a socket the client already dropped."""
    try:
        await websocket.close(code=1008)
    except Exception:
        pass


async def serve_session(websocket: WebSocket) -> None:
    """Handshake one client and route its frames until it goes away.

    The caller has already established that the connection arrived on the
    `webintel` listener; nothing here checks that.
    """
    await websocket.accept()
    try:
        first = json.loads(await websocket.receive_text())
    except Exception as e:
        logger.warning(
            f"[WEBINTEL] first frame was unreadable ({type(e).__name__}: {e}); closing"
        )
        await _close_quietly(websocket)
        return

    origin = websocket.headers.get("origin")

    # A silent incumbent is probed only for a newcomer that passes every other
    # check, so a client without the token cannot make TENKA do it.
    if is_occupied() and evaluate_handshake(
        first, origin=origin, expected_token=read_token(), occupied=False,
    ).ok:
        await evict_if_dead()

    # No `await` between this verdict and `register`, so two newcomers cannot
    # both take the slot.
    verdict = evaluate_handshake(
        first, origin=origin, expected_token=read_token(), occupied=is_occupied(),
    )
    if not verdict.ok:
        loud, held = note_refusal(("webintel", verdict.code, verdict.reason))
        logger.log(
            logging.WARNING if loud else logging.DEBUG,
            f"[WEBINTEL] refused: {verdict.reason} (code={verdict.code})"
            + (f" -- {held} identical refusals held back" if held else ""),
        )
        try:
            await websocket.send_text(json.dumps({
                "type": proto.Frame.REJECT,
                "code": verdict.code,
                "reason": verdict.reason,
            }))
        except Exception:
            pass
        await _close_quietly(websocket)
        return

    connection = DroverConnection(
        send_json=lambda frame: websocket.send_text(json.dumps(frame)),
        browser_name=str(first.get("browser", "other")),
        protocol_version=proto.PROTOCOL_VERSION,
        extension_version=str(first.get("extensionVersion", "")),
    )
    register(connection)
    reason = "closed"
    try:
        await websocket.send_text(json.dumps({"type": proto.Frame.WELCOME}))
        logger.info(
            f"[WEBINTEL] connected: browser={connection.browser_name!r} "
            f"version={connection.extension_version!r}"
        )
        while True:
            connection.handle_frame(json.loads(await websocket.receive_text()))
    except WebSocketDisconnect:
        reason = "disconnected"
    except asyncio.CancelledError:
        # The daemon is stopping. Swallowed for the reason given in `app.py`'s
        # `/drover` route: re-raising logs a traceback on every shutdown.
        reason = "cancelled"
    except Exception as e:
        reason = f"{type(e).__name__}: {e}"
    finally:
        unregister(connection, reason)
        routine = reason in ("closed", "disconnected")
        logger.log(logging.DEBUG if routine else logging.INFO,
                   f"[WEBINTEL] disconnected: {reason}")
