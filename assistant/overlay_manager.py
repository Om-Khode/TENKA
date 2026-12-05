# assistant/overlay_manager.py
"""overlay subprocess lifecycle and its two-way pipe.

Spawns `python -m assistant.io.overlay` and talks to it in protocol v3
(`io/overlay/ipc.py`): JSON lines to its stdin, JSON lines back on its stdout.
Its stderr is inherited, so the child's own logs land beside ours.

- **`send` never blocks.** It queues; one writer thread per child owns the
  pipe. `select` cannot probe a pipe on Windows, so a thread is the only way
  to be sure a child that stops reading cannot stall a handler. The queue is
  bounded: status events are dropped first, and they are the only events
  ever dropped one by one. If the queue fills with events that may not be
  dropped, the child is not reading at all -- it is restarted, and the
  replay below restores what it was showing.
- **Nothing is sent until the child says `ready`.** Then it is sent the last
  status, the lock state and every open card (`ui_bus.replay()`), and only
  then the live stream. A respawned notch shows what the dead one showed.
- **A reader thread** turns the child's lines into calls to the handler set
  with `set_handler`. EOF on its stdout means the child is gone: it is
  respawned within a budget (3 in 60s), after which the manager goes silent
  and TENKA keeps running without it.
- **No message body is logged**, here or in the child: an error names a type
  or a field, never a value.

While the child runs, a sweeper closes any confirmation card whose question
has expired (`pending_registry.close_expired_cards`), since a question's
expiry is otherwise noticed only when something next reads it.
"""
from __future__ import annotations

import atexit
import collections
import logging
import subprocess
import sys
import threading
import time
from typing import Callable

from assistant.io.overlay.ipc import DROPPABLE, FROM_OVERLAY, encode, parse_event
from assistant.io.status_broadcaster import status
from assistant.io.ui_bus import ui_bus

logger = logging.getLogger("overlay_manager")


def _pref_enabled() -> bool:
    """Reads overlay_enabled preference (default True)."""
    try:
        from assistant.storage.db import get_db
        from assistant.storage.repos.preference import PreferenceRepo
        db = get_db()
        if db is None:
            return True
        repo = PreferenceRepo(db)
        pref = repo.get_preference("overlay_enabled")
        val = pref["value"] if pref else None
        if val is None:
            return True
        return str(val).lower() not in ("false", "0", "no", "off")
    except Exception:
        return True  # fail-open


_RESPAWN_BUDGET = 3
_RESPAWN_WINDOW_SECS = 60.0
_STOP_GRACE_SECS = 2.0
_JOIN_SECS = 1.0
_QUEUE_CAPACITY = 512        # lines waiting for the writer
_STATUS_HIGH_WATER = 32      # past this many waiting, a status is dropped
_SWEEP_INTERVAL_SECS = 1.0
_DROP_LOG_INTERVAL_SECS = 60.0

_DEFAULT_CMD = (sys.executable, "-m", "assistant.io.overlay")


class OverlayManager:
    def __init__(self, cmd: "list[str] | tuple[str, ...] | None" = None, *,
                 capacity: int = _QUEUE_CAPACITY,
                 status_high_water: int = _STATUS_HIGH_WATER,
                 sweep_interval: float = _SWEEP_INTERVAL_SECS) -> None:
        self._cmd = list(cmd) if cmd else list(_DEFAULT_CMD)
        self._capacity = capacity
        self._status_high_water = min(status_high_water, capacity)
        self._sweep_interval = sweep_interval

        self._proc: subprocess.Popen | None = None
        self._respawn_attempts: list[float] = []
        self._silent_mode = False

        # Lifecycle (start/stop/respawn) under one re-entrant lock; the queue
        # and per-child flags under a condition the writer waits on.
        self._life = threading.RLock()
        self._cond = threading.Condition()
        self._queue: collections.deque[tuple[str, str]] = collections.deque()
        self._gen = 0                 # bumps per child; stale threads compare
        self._ready = False
        self._dead_gen = -1           # the child already reported dead
        self._last_status: dict | None = None
        self._dropped = 0
        self._last_drop_log = 0.0
        self._threads: list[threading.Thread] = []

        self._handler: Callable[[dict], None] | None = None
        self._wired = False
        self._atexit_registered = False
        self._sweep_stop = threading.Event()
        self._sweeper: threading.Thread | None = None

    # ─── Public API ──────────────────────────────────────────────────────────

    def set_handler(self, handler: "Callable[[dict], None] | None") -> None:
        """Called, on the reader thread, with each valid message the child
        sends (including `ready`, after the replay has been queued)."""
        self._handler = handler

    def send(self, event: dict) -> None:
        """Queue `event` for the child. Never blocks, never raises."""
        kind = event.get("type")
        try:
            line = encode(event)
        except (TypeError, ValueError) as e:
            logger.warning("[overlay_mgr] cannot encode %s: %s",
                           kind, type(e).__name__)
            return
        with self._cond:
            if kind == "status":
                self._last_status = dict(event)
            if self._proc is None or not self._ready:
                return  # the replay on `ready` carries the state forward
            self._enqueue_locked(kind, line)

    def start(self) -> None:
        with self._life:
            if self._proc is not None and self._proc.poll() is None:
                return
            if not _pref_enabled():
                logger.info("[overlay_mgr] overlay_enabled=false — not spawning")
                return
            if self._silent_mode:
                logger.info("[overlay_mgr] silent mode — not spawning")
                return
            try:
                proc = subprocess.Popen(
                    self._cmd,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                    text=True, encoding="utf-8", bufsize=1,
                )
            except OSError as e:
                logger.error("[overlay_mgr] spawn failed: %s", type(e).__name__)
                return
            with self._cond:
                self._gen += 1
                gen = self._gen
                self._proc = proc
                self._ready = False
                self._queue.clear()
            self._threads = [
                threading.Thread(target=self._write_loop, args=(proc, gen),
                                 daemon=True, name="overlay-writer"),
                threading.Thread(target=self._read_loop, args=(proc, gen),
                                 daemon=True, name="overlay-reader"),
            ]
            for t in self._threads:
                t.start()
            if not self._wired:
                status.attach_ipc(self.send)
                ui_bus.subscribe(self.send)
                self._wired = True
            self._start_sweeper()
            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True
            logger.info("[overlay_mgr] started overlay pid=%s", proc.pid)

    def stop(self) -> None:
        """Stop the child and unhook from the buses."""
        with self._life:
            self._stop_child()
            if self._wired:
                status.detach_ipc()
                ui_bus.unsubscribe(self.send)
                self._wired = False
            self._stop_sweeper()

    def respawn(self) -> None:
        with self._life:
            if self._silent_mode:
                return
            now = time.time()
            self._respawn_attempts = [t for t in self._respawn_attempts
                                      if now - t < _RESPAWN_WINDOW_SECS]
            self._respawn_attempts.append(now)
            if len(self._respawn_attempts) > _RESPAWN_BUDGET:
                logger.error("[overlay_mgr] respawn budget exhausted (%d in %.0fs) "
                             "— going silent", _RESPAWN_BUDGET, _RESPAWN_WINDOW_SECS)
                self._silent_mode = True
                self._stop_child()
                return
            logger.warning("[overlay_mgr] respawning overlay (attempt %d)",
                           len(self._respawn_attempts))
            self._stop_child()
            self.start()

    # ─── Queue ───────────────────────────────────────────────────────────────

    def _enqueue_locked(self, kind: "str | None", line: str, *,
                        replay: bool = False) -> None:
        """Call with `_cond` held. A replay line is never refused: the replay
        is bounded by what is on screen, and refusing it would restart a
        child for having just asked to be caught up."""
        q = self._queue
        if replay:
            q.append((kind or "", line))
            self._cond.notify_all()
            return
        if kind in DROPPABLE and len(q) >= self._status_high_water:
            self._note_drop_locked()
            return
        if len(q) >= self._capacity:
            kept = [item for item in q if item[0] not in DROPPABLE]
            self._dropped += len(q) - len(kept)
            q.clear()
            q.extend(kept)
        if len(q) >= self._capacity:
            # Full of events that may not be dropped: the child is not
            # reading. Restart it; the replay after `ready` restores the
            # lock and the cards from `ui_bus`, which never lost them.
            logger.warning("[overlay_mgr] overlay stopped reading its pipe "
                           "— restarting it")
            q.clear()
            self._ready = False
            self._report_dead_locked(self._gen)
            return
        q.append((kind or "", line))
        self._cond.notify_all()

    def _note_drop_locked(self) -> None:
        self._dropped += 1
        now = time.time()
        if now - self._last_drop_log > _DROP_LOG_INTERVAL_SECS:
            logger.warning("[overlay_mgr] overlay pipe backed up — dropped "
                           "%d status event(s)", self._dropped)
            self._last_drop_log = now
            self._dropped = 0

    # ─── Child threads ───────────────────────────────────────────────────────

    def _write_loop(self, proc: subprocess.Popen, gen: int) -> None:
        stdin = proc.stdin
        while True:
            with self._cond:
                while gen == self._gen and not self._queue:
                    self._cond.wait()
                if gen != self._gen:
                    return
                _, line = self._queue.popleft()
            try:
                stdin.write(line)
                stdin.flush()
            except (OSError, ValueError):
                with self._cond:
                    self._report_dead_locked(gen)
                return

    def _read_loop(self, proc: subprocess.Popen, gen: int) -> None:
        try:
            for line in proc.stdout:
                result = parse_event(line)
                if not result.ok:
                    # `error` never quotes the line (ipc.py's rule).
                    logger.warning("[overlay_mgr] bad line from overlay: %s",
                                   result.error)
                    continue
                event = result.event
                kind = event["type"]
                if kind not in FROM_OVERLAY:
                    logger.warning("[overlay_mgr] overlay sent a %s, which "
                                   "only goes the other way", kind)
                    continue
                if kind == "ready":
                    self._on_ready(gen)
                handler = self._handler
                if handler is not None:
                    try:
                        handler(event)
                    except Exception as e:
                        logger.warning("[overlay_mgr] handler raised %s on %s",
                                       type(e).__name__, kind)
        except (OSError, ValueError):
            pass  # pipe closed under us
        with self._cond:
            self._report_dead_locked(gen)

    def _on_ready(self, gen: int) -> None:
        # Snapshot and queue under `_cond`: a bus event that changes the
        # snapshot is delivered through `send`, which waits for `_cond`, so it
        # lands after the replay rather than before it.
        with self._cond:
            if gen != self._gen:
                return
            self._ready = True
            replay: list[dict] = []
            if self._last_status is not None:
                replay.append(self._last_status)
            replay.extend(ui_bus.replay())
            for event in replay:
                try:
                    self._enqueue_locked(event.get("type"), encode(event),
                                         replay=True)
                except (TypeError, ValueError) as e:
                    logger.warning("[overlay_mgr] cannot encode %s: %s",
                                   event.get("type"), type(e).__name__)

    def _report_dead_locked(self, gen: int) -> None:
        """Call with `_cond` held. Respawns once per child, off this thread
        (respawn joins the child's threads, which may include this one)."""
        if gen != self._gen or self._dead_gen == gen or self._proc is None:
            return
        self._dead_gen = gen
        threading.Thread(target=self._respawn_if_current, args=(gen,),
                         daemon=True, name="overlay-respawn").start()

    def _respawn_if_current(self, gen: int) -> None:
        with self._life:
            if gen != self._gen or self._proc is None:
                return  # stopped or already replaced meanwhile
            self.respawn()

    def _stop_child(self) -> None:
        """Call with `_life` held."""
        proc = self._proc
        if proc is None:
            return
        # Ask nicely, through the writer, which owns the pipe.
        with self._cond:
            self._queue.clear()
            self._queue.append(("cmd", encode({"type": "cmd", "cmd": "quit"})))
            self._cond.notify_all()
        try:
            proc.wait(timeout=_STOP_GRACE_SECS)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        with self._cond:
            self._gen += 1            # retire this child's threads
            self._proc = None
            self._ready = False
            self._queue.clear()
            self._cond.notify_all()
        current = threading.current_thread()
        for t in self._threads:
            if t is not current:
                t.join(timeout=_JOIN_SECS)
        self._threads = []
        for pipe in (proc.stdin, proc.stdout):
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass
        logger.info("[overlay_mgr] stopped")

    # ─── Expired confirmation cards ──────────────────────────────────────────

    def _start_sweeper(self) -> None:
        if self._sweeper is not None and self._sweeper.is_alive():
            return
        self._sweep_stop.clear()
        self._sweeper = threading.Thread(target=self._sweep_loop, daemon=True,
                                         name="overlay-card-sweeper")
        self._sweeper.start()

    def _stop_sweeper(self) -> None:
        self._sweep_stop.set()
        sweeper = self._sweeper
        if sweeper is not None and sweeper is not threading.current_thread():
            sweeper.join(timeout=_JOIN_SECS)
        self._sweeper = None

    def _sweep_loop(self) -> None:
        while not self._sweep_stop.wait(self._sweep_interval):
            try:
                from assistant.pending import pending_registry
                pending_registry.close_expired_cards()
            except Exception as e:
                logger.warning("[overlay_mgr] card sweep raised %s",
                               type(e).__name__)


overlay_manager = OverlayManager()
