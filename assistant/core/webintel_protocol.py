"""
webintel_protocol.py — the Web Intelligence wire protocol, mirrored from the
add-on's `protocol.js`.

The add-on records one tab read-only and answers questions about what it saw.
It dials in the way Drover does and speaks the same frame shapes, but it is a
separate add-on with its own version, port, token and vocabulary. The two
halves are changed together, with `PROTOCOL_VERSION` bumped.

Constants only. No transport, no state — for the reason given in
`drover_protocol.py`, and in `core/` for the same layering reason.

**No method here approves, enables or changes a rule, and none may be added.**
TENKA asks; the add-on never asks TENKA to do anything.
"""
from __future__ import annotations

from typing import Final

#: Bumped on ANY breaking change to a frame shape or a method name. Compared in
#: the `hello` frame and refused outright on a mismatch.
#:
#: 2: the token never crosses the wire. Each side proves it holds it with a
#: keyed hash over two fresh nonces (`Proof`), the server first.
PROTOCOL_VERSION: Final[int] = 2


class Frame:
    """`type` values. Every frame on the wire carries one.

    The same values as Drover's, because the connection class that routes them
    is shared (`io/api/extension_ws.py`).
    """

    HELLO: Final[str] = "hello"
    #: Server -> client, answering a `hello`: its nonce and its proof.
    #: Handshake only; the shared connection class never sees it.
    CHALLENGE: Final[str] = "challenge"
    #: Client -> server, once the server's proof checked out: its own proof.
    #: Handshake only.
    PROOF: Final[str] = "proof"
    WELCOME: Final[str] = "welcome"
    REJECT: Final[str] = "reject"
    REQUEST: Final[str] = "request"
    RESPONSE: Final[str] = "response"
    EVENT: Final[str] = "event"
    PING: Final[str] = "ping"


class Proof:
    """The handshake's proofs: HMAC-SHA256, keyed with the token's UTF-8
    bytes, over `<label>\\n<client nonce>\\n<server nonce>`, sent as
    lower-case hex.

    Each side sends `NONCE_BYTES` fresh random bytes, as lower-case hex, on
    every connection. The labels differ, so neither side's proof can be sent
    back as the other's. The server proves first, and the add-on answers
    nothing until it has; the server accepts nothing until the add-on has.
    """

    SERVER_LABEL: Final[str] = "tenka-webintel/2 server"
    CLIENT_LABEL: Final[str] = "tenka-webintel/2 client"
    NONCE_BYTES: Final[int] = 32


class Rpc:
    """What TENKA may ask. Reads, plus stopping the recording."""

    WATCH_STATUS: Final[str] = "watch.status"
    WATCH_STOP: Final[str] = "watch.stop"
    REQUESTS_LIST: Final[str] = "requests.list"
    REQUESTS_FAILURES: Final[str] = "requests.failures"
    SEARCH: Final[str] = "search"


class Err:
    """Error codes. Numeric and stable, numbered as Drover's are."""

    PROTOCOL_MISMATCH: Final[int] = 1005
    UNAUTHORIZED: Final[int] = 1007
    UNKNOWN_METHOD: Final[int] = 1008
    INTERNAL: Final[int] = 1009
    #: The call itself is wrong; asking again will not help.
    BAD_PARAMS: Final[int] = 1010
