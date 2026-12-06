"""Lets a handler request a graceful process exit after the current turn.

actions/ sits below main.py in TENKA's layering (actions/ -> main.py), so a
handler can't reach up and set main.py's own shutdown event directly
without inverting that dependency. This is the generic, bottom-layer
signal both sides can touch: a handler calls request() when it knows the
process must restart before anything else can safely run (e.g. after a
backup restore replaces the live database out from under the running
process); main.py's turn loop checks is_requested() right where it already
checks for the "shutdown" intent, and drives the same graceful-exit path.
"""

# The launcher (start_assistant.bat) relaunches the process when it exits with
# this code. 75 is BSD's EX_TEMPFAIL ("try again"), which is what a restart is,
# and it collides with nothing Python or the CRT emits on its own.
RESTART_EXIT_CODE = 75

_requested = False
_restart = False


def request(restart: bool = False) -> None:
    """Ask the process to exit gracefully after finishing the current turn.

    restart=True also asks the launcher to start a fresh process afterwards.
    A later plain request() never cancels a restart already asked for.
    """
    global _requested, _restart
    _requested = True
    _restart = _restart or restart


def is_requested() -> bool:
    return _requested


def is_restart() -> bool:
    return _requested and _restart


def exit_code() -> int:
    """Process exit code for the graceful exit this signal asked for."""
    return RESTART_EXIT_CODE if is_restart() else 0


def _reset_for_testing() -> None:
    global _requested, _restart
    _requested = False
    _restart = False
