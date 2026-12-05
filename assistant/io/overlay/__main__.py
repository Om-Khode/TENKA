# assistant/io/overlay/__main__.py
"""overlay subprocess entry point.

Run as: python -m assistant.io.overlay
Flags:  --headless   (no window: echo each event's type to stderr, for tests)

Spawned by overlay_manager.py. Speaks protocol v3 (`ipc.py`): events arrive
on stdin, and stdout carries protocol lines only -- `sys.stdout` is pointed
at stderr at startup so a stray print cannot corrupt the pipe. Says `ready`
once it can draw, which is what makes the parent replay the current state.

The window is the Qt Quick notch (`host.py`, `bridge.py`, `qml/`). If Qt is
missing or the window does not load, the child says so on stderr and falls
back to the Tk status pill, so TENKA is never left without a status display.
(The pill is removed in Task 9; until then it is the fallback.)

Nothing here prints a message body.
"""
from __future__ import annotations

import argparse
import ctypes
import sys
import threading

from .ipc import TO_OVERLAY, encode, parse_event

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


def _run_gui() -> int:
    """The Qt notch, or the Tk pill if the notch cannot start."""
    try:
        from .host import NotchUnavailable, run_notch
    except ImportError as e:
        print(f"[overlay] Qt notch unavailable ({type(e).__name__}: is "
              f"PySide6-Essentials installed?) -- using the status pill",
              file=sys.stderr, flush=True)
        return _run_tk()
    try:
        return run_notch(_say)
    except NotchUnavailable as e:
        print(f"[overlay] {e} -- using the status pill", file=sys.stderr, flush=True)
        return _run_tk()


def _run_tk() -> int:
    """Fallback: the Tk status pill. Draws `status`, obeys `cmd`."""
    import tkinter as tk
    if not hasattr(ctypes, "windll"):
        print("[overlay] ctypes.windll not available — overlay requires Windows", file=sys.stderr)
        return 1
    from .windows import StatusPill

    root = tk.Tk()
    root.withdraw()  # no main window
    pill = StatusPill(root)

    state = {
        "phase": "IDLE", "detail": "", "step": None, "tier": None, "running": True,
        "prev_substantive": False,  # was the last shown phase non-IDLE / non-LISTENING?
        "hide_job": None,           # tk.after id for delayed hide after DONE/STOPPED
        "stopped_armed": False,     # STOPPED was just shown — suppress the next Done flash
    }

    # Phases that, when followed by IDLE, should briefly show "Done" first.
    # SPEAKING is excluded — the audio itself is the acknowledgment, no need
    # for a redundant green check after every small-talk reply.
    # STOPPED is excluded — the red X already announced the cancellation.
    _NON_DONE_TRANSITIONS = frozenset({"IDLE", "LISTENING", "SPEAKING", "DONE", "STOPPED"})
    _DONE_HOLD_MS = 1200
    _STOPPED_HOLD_MS = 1200

    def _on_event(evt: dict) -> None:
        if evt["type"] == "cmd" and evt["cmd"] == "quit":
            state["running"] = False
            root.after(0, root.quit)
            return
        if evt["type"] != "status":
            return  # the pill draws status only; the notch draws the rest
        state["phase"] = evt["phase"]
        state["detail"] = evt.get("detail", "")
        raw_step = evt.get("step")
        state["step"] = tuple(raw_step) if raw_step else None
        state["tier"] = evt.get("tier")
        root.after(0, _apply_state)

    def _cancel_hide_job():
        job = state.get("hide_job")
        if job is not None:
            try:
                root.after_cancel(job)
            except Exception:
                pass
            state["hide_job"] = None

    def _hide_now():
        state["hide_job"] = None
        pill.hide()

    def _apply_state() -> None:
        phase = state["phase"]
        if phase == "IDLE":
            # If STOPPED just flashed, the pill is already holding the X —
            # the trailing IDLE from the handler's finally must NOT collapse
            # it early or replace it with Done. Leave the timer running.
            if state["stopped_armed"]:
                return
            # If we just finished a substantive task, flash Done for ~1.2s.
            if state["prev_substantive"]:
                state["prev_substantive"] = False
                _cancel_hide_job()
                pill.update_content("DONE", "", None, None)
                pill.show()
                state["hide_job"] = root.after(_DONE_HOLD_MS, _hide_now)
            else:
                _cancel_hide_job()
                pill.hide()
            return
        if phase == "STOPPED":
            # Show the red X for ~1.2s, then hide. Mark stopped_armed so the
            # handler's finally-IDLE doesn't pre-empt the flash or trigger Done.
            _cancel_hide_job()
            state["stopped_armed"] = True
            state["prev_substantive"] = False
            pill.update_content("STOPPED", "", None, None)
            pill.show()

            def _hide_stopped():
                state["hide_job"] = None
                state["stopped_armed"] = False
                pill.hide()
            state["hide_job"] = root.after(_STOPPED_HOLD_MS, _hide_stopped)
            return
        # Non-IDLE, non-STOPPED update: cancel any pending hide and render.
        _cancel_hide_job()
        state["stopped_armed"] = False
        if phase not in _NON_DONE_TRANSITIONS:
            state["prev_substantive"] = True
        pill.update_content(phase, state["detail"], state["step"], state["tier"])
        pill.show()

    def _stdin_reader() -> None:
        sys.stdin.reconfigure(line_buffering=True)
        for line in sys.stdin:
            result = parse_event(line)
            if result.ok:
                _on_event(result.event)
            else:
                print(f"[overlay] {result.error}", file=sys.stderr, flush=True)
        state["running"] = False
        root.after(0, root.quit)

    threading.Thread(target=_stdin_reader, daemon=True, name="overlay-stdin").start()
    _say({"type": "ready"})

    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass  # parent TENKA was Ctrl+C'd; exit cleanly
    return 0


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
