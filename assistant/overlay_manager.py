# assistant/overlay_manager.py
"""overlay subprocess lifecycle and its two-way pipe.

Spawns `python -m assistant.io.overlay` and talks to it in protocol v3
(`io/overlay/ipc.py`): JSON lines to its stdin, JSON lines back on its stdout.
Its stderr is inherited, so the child's own logs land beside ours.

- **`send` never blocks.** It queues; one writer thread per child owns the
  pipe. `select` cannot probe a pipe on Windows, so a thread is the only way
  to be sure a child that stops reading cannot stall a handler. The queue is
  bounded. Under pressure, queued status lines are replaced by the newest
  (so the last status sent is the last written) and reply pieces are dropped
  (the final reply carries the whole text); nothing else is dropped one by
  one. If the queue fills with events that may not be dropped, the child is
  not reading at all -- it is restarted, and the replay below restores what
  it was showing.
- **Nothing is written until the child says `ready`.** Then it is sent the
  last status, the lock state and every open card (`ui_bus.replay()`), then
  the words (`reply`, `user_said`, `notice`) published while it was not
  ready -- a small bounded buffer, never a secret -- and only then the live
  stream. A respawned notch shows what the dead one showed. A repeated
  `ready` from a child already caught up is ignored.
- **A reader thread** turns the child's lines into calls to the handler set
  with `set_handler`; a line longer than `_MAX_LINE` is discarded unread.
  EOF on its stdout means the child is gone: it is respawned within a budget
  (3 in 60s), after which the manager goes silent and TENKA keeps running
  without it. A child that exits with `EXIT_UNAVAILABLE` (the notch cannot
  start on this machine) is not respawned at all. A restart for not reading has its own budget of the same size,
  so a slow notch cannot spend the crash budget, nor restart forever.
- **`set_on_gone`** is told each time a child is gone (died, stopped or
  replaced), so what it started -- a recording -- can be undone.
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

from assistant.io.overlay.ipc import (EXIT_UNAVAILABLE, FROM_OVERLAY, droppable,
                                      encode, parse_event)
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
_EARLY_MAX = 32              # words kept for a child that is not ready yet
_MAX_LINE = 1 << 20          # longest line accepted from the child (chars)

# Published while no child is ready, these are kept and sent after the
# replay. Words only: the cards and the lock are in the replay already, and
# a secret is never held anywhere but `ui_bus`.
_EARLY_TYPES = frozenset({"reply", "user_said", "notice"})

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
        self._wedge_attempts: list[float] = []
        self._silent_mode = False

        # Lifecycle (start/stop/respawn) under one re-entrant lock; the queue
        # and per-child flags under a condition the writer waits on.
        self._life = threading.RLock()
        self._cond = threading.Condition()
        # (droppable, type, line), oldest first.
        self._queue: collections.deque[tuple[bool, str, str]] = collections.deque()
        self._early: collections.deque[str] = collections.deque(maxlen=_EARLY_MAX)
        self._gen = 0                 # bumps per child; stale threads compare
        self._ready = False
        self._announced = False       # the console was told the notch is up
        self._dead_gen = -1           # the child already reported dead
        self._last_status: dict | None = None
        self._dropped = 0
        self._last_drop_log = 0.0
        self._writer_t: threading.Thread | None = None
        self._reader_t: threading.Thread | None = None

        self._handler: Callable[[dict], None] | None = None
        self._on_gone: Callable[[], None] | None = None
        self._wired = False
        self._atexit_registered = False
        self._sweep_stop = threading.Event()
        self._sweeper: threading.Thread | None = None

    # ─── Public API ──────────────────────────────────────────────────────────

    def set_handler(self, handler: "Callable[[dict], None] | None") -> None:
        """Called, on the reader thread, with each valid message the child
        sends (including `ready`, after the replay has been queued)."""
        self._handler = handler

    def set_on_gone(self, callback: "Callable[[], None] | None") -> None:
        """Called whenever a child is gone -- it died, was stopped, or is
        being replaced -- so whatever it had started can be undone. May run
        on any thread; must not block."""
        self._on_gone = callback

    def _notify_gone(self) -> None:
        callback = self._on_gone
        if callback is None:
            return
        try:
            callback()
        except Exception as e:
            logger.warning("[overlay_mgr] on_gone raised %s", type(e).__name__)

    def is_ready(self) -> bool:
        """A child is running and has said `ready`."""
        with self._cond:
            return self._proc is not None and self._ready

    def send(self, event: dict) -> None:
        """Queue `event` for the child. Never blocks, never raises."""
        kind = event.get("type")
        try:
            line = encode(event)
        except (TypeError, ValueError) as e:
            logger.warning("[overlay_mgr] cannot encode %s: %s",
                           kind, type(e).__name__)
            return
        drop = droppable(event)
        with self._cond:
            if kind == "status":
                self._last_status = dict(event)
            if self._proc is None or not self._ready:
                # The replay on `ready` carries the state forward; words are
                # kept for it, unless nobody will ever be shown them.
                if (kind in _EARLY_TYPES and not drop and self._wired
                        and not self._silent_mode):
                    self._early.append(line)
                return
            self._enqueue_locked(kind or "", drop, line)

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
            self._writer_t = threading.Thread(
                target=self._write_loop, args=(proc, gen), daemon=True,
                name="overlay-writer")
            self._reader_t = threading.Thread(
                target=self._read_loop, args=(proc, gen), daemon=True,
                name="overlay-reader")
            self._writer_t.start()
            self._reader_t.start()
            if not self._wired:
                status.attach_ipc(self.send)
                ui_bus.subscribe(self.send)
                # Private cards are shown only while a child is up and ready;
                # with the notch off or gone silent nothing is installed and
                # `ui_bus.can_show_private()` says False.
                ui_bus.set_viewer(self.is_ready)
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
            with self._cond:
                self._early.clear()
            self._stop_sweeper()

    def respawn(self, *, wedged: bool = False) -> None:
        """Replace the child. `wedged`: it is alive but not reading, which
        is counted apart from crashes -- each budget is 3 in 60s."""
        with self._life:
            if self._silent_mode:
                return
            now = time.time()
            attempts = [t for t in (self._wedge_attempts if wedged
                                    else self._respawn_attempts)
                        if now - t < _RESPAWN_WINDOW_SECS]
            attempts.append(now)
            if wedged:
                self._wedge_attempts = attempts
            else:
                self._respawn_attempts = attempts
            if len(attempts) > _RESPAWN_BUDGET:
                logger.error("[overlay_mgr] %s budget exhausted (%d in %.0fs) "
                             "— the notch stays off; TENKA keeps running "
                             "without it until restarted",
                             "restart" if wedged else "respawn",
                             _RESPAWN_BUDGET, _RESPAWN_WINDOW_SECS)
                self._silent_mode = True
                with self._cond:
                    self._early.clear()
                self._stop_child()
                return
            logger.warning("[overlay_mgr] %s overlay (attempt %d)",
                           "restarting a stalled" if wedged else "respawning",
                           len(attempts))
            self._stop_child()
            self.start()

    # ─── Queue ───────────────────────────────────────────────────────────────

    def _enqueue_locked(self, kind: str, drop: bool, line: str, *,
                        replay: bool = False) -> None:
        """Call with `_cond` held. `drop`: the event may be dropped under
        pressure (`ipc.droppable`).

        A replay line is never refused: the replay is bounded by what is on
        screen, and refusing it would restart a child for having just asked
        to be caught up."""
        q = self._queue
        if replay:
            q.append((drop, kind, line))
            self._cond.notify_all()
            return
        if len(q) >= self._status_high_water:
            if kind == "status":
                # Coalesce: the newest status replaces every queued one, so
                # the last status sent is the last one written.
                self._discard_locked(lambda item: item[1] == "status")
            elif drop:
                self._note_drop_locked(1)   # a reply piece; the final follows
                return
        if len(q) >= self._capacity:
            # Make room from what may be dropped, keeping the newest status
            # (unless this is a newer one).
            last_status = None
            if kind != "status":
                for item in reversed(q):
                    if item[1] == "status":
                        last_status = item
                        break
            self._discard_locked(lambda item: item[0] and item is not last_status)
        if len(q) >= self._capacity:
            # Full of events that may not be dropped: the child is not
            # reading. Restart it; the replay after `ready` restores the
            # lock and the cards from `ui_bus`, which never lost them, and
            # the words queued here go to the early buffer for after it.
            logger.warning("[overlay_mgr] overlay stopped reading its pipe "
                           "— restarting it")
            for was_droppable, k, queued in q:
                if k in _EARLY_TYPES and not was_droppable:
                    self._early.append(queued)
            if kind in _EARLY_TYPES and not drop:
                self._early.append(line)
            q.clear()
            self._ready = False
            self._report_dead_locked(self._gen, wedged=True)
            return
        q.append((drop, kind, line))
        self._cond.notify_all()

    def _discard_locked(self, doomed) -> None:
        q = self._queue
        kept = [item for item in q if not doomed(item)]
        if len(kept) != len(q):
            self._note_drop_locked(len(q) - len(kept))
            q.clear()
            q.extend(kept)

    def _note_drop_locked(self, n: int) -> None:
        self._dropped += n
        now = time.time()
        if now - self._last_drop_log > _DROP_LOG_INTERVAL_SECS:
            logger.warning("[overlay_mgr] overlay pipe backed up — dropped "
                           "%d status or reply-piece event(s)", self._dropped)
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
                _, _, line = self._queue.popleft()
            try:
                stdin.write(line)
                stdin.flush()
            except (OSError, ValueError):
                with self._cond:
                    self._report_dead_locked(gen)
                return

    def _read_loop(self, proc: subprocess.Popen, gen: int) -> None:
        stdout = proc.stdout
        try:
            while True:
                line = stdout.readline(_MAX_LINE + 1)
                if not line:
                    break
                if len(line) > _MAX_LINE and not line.endswith("\n"):
                    # Overlong: discard the rest of it unread into memory.
                    while line and not line.endswith("\n"):
                        line = stdout.readline(_MAX_LINE + 1)
                    logger.warning("[overlay_mgr] overlong line from overlay "
                                   "discarded")
                    continue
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
                if kind == "ready" and not self._on_ready(gen):
                    continue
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
            # A child that died on its own is replaced, or the manager goes
            # silent; both pass through `_stop_child`, which reports it gone.
            self._report_dead_locked(gen)

    def _on_ready(self, gen: int) -> bool:
        """False for a `ready` to ignore: from a retired child, or repeated
        by one already caught up -- a second replay would show its cards
        and words twice."""
        # Snapshot and queue under `_cond`: a bus event that changes the
        # snapshot is delivered through `send`, which waits for `_cond`, so it
        # lands after the replay rather than before it.
        with self._cond:
            if gen != self._gen or self._ready:
                return False
            self._ready = True
            if not self._announced:
                # Said only once the notch itself is drawing, so the console
                # never claims a notch that failed to start.
                self._announced = True
                logger.info("[overlay_mgr] The notch is ready at the top of "
                            "the screen -- click it to type.")
            replay: list[dict] = []
            if self._last_status is not None:
                replay.append(self._last_status)
            replay.extend(ui_bus.replay())
            for event in replay:
                try:
                    self._enqueue_locked(event.get("type") or "",
                                         droppable(event), encode(event),
                                         replay=True)
                except (TypeError, ValueError) as e:
                    logger.warning("[overlay_mgr] cannot encode %s: %s",
                                   event.get("type"), type(e).__name__)
            # Then the words published while no child was ready.
            for line in self._early:
                self._enqueue_locked("early", False, line, replay=True)
            self._early.clear()
            return True

    def _report_dead_locked(self, gen: int, *, wedged: bool = False) -> None:
        """Call with `_cond` held. Respawns once per child, off this thread
        (respawn joins the child's threads, which may include this one)."""
        if gen != self._gen or self._dead_gen == gen or self._proc is None:
            return
        self._dead_gen = gen
        threading.Thread(target=self._respawn_if_current, args=(gen, wedged),
                         daemon=True, name="overlay-respawn").start()

    def _respawn_if_current(self, gen: int, wedged: bool) -> None:
        with self._life:
            if gen != self._gen or self._proc is None:
                return  # stopped or already replaced meanwhile
            if not wedged and self._exited_unavailable(self._proc):
                # The notch cannot start here (no Qt, the window would not
                # load); another child would fail the same way. The child
                # has said why on the console.
                logger.error("[overlay_mgr] the notch is unavailable — TENKA "
                             "keeps running without it")
                self._silent_mode = True
                with self._cond:
                    self._early.clear()
                self._stop_child()
                return
            self.respawn(wedged=wedged)

    @staticmethod
    def _exited_unavailable(proc: subprocess.Popen) -> bool:
        """The child exited saying it cannot start (`EXIT_UNAVAILABLE`).
        Its stdout has closed; give it a moment to finish exiting."""
        try:
            code = proc.wait(timeout=_STOP_GRACE_SECS)
        except subprocess.TimeoutExpired:
            return False
        return code == EXIT_UNAVAILABLE

    def _stop_child(self) -> None:
        """Call with `_life` held."""
        proc = self._proc
        if proc is None:
            return
        # Ask nicely, through the writer, which owns the pipe.
        with self._cond:
            self._queue.clear()
            self._queue.append((False, "cmd",
                                encode({"type": "cmd", "cmd": "quit"})))
            self._cond.notify_all()
        try:
            proc.wait(timeout=_STOP_GRACE_SECS)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=_JOIN_SECS)
                except subprocess.TimeoutExpired:
                    logger.error("[overlay_mgr] overlay pid=%s survived kill",
                                 proc.pid)
        with self._cond:
            self._gen += 1            # retire this child's threads
            self._proc = None
            self._ready = False
            self._queue.clear()
            self._cond.notify_all()
        # Every way a child ends passes here: stop, respawn after a crash or
        # a stall, and going silent.
        self._notify_gone()
        current = threading.current_thread()
        threads = ((self._writer_t, proc.stdin), (self._reader_t, proc.stdout))
        self._writer_t = self._reader_t = None
        for thread, pipe in threads:
            if thread is not None and thread is not current:
                thread.join(timeout=_JOIN_SECS)
            if thread is not None and thread.is_alive():
                # Still inside a read or write on this pipe: closing it from
                # here would wait on the stream's lock behind that call. The
                # child is gone, so the call ends; the thread closes nothing
                # and the pipe is reclaimed with it.
                continue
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
