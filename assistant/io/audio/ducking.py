"""ducking.py — other programs' sound is lowered while TENKA listens or talks.

Windows keeps a volume per program and remembers it after the program closes, so
every change made here is put back: when the talking ends, after a limit if it
never does, and when TENKA exits.

One thread does the sound work. The controls it holds may only be used on the
thread that made them, and starting to listen must not wait for them.
"""
from __future__ import annotations

import atexit
import logging
import os
import queue
import threading

from ... import config

logger = logging.getLogger("ducking")

_LIMIT_SECS = 300.0     # no one recording or reply lasts this long
_GRACE_SECS = 0.5       # one sentence ends and the next begins
_ACTIVE = 1             # a session that is playing right now

_jobs: queue.Queue = queue.Queue()
_worker: threading.Thread | None = None
_timer: threading.Timer | None = None      # gives up on a talker
_grace: threading.Timer | None = None      # the pause before restoring
_lock = threading.Lock()
_holders: set = set()           # who is listening or talking now
_lowered: list = []             # (control, was, set to) -- sound thread only


def _sessions() -> list:
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities.GetAllSessions()


def _lower() -> None:
    if _lowered:
        return              # still down from a moment ago
    for session in _sessions():
        try:
            # Not her own voice, nor the system's sounds, nor what is silent.
            if session.ProcessId in (0, os.getpid()) or session.State != _ACTIVE:
                continue
            control = session.SimpleAudioVolume
            was = control.GetMasterVolume()
            if was <= 0:
                continue
            control.SetMasterVolume(was * config.DUCK_LEVEL, None)
            _lowered.append((control, was, control.GetMasterVolume()))
        except Exception as e:
            logger.debug(f"could not lower one program: {e}")
    if _lowered:
        logger.info(f"lowered {len(_lowered)} program(s)")


def _raise() -> None:
    if _lowered:
        logger.info(f"restoring {len(_lowered)} program(s)")
    while _lowered:
        control, was, set_to = _lowered.pop()
        try:
            if abs(control.GetMasterVolume() - set_to) > 0.01:
                continue        # moved by the user meanwhile
            control.SetMasterVolume(was, None)
        except Exception as e:
            logger.warning(f"could not restore a program's volume: {e}")


def _run() -> None:
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception as e:
        logger.debug(f"COM was not initialised here: {e}")
    while True:
        job = _jobs.get()
        try:
            job()
        except Exception as e:
            logger.warning(f"could not change other programs' volume: {e}")


def _post(job) -> None:
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_run, daemon=True, name="ducking")
        _worker.start()
    _jobs.put(job)


def wait(timeout: float = 2.0) -> bool:
    """Has everything asked for so far been done?"""
    done = threading.Event()
    _post(done.set)
    return done.wait(timeout)


def _wanted(reason: str) -> bool:
    if config.DUCK_LEVEL >= 1 or config.DUCK_MODE == "off":
        return False
    return not (reason == "speaking" and config.DUCK_MODE == "when_you_talk")


def _start(seconds: float, job) -> threading.Timer:
    timer = threading.Timer(seconds, job)
    timer.daemon = True
    timer.start()
    return timer


def duck(reason: str = "listening") -> object | None:
    """Someone has started talking: "listening" to the user, or "speaking".
    Returns what to hand to `restore`, or None when nothing is to be lowered."""
    global _timer, _grace
    if not _wanted(reason):
        return None
    token = object()
    with _lock:
        if _grace:
            _grace.cancel()
            _grace = None
        if not _holders:
            _post(_lower)
        _holders.add(token)
        if _timer:
            _timer.cancel()
        _timer = _start(_LIMIT_SECS, release_all)
    return token


def restore(token: object | None) -> None:
    """One of them has finished; the sound comes back after the last one."""
    global _grace
    with _lock:
        if token not in _holders:
            return
        _holders.discard(token)
        if _holders:
            return
        if _timer:
            _timer.cancel()
        if _GRACE_SECS <= 0:
            _post(_raise)
        else:
            _grace = _start(_GRACE_SECS, _after_grace)


def _after_grace() -> None:
    global _grace
    with _lock:
        if not _holders:
            _grace = None
            _post(_raise)


def release_all() -> None:
    """Put everything back now."""
    global _grace
    with _lock:
        _holders.clear()
        for timer in (_timer, _grace):
            if timer and timer is not threading.current_thread():
                timer.cancel()
        _grace = None
        _post(_raise)


def _at_exit() -> None:
    release_all()
    wait()


atexit.register(_at_exit)
