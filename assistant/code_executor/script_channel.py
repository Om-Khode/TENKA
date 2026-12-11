"""script_channel.py — TENKA's end of the private line to one sandboxed script.

A pair of pipes only that script inherits, carrying one JSON object per line.
What may be asked comes from the run's own kind and service, never from the
request: the script on the other end is not trusted.
"""

import ipaddress
import json
import logging
import msvcrt
import os
import socket
import threading
import webbrowser
from urllib.parse import urlsplit

from .. import service_registry
from . import facts
from .run_kinds import LOCAL, MESSAGING, ONLINE

logger = logging.getLogger("code_executor")

_MAX_REQUEST = 64 * 1024
# A run with the user's files cannot open pages: a link can carry data out.
_VERBS = {
    MESSAGING: frozenset({"messaging"}),
    LOCAL: frozenset({"set_volume", "set_mute"}),
    ONLINE: frozenset({"open_url"}),
}
_NOT_ALLOWED = "This script isn't allowed to ask for that."


def _no(reason: str) -> dict:
    return {"ok": False, "error": reason}


def _addresses(host: str) -> set[str]:
    return {found[4][0] for found in socket.getaddrinfo(host, None)}


def _is_public_host(host: str) -> bool:
    """True only if every address `host` leads to is on the open internet.

    The sandbox cannot reach this PC or the home network, so it must not get
    the browser to do it instead.
    """
    if not host:
        return False
    try:
        found = _addresses(host)
        return bool(found) and all(
            ipaddress.ip_address(address.split("%")[0]).is_global for address in found)
    except (OSError, ValueError):
        return False


class Channel:
    """Open for the length of one run.

    Pass `child_handles` to the process and add `env` to its environment.
    """

    def __init__(self, kind: str, service: str | None):
        self.kind = kind
        self.service = service
        self.child_handles: tuple[int, int] = ()
        self.env: dict[str, str] = {}
        self._child_fds: tuple[int, ...] = ()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "Channel":
        request_read, request_write = os.pipe()
        reply_read, reply_write = os.pipe()
        self._child_fds = (reply_read, request_write)
        self.child_handles = (msvcrt.get_osfhandle(reply_read),
                              msvcrt.get_osfhandle(request_write))
        self.env = {"TENKA_HOST_READ": str(self.child_handles[0]),
                    "TENKA_HOST_WRITE": str(self.child_handles[1])}
        self._thread = threading.Thread(
            target=self._serve, args=(request_read, reply_write),
            name="tenka-channel", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        # With the script gone, closing our copies of its ends stops the
        # listener, which closes its own.
        for fd in self._child_fds:
            os.close(fd)
        self._thread.join(5)

    def _serve(self, request_read: int, reply_write: int) -> None:
        try:
            with open(request_read, "rb") as requests, open(reply_write, "wb") as replies:
                while line := requests.readline(_MAX_REQUEST + 1):
                    if len(line) > _MAX_REQUEST:
                        while line and not line.endswith(b"\n"):
                            line = requests.readline(_MAX_REQUEST)
                        reply = _no("That request is too big.")
                    else:
                        reply = self._answer(line)
                    replies.write(json.dumps(reply, default=str).encode("utf-8") + b"\n")
                    replies.flush()
        except OSError:  # the script ended mid-conversation
            return

    def _answer(self, line: bytes) -> dict:
        try:
            request = json.loads(line.decode("utf-8"))
            verb = str(request["verb"])
        except (ValueError, KeyError, TypeError):
            return _no("I couldn't read that request.")
        if verb not in _VERBS[self.kind]:
            logger.warning(f"[CODE] A {self.kind} script asked for '{verb[:40]}': refused")
            return _no(_NOT_ALLOWED)
        handlers = {"messaging": self._messaging, "set_volume": self._set_volume,
                    "set_mute": self._set_mute, "open_url": self._open_url}
        try:
            return handlers[verb](request)
        except Exception as e:
            logger.warning(f"[CODE] Script request '{verb}' failed: {e}")
            return _no(str(e))

    # ─── The requests ────────────────────────────────────────────────────────

    def _messaging(self, request: dict) -> dict:
        if request.get("service", self.service) != self.service:
            return _no(_NOT_ALLOWED)
        action = str(request.get("action"))
        if action not in service_registry.SCRIPT_ACTIONS.get(self.service, frozenset()):
            logger.warning(f"[CODE] Script asked '{self.service}' for '{action[:40]}': refused")
            return _no(_NOT_ALLOWED)
        from ..io import messaging_bridge
        return messaging_bridge._from_script(self.service, action, request.get("params"))

    def _set_volume(self, request: dict) -> dict:
        percent = request.get("percent")
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            return _no("Volume is a number from 0 to 100.")
        facts.speakers().SetMasterVolumeLevelScalar(percent / 100, None)
        return {"ok": True}

    def _set_mute(self, request: dict) -> dict:
        muted = request.get("muted")
        if not isinstance(muted, bool):
            return _no("Mute is true or false.")
        facts.speakers().SetMute(int(muted), None)
        return {"ok": True}

    def _open_url(self, request: dict) -> dict:
        url = request.get("url")
        # Browsers treat a backslash as a slash, so the host they see can differ.
        if not isinstance(url, str) or "\\" in url or any(c <= " " for c in url):
            return _no("That isn't a web address.")
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            return _no("I only open http and https pages.")
        if "@" in parts.netloc or not _is_public_host(parts.hostname or ""):
            return _no("I only open pages on the public internet.")
        webbrowser.open(url)
        return {"ok": True}
