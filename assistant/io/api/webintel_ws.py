"""
webintel_ws.py — the socket the Web Intelligence add-on dials in on.

The server end of `core/webintel_protocol.py`. `extension_ws.py` holds the
reasoning for the shape — the add-on dials out, one client, the first one keeps
the socket — and the connection class is that module's. What is separate is the
credential, the slot and the handshake, so that neither add-on can stand in for
the other.

## Handshake order

`hello`: `Origin` first, then protocol version, a minted token and the
add-on's nonce. Then TENKA proves it holds the token (`challenge`), the add-on
proves it does (`proof`), and only then is occupancy looked at. The token is
never sent: see `core/webintel_protocol.py`'s `Proof`. There is no file
digest: this add-on ships no code that TENKA also holds a copy of.

## Authority

The `webintel` listener grants nothing and serves no HTTP (`policy.py`,
`listeners.py`). The add-on is a target, not a principal: nothing it sends is a
request for TENKA to do anything.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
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
    "evaluate_hello", "evaluate_proof", "make_nonce", "mint_token", "prove",
    "read_token", "serve_session",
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


# ─── Handshake decisions, as pure functions ──────────────────────────────
#
# hello  (add-on)  version, extension version, its nonce
# challenge (TENKA) its nonce, its proof
# proof  (add-on)  its proof -- sent only once TENKA's proof checked out
# welcome / reject (TENKA)
#
# The token itself is never sent. A program that took this port while TENKA
# was down gets a hello with a random nonce and nothing more: it cannot make
# TENKA's proof, so the add-on says nothing else and answers no request.

#: How long a client has to say hello, and once challenged, to prove. It holds
#: no slot while it thinks, but the socket is open.
PROOF_TIMEOUT_S = 10.0
#: Before the proof, a frame is a hello or a proof: a few hundred bytes. Larger
#: is refused before it is parsed.
PRE_AUTH_FRAME_BYTES = 4096
#: Of what a client sent, the most that is repeated in a reason or a log line.
_SHOWN = 24

_NONCE_RE = re.compile(rf"[0-9a-f]{{{2 * proto.Proof.NONCE_BYTES}}}")
_PROOF_RE = re.compile(r"[0-9a-f]{64}")


def make_nonce() -> str:
    """Fresh random bytes for one connection, as lower-case hex."""
    return secrets.token_hex(proto.Proof.NONCE_BYTES)


def prove(token: str, label: str, client_nonce: str, server_nonce: str) -> str:
    """The proof `label`'s side sends: HMAC-SHA256 keyed with the token."""
    message = f"{label}\n{client_nonce}\n{server_nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _shown_version(version: Any) -> str:
    """A client's `protocolVersion`, fit to repeat: a small integer as it is,
    anything else by its type only."""
    if type(version) is int and -10 ** 6 < version < 10 ** 6:
        return str(version)
    return f"<{type(version).__name__}>"[:_SHOWN]


def evaluate_hello(
    hello: Any,
    *,
    origin: str | None,
    expected_token: str | None,
) -> HandshakeVerdict:
    """Decide a `hello` frame: may it be challenged? Pure; no I/O, no state.

    Occupancy is not looked at here: a second add-on is refused only once it
    has proved it holds the token, so a client without it cannot learn
    whether one is connected.
    """
    if not isinstance(hello, dict) or hello.get("type") != proto.Frame.HELLO:
        return HandshakeVerdict(False, proto.Err.PROTOCOL_MISMATCH, "first frame was not hello")

    # Before anything else is read: a client that is not an extension gets no
    # challenge, so it never sees a proof made with the token.
    if origin is None or not origin.startswith(EXTENSION_ORIGIN_SCHEMES):
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED, "origin is not a browser extension",
        )

    version = hello.get("protocolVersion")
    if type(version) is int and version < proto.PROTOCOL_VERSION:
        return HandshakeVerdict(
            False, proto.Err.PROTOCOL_MISMATCH,
            f"protocol {_shown_version(version)} != {proto.PROTOCOL_VERSION}: "
            f"update the add-on",
        )
    if type(version) is not int or version != proto.PROTOCOL_VERSION:
        return HandshakeVerdict(
            False, proto.Err.PROTOCOL_MISMATCH,
            f"protocol {_shown_version(version)} != {proto.PROTOCOL_VERSION}",
        )

    if not expected_token:
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "no Web Intelligence token has been minted on this machine",
        )

    nonce = hello.get("nonce")
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        return HandshakeVerdict(
            False, proto.Err.PROTOCOL_MISMATCH, "hello has no usable nonce",
        )
    return HandshakeVerdict(True)


def evaluate_proof(
    frame: Any,
    *,
    expected_token: str | None,
    client_nonce: str,
    server_nonce: str,
    occupied: bool,
) -> HandshakeVerdict:
    """Decide the client's `proof` frame. Pure; no I/O, no state."""
    if not isinstance(frame, dict) or frame.get("type") != proto.Frame.PROOF:
        return HandshakeVerdict(False, proto.Err.PROTOCOL_MISMATCH, "expected a proof")
    if not expected_token:
        # The token went between the hello and the proof.
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED,
            "no Web Intelligence token has been minted on this machine",
        )
    expected = prove(expected_token, proto.Proof.CLIENT_LABEL, client_nonce, server_nonce)
    given = frame.get("proof")
    # The shape first, which says nothing about the token; then compared in
    # constant time, as two ASCII strings of one length.
    if (not isinstance(given, str) or not _PROOF_RE.fullmatch(given)
            or not hmac.compare_digest(given.encode("ascii"), expected.encode("ascii"))):
        return HandshakeVerdict(False, proto.Err.UNAUTHORIZED, "bad token")

    if occupied:
        return HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED, "another add-on is already connected",
        )
    return HandshakeVerdict(True)


# ─── The registry ─────────────────────────────────────────────────────────

_connection: DroverConnection | None = None
#: The socket behind `_connection`, so an evicted one can be closed.
_socket: Any = None


def current_connection() -> DroverConnection | None:
    return _connection if (_connection is not None and _connection.connected) else None


def is_occupied() -> bool:
    return current_connection() is not None


def register(connection: DroverConnection, websocket: Any = None) -> None:
    global _connection, _socket
    _connection = connection
    _socket = websocket


def unregister(connection: DroverConnection, reason: str = "closed") -> None:
    global _connection, _socket
    connection.close(reason)
    if _connection is connection:
        _connection = None
        _socket = None


async def evict_if_dead(*, timeout: float = 2.0) -> bool:
    """Free the slot if whoever holds it is no longer answering, and close
    its socket.

    True when a dead incumbent was evicted. See `extension_ws.evict_if_dead`
    for why a ghost socket can hold the slot. An error reply counts as alive:
    something was there to send it.
    """
    conn = current_connection()
    if conn is None:
        return False
    sock = _socket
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
        if sock is not None:
            await _close_quietly(sock)
        return True


def reset_state_for_test() -> None:
    """Test helper. Never call from production code."""
    global _connection, _socket
    if _connection is not None:
        _connection.close("test reset")
    _connection = None
    _socket = None


# ─── One socket, start to finish ──────────────────────────────────────────


async def _close_quietly(websocket: Any) -> None:
    """Close, tolerating a socket the client already dropped."""
    try:
        await websocket.close(code=1008)
    except Exception:
        pass


async def _refuse(websocket: WebSocket, verdict: HandshakeVerdict) -> None:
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


class _FrameTooLarge(Exception):
    """A frame before the proof, larger than any honest one."""


async def _pre_auth_frame(websocket: WebSocket) -> Any:
    """One frame from a client not yet proved: waited for no longer than
    `PROOF_TIMEOUT_S`, and refused unparsed past `PRE_AUTH_FRAME_BYTES`.

    The server below still reads a frame of up to its own limit before this
    sees it; what this bounds is the waiting and the parsing."""
    text = await asyncio.wait_for(websocket.receive_text(), PROOF_TIMEOUT_S)
    if len(text) > PRE_AUTH_FRAME_BYTES or len(text.encode("utf-8")) > PRE_AUTH_FRAME_BYTES:
        raise _FrameTooLarge(len(text))
    return json.loads(text)


async def serve_session(websocket: WebSocket) -> None:
    """Handshake one client and route its frames until it goes away.

    The caller has already established that the connection arrived on the
    `webintel` listener; nothing here checks that.
    """
    await websocket.accept()
    try:
        first = await _pre_auth_frame(websocket)
    except Exception as e:
        logger.warning(
            f"[WEBINTEL] first frame was unreadable ({type(e).__name__}); closing"
        )
        await _close_quietly(websocket)
        return

    origin = websocket.headers.get("origin")
    token = read_token()
    verdict = evaluate_hello(first, origin=origin, expected_token=token)
    if not verdict.ok:
        await _refuse(websocket, verdict)
        return

    client_nonce, server_nonce = first["nonce"], make_nonce()
    try:
        await websocket.send_text(json.dumps({
            "type": proto.Frame.CHALLENGE,
            "nonce": server_nonce,
            "proof": prove(token, proto.Proof.SERVER_LABEL, client_nonce, server_nonce),
        }))
        answer = await _pre_auth_frame(websocket)
    except asyncio.TimeoutError:
        await _refuse(websocket, HandshakeVerdict(
            False, proto.Err.UNAUTHORIZED, "no proof in time"))
        return
    except Exception as e:
        logger.info(f"[WEBINTEL] handshake ended before a proof ({type(e).__name__})")
        await _close_quietly(websocket)
        return

    def judge(occupied: bool) -> HandshakeVerdict:
        # The token as it is now: one replaced meanwhile is the one that counts.
        return evaluate_proof(answer, expected_token=read_token(),
                              client_nonce=client_nonce, server_nonce=server_nonce,
                              occupied=occupied)

    # A silent incumbent is probed only for a newcomer that proved it holds
    # the token, so a client without it cannot make TENKA do it.
    if is_occupied() and judge(False).ok:
        await evict_if_dead()

    # No `await` between this verdict and `register`, so two newcomers cannot
    # both take the slot.
    verdict = judge(is_occupied())
    if not verdict.ok:
        await _refuse(websocket, verdict)
        return

    version = first.get("extensionVersion")
    connection = DroverConnection(
        send_json=lambda frame: websocket.send_text(json.dumps(frame)),
        protocol_version=proto.PROTOCOL_VERSION,
        extension_version=version[:_SHOWN] if isinstance(version, str) else "",
    )
    register(connection, websocket)
    reason = "closed"
    try:
        await websocket.send_text(json.dumps({"type": proto.Frame.WELCOME}))
        logger.info(f"[WEBINTEL] connected: version={connection.extension_version!r}")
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
