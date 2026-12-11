"""Ask TENKA for the few things a sandboxed script cannot do itself.

This file is copied next to the script that imports it, and uses only the
standard library. Every call returns a dict with "ok", and "error" when it is
False. TENKA decides what this particular script may ask.
"""

import json
import msvcrt
import os

_streams = None


def _connect():
    global _streams
    if _streams is None:
        read = msvcrt.open_osfhandle(int(os.environ["TENKA_HOST_READ"]), os.O_BINARY)
        write = msvcrt.open_osfhandle(int(os.environ["TENKA_HOST_WRITE"]), os.O_BINARY)
        _streams = (open(read, "rb"), open(write, "wb"))
    return _streams


def _ask(request: dict) -> dict:
    try:
        replies, requests = _connect()
        requests.write(json.dumps(request).encode("utf-8") + b"\n")
        requests.flush()
        reply = replies.readline()
        if reply:
            return json.loads(reply)
    except (KeyError, OSError, ValueError):
        pass
    return {"ok": False, "error": "TENKA isn't listening to this script."}


def messaging(action: str, **params) -> dict:
    """Read from the messaging service this task is about. Cannot send."""
    return _ask({"verb": "messaging", "action": action, "params": params})


def set_volume(percent: int) -> dict:
    """Set the speaker volume, 0 to 100."""
    return _ask({"verb": "set_volume", "percent": percent})


def set_mute(muted: bool) -> dict:
    """Mute or unmute the speakers."""
    return _ask({"verb": "set_mute", "muted": muted})


def open_url(url: str) -> dict:
    """Open a web page in the user's browser. http and https only."""
    return _ask({"verb": "open_url", "url": url})
