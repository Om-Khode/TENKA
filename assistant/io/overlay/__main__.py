# assistant/io/overlay/__main__.py
"""overlay subprocess entry point.

Run as: python -m assistant.io.overlay
Flags:  --headless   (no window: echo each event's type to stderr, for tests)

Spawned by overlay_manager.py. Speaks protocol v3 (`ipc.py`): events arrive
on stdin, and stdout carries protocol lines only -- `sys.stdout` is pointed
at stderr at startup so a stray print cannot corrupt the pipe. Says `ready`
once it can draw, which is what makes the parent replay the current state.

The window is the Qt Quick notch (`host.py`, `bridge.py`, `qml/`). If Qt is
missing or the window does not load, the child says so plainly on the
console (its stderr is TENKA's) and exits with `EXIT_UNAVAILABLE`; the
manager then stops trying and TENKA runs on without a notch.

Nothing here prints a message body.
"""
from __future__ import annotations

import argparse
import sys
import threading

from .ipc import EXIT_UNAVAILABLE, TO_OVERLAY, encode, parse_event

_protocol_out = None  # the real stdout, taken over by `_claim_stdout`
_say_lock = threading.Lock()


def _claim_stdout() -> None:
    """Keep the real stdout for protocol lines; send prints to stderr."""
    global _protocol_out
    _protocol_out = sys.stdout
    sys.stdout = sys.stderr


def _say(event: dict) -> None:
    """One protocol line to the parent. A parent that is gone is ignored --
    stdin's EOF is how this process learns it should exit."""
    try:
        with _say_lock:
            _protocol_out.write(encode(event))
            _protocol_out.flush()
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def _describe(evt: dict) -> str:
    """What headless mode echoes: the type and, for the two kinds that have
    one, the phase or command. Never a body."""
    kind = evt["type"]
    if kind == "status":
        return f"status {evt['phase']}"
    if kind == "cmd":
        return f"cmd {evt['cmd']}"
    return kind


def _run_headless() -> int:
    """Test mode: parse stdin lines, echo each type to stderr, exit on EOF."""
    sys.stdin.reconfigure(line_buffering=True)
    _say({"type": "ready"})
    for line in sys.stdin:
        result = parse_event(line)
        if result.ok and result.event["type"] not in TO_OVERLAY:
            print("[overlay] ignored a message meant for the engine",
                  file=sys.stderr, flush=True)
        elif result.ok:
            evt = result.event
            if evt["type"] == "cmd" and evt["cmd"] == "quit":
                print("[overlay] quit cmd received", file=sys.stderr, flush=True)
                return 0
            print(f"[overlay] parsed: {_describe(evt)}", file=sys.stderr, flush=True)
        else:
            print(f"[overlay] parse error: {result.error}", file=sys.stderr, flush=True)
        if result.warning:
            print(f"[overlay] warning: {result.warning}", file=sys.stderr, flush=True)
    return 0


_NO_QT_HINT = ("To get it back, install the requirements (PySide6-Essentials) "
               "and restart TENKA.")
_NO_WINDOW_HINT = ("The lines above say what failed; restart TENKA to try "
                   "again.")


def _unavailable(reason: str, hint: str) -> int:
    """Say plainly on the console that there is no notch, why, and what to
    do, then exit with `EXIT_UNAVAILABLE` so the manager does not try again."""
    print(f"[overlay] The notch cannot start: {reason}. TENKA keeps running "
          f"without it -- use voice or type in this console. {hint}",
          file=sys.stderr, flush=True)
    return EXIT_UNAVAILABLE


def _run_gui() -> int:
    """The Qt notch. If it cannot start, says so and exits; nothing is read
    from stdin and nothing is said on the pipe first. Only a missing Qt is
    told to install it: a window that failed to load has Qt already."""
    try:
        from .host import NotchUnavailable, run_notch
    except ImportError as e:
        return _unavailable(f"Qt could not be loaded ({type(e).__name__})",
                            _NO_QT_HINT)
    try:
        return run_notch(_say)
    except NotchUnavailable as e:
        return _unavailable(str(e), _NO_WINDOW_HINT)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true",
                        help="parse stdin only, no window (for tests)")
    args = parser.parse_args()
    _claim_stdout()
    if args.headless:
        return _run_headless()
    return _run_gui()


if __name__ == "__main__":
    sys.exit(main())
