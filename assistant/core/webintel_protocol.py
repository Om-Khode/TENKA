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
PROTOCOL_VERSION: Final[int] = 1


class Frame:
    """`type` values. Every frame on the wire carries one.

    The same values as Drover's, because the connection class that routes them
    is shared (`io/api/extension_ws.py`).
    """

    HELLO: Final[str] = "hello"
    WELCOME: Final[str] = "welcome"
    REJECT: Final[str] = "reject"
    REQUEST: Final[str] = "request"
    RESPONSE: Final[str] = "response"
    EVENT: Final[str] = "event"
    PING: Final[str] = "ping"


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
