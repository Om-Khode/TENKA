"""The one place speech is played.

Stopping is a number, not a call: `stop()` only counts, and the thread that owns
a stream notices and aborts it itself. PortAudio is never touched from a second
thread, which could end the process (KI-44).
"""
import contextvars
import threading
from typing import Optional

import numpy as np
import sounddevice as sd

from ... import config
from . import ducking

_lock = threading.Lock()
_stops = 0
_latest = 0

# The stop count when this turn began, so a Stop pressed while she was still
# thinking also covers what the turn says afterwards.
turn_mark: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar(
    "speech_turn_mark", default=None)


def mark() -> int:
    """The current stop count."""
    with _lock:
        return _stops


def stop() -> None:
    """Silence everything that started, or was owed, before now."""
    global _stops
    with _lock:
        _stops += 1


def since_now() -> int:
    """What a speech call should measure stops against."""
    turn = turn_mark.get()
    return mark() if turn is None else turn


def stopped_this_turn() -> bool:
    """Whether Stop was pressed since this turn began."""
    return mark() != since_now()


def _gain() -> float:
    """Read per block, so a change is heard at once."""
    if getattr(config, "TTS_MUTED", False):
        return 0.0
    return min(1.0, max(0.0, float(getattr(config, "TTS_VOLUME", 1.0))))


def audible() -> bool:
    """Whether anything played now could be heard: not muted, not at zero."""
    return _gain() > 0


def play(audio: np.ndarray, sr: int, *, since: int,
         cancel: Optional[threading.Event] = None) -> None:
    """Play and block. Silent if stopped after `since`, or if `cancel` is set.

    One voice at a time: whatever is already playing gives way to this.
    """
    global _latest

    def _stopped() -> bool:
        return mark() != since or (cancel is not None and cancel.is_set())

    if _stopped():
        return
    with _lock:
        _latest += 1
        mine = _latest
    data = np.asarray(audio)
    if data.dtype.kind == "f":
        data = data.astype(np.float32)
    if data.ndim == 1:
        data = data.reshape(-1, 1)
    finished = threading.Event()
    position = [0]

    def _callback(outdata, frames, _time_info, _status):
        end = position[0] + frames
        if end >= len(data):
            chunk = len(data) - position[0]
            outdata[:chunk] = data[position[0]:]
            outdata[chunk:] = 0
            np.multiply(outdata, _gain(), out=outdata, casting="unsafe")
            raise sd.CallbackStop()
        outdata[:] = data[position[0]:end]
        np.multiply(outdata, _gain(), out=outdata, casting="unsafe")
        position[0] = end

    # Speech nobody can hear lowers nothing.
    ducked = ducking.duck("speaking") if _gain() > 0 else None
    try:
        stream = sd.OutputStream(
            samplerate=sr,
            channels=data.shape[1],
            dtype=data.dtype,
            callback=_callback,
            finished_callback=finished.set,
        )
        try:
            stream.start()
            while not finished.is_set():
                if _stopped() or _latest != mine:
                    stream.abort()
                    return
                finished.wait(0.01)
        finally:
            stream.close()
    finally:
        ducking.restore(ducked)
