"""ducking.py — other programs' sound is lowered while TENKA listens.

Windows keeps a volume per program and remembers it after the program closes, so
every change made here is put back: when listening ends, after a limit if it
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

_LIMIT_SECS = 60.0      # nobody holds the talk button this long
_ACTIVE = 1             # a session that is playing right now

_jobs: queue.Queue = queue.Queue()
_worker: threading.Thread | None = None
_timer: threading.Timer | None = None
_lock = threading.Lock()
_listening = 0                  # recordings open at once
_lowered: list = []             # (control, was, set to) -- sound thread only


def _sessions() -> list:
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities.GetAllSessions()


def _lower() -> None:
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


def _raise() -> None:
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


def duck() -> None:
    """Listening has started."""
    global _listening, _timer
    with _lock:
        if config.DUCK_LEVEL >= 1:
            return
        _listening += 1
        if _listening == 1:
            _post(_lower)
            _timer = threading.Timer(_LIMIT_SECS, release_all)
            _timer.daemon = True
            _timer.start()


def restore() -> None:
    """One recording has ended; the sound comes back after the last one."""
    global _listening
    with _lock:
        if not _listening:
            return
        _listening -= 1
        if not _listening:
            _finish()


def release_all() -> None:
    global _listening
    with _lock:
        if _listening:
            _listening = 0
            _finish()


def _finish() -> None:
    if _timer and _timer is not threading.current_thread():
        _timer.cancel()
    _post(_raise)


def _at_exit() -> None:
    release_all()
    wait()


atexit.register(_at_exit)
