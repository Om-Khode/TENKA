"""media_control.py — pause and resume media through Windows media sessions.

A monitor action, not an intent: `event_bus._fire_action` calls `apply()` for an
action of type `media_control`. It talks to the system media transport controls
(SMTC) directly, so it needs no model, no code executor, no browser, and never
takes window focus -- which matters because a window an action opens is itself
a focus change that other monitors react to.

The payload is `"<verb> [app]"`:

    pause            pause everything that is playing
    pause firefox    pause only sessions whose app id contains "firefox"
    resume [app]     resume only sessions *this module paused*

**Resume is not "play".** It restarts only what `pause` stopped. A resume that
played whatever session happened to be current would start music nobody was
listening to, which is the opposite of putting things back.

The app filter is a case-insensitive substring of the session's app id **or of
its display name** -- data from the monitor definition, never a name in this
file. The display name matters because an app id is often opaque (a browser's is
a hash), so "firefox" appears nowhere in it; Windows maps id to name in the
Start apps list, which is read at runtime and cached.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger("event_bus.media_control")

_PLAYING = 4  # Windows.Media.Control.GlobalSystemMediaTransportControlsSessionPlaybackStatus

# App ids this module paused and has not yet resumed.
_paused: set[str] = set()

VERBS = frozenset({"pause", "resume"})

# What a person can ask for, as opposed to what a monitor installs. `play` is
# not `resume`: it acts on the current session whether or not this module ever
# paused it, because the person who says "play" is the one who paused it.
TRANSPORT_VERBS = frozenset({"pause", "play", "toggle", "stop", "next", "previous"})


# app id (lower-cased) -> display name (lower-cased). Filled on first need.
_names: dict[str, str] = {}


def _read_start_apps() -> dict[str, str]:
    """Windows' own id->name table. No window: a console flashing up is a focus
    change, which other monitors would react to."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "Get-StartApps | ConvertTo-Json -Compress"],
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    rows = json.loads(out) if out else []
    if isinstance(rows, dict):
        rows = [rows]
    return {str(r["AppID"]).lower(): str(r["Name"]).lower()
            for r in rows if r.get("AppID") and r.get("Name")}


async def _app_names() -> dict[str, str]:
    if not _names:
        try:
            _names.update(await asyncio.to_thread(_read_start_apps))
        except Exception as e:
            # Not cached: the next action tries again. Matching degrades to the
            # raw id, which is what it did before the table existed.
            logger.debug("[media-control] Start apps unreadable: %s", e)
    return _names


def _display_name(app_id: str, names: dict[str, str]) -> str:
    key = app_id.lower()
    return names.get(key) or names.get(key.split(";")[0], "")


def parse(command: str) -> "tuple[str, str]":
    """`("pause", "firefox")` from "pause firefox"; verb is "" when unrecognised."""
    verb, _, app = (command or "").strip().partition(" ")
    verb = verb.lower()
    return (verb if verb in VERBS else ""), app.strip().lower()


async def _winrt_sessions() -> list:
    from winsdk.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    )
    manager = await SessionManager.request_async()
    return list(manager.get_sessions())


async def apply(command: str, sessions_provider=None, names_provider=None) -> str:
    """Do what `command` says and report what actually happened.

    `sessions_provider` and `names_provider` are seams for tests; production
    reads the real sessions and the Start apps list.
    The reply counts only calls Windows reported as successful -- "nothing was
    playing" is a true answer and is returned as one.
    """
    verb, app = parse(command)
    if not verb:
        return f"media_control: unknown command {command!r} (use 'pause [app]' or 'resume [app]')"

    try:
        sessions = await (sessions_provider or _winrt_sessions)()
    except Exception as e:
        logger.warning("[media-control] could not read media sessions: %s", e)
        return f"could not read media sessions: {type(e).__name__}"

    # Only needed when there is a filter to match.
    names = await (names_provider or _app_names)() if app else {}
    done = 0
    seen: list[str] = []
    for session in sessions:
        app_id = session.source_app_user_model_id or ""
        try:
            seen.append(f"{app_id or '?'}={int(session.get_playback_info().playback_status)}")
        except Exception:
            seen.append(f"{app_id or '?'}=?")
        if app and app not in app_id.lower() \
                and app not in _display_name(app_id, names):
            continue
        try:
            if verb == "pause":
                info = session.get_playback_info()
                if info is None or int(info.playback_status) != _PLAYING:
                    continue
                if await session.try_pause_async():
                    _paused.add(app_id)
                    done += 1
            else:
                if app_id not in _paused:
                    continue
                if await session.try_play_async():
                    _paused.discard(app_id)
                    done += 1
        except Exception as e:
            logger.debug("[media-control] %s failed for %s: %s", verb, app_id, e)

    word = "paused" if verb == "pause" else "resumed"
    if done == 0:
        reason = "nothing was playing" if verb == "pause" else "nothing of mine was paused"
        result = f"{verb}: {reason}" + (f" for {app!r}" if app else "")
    else:
        result = f"{word} {done} media session{'s' if done != 1 else ''}"
    # Every session Windows reported and its status (4 = playing), so a filter
    # that matches nothing can be told apart from nothing playing.
    logger.info("[media-control] %s | sessions: %s", result, ", ".join(seen) or "none")
    return result


# ─── Transport: a person's command, one session at a time ────────────────────

@dataclass(frozen=True)
class TransportResult:
    """`blind` is true only when Windows reported **no sessions at all** -- a
    player that registers none. The caller falls back to its old route then,
    because "nothing was playing" would be a claim this module cannot make."""
    reply: str
    blind: bool = False


_CALL = {
    "pause": "try_pause_async", "play": "try_play_async", "stop": "try_stop_async",
    "next": "try_skip_next_async", "previous": "try_skip_previous_async",
    "toggle": "try_toggle_play_pause_async",
}
# The player's own statement of what it supports, checked before calling.
_CONTROL = {
    "play": "is_play_enabled", "stop": "is_stop_enabled", "next": "is_next_enabled",
    "previous": "is_previous_enabled", "toggle": "is_play_pause_toggle_enabled",
}
# Spoken as written: plain sentences, built from what Windows reported.
_DONE = {
    "play": "Playing.", "toggle": "Toggled.", "stop": "Stopped.",
    "next": "Skipped to the next track.", "previous": "Went back to the previous track.",
}
_CANT = {
    "play": "play", "toggle": "pause or resume", "stop": "stop",
    "next": "skip to the next track", "previous": "go back to the previous track",
}


# "previous" restarts a track that has played for a few seconds, on players that
# behave that way, and a second press inside that window is not humanly possible
# by voice. So it is done by observation: call once, watch the title, and call
# once more only if the title did not change. A slow title is polled for, because
# calling again on a lag would skip two tracks.
_SETTLE_SECS = 0.3
_POLLS = 4


async def _title(session) -> str:
    try:
        props = await session.try_get_media_properties_async()
        return (props.title or "").strip()
    except Exception:
        return ""


async def _title_changed(session, before: str) -> bool:
    for _ in range(_POLLS):
        await asyncio.sleep(_SETTLE_SECS)
        now = await _title(session)
        if now and now != before:
            return True
    return False


async def _go_back(session) -> "tuple[bool, str]":
    """`previous` with the restart case handled. Returns (accepted, reply)."""
    before = await _title(session)
    if not await session.try_skip_previous_async():
        return False, f"That player wouldn't {_CANT['previous']}."
    if not before or await _title_changed(session, before):
        return True, _DONE["previous"]          # unreadable title: one call, as asked
    logger.info("[media-control] previous: title unchanged, calling once more")
    try:
        again = await session.try_skip_previous_async()
    except Exception as e:
        logger.debug("[media-control] second previous failed: %s", e)
        again = False
    if again and await _title_changed(session, before):
        return True, _DONE["previous"]
    return True, "Restarted the current track."


_SEEK_SLACK = 5.0          # a reported position may overshoot the end by this much
_TICKS = 10_000_000        # Windows counts playback position in 100 ns


# A browser reports no position at all for a while after being moved, so where it
# was sent is remembered, per player: app id -> (title, position, end, when).
_REMEMBER_SECS = 600.0
_last_seek: "dict[str, tuple[str, float, float, datetime]]" = {}


async def _where(session, info, line, now) -> "tuple[float, float, float] | None":
    """(position, start, end) in seconds, or None where it cannot be known."""
    playing = _status(session) == _PLAYING
    rate = info.playback_rate or 1.0
    end = (line.max_seek_time or line.end_time).total_seconds()
    if end > 0:
        position = line.position.total_seconds()
        if playing:
            position += max(0.0, (now - line.last_updated_time).total_seconds()) * rate
        if position > end + _SEEK_SLACK:
            return None
        return position, line.min_seek_time.total_seconds(), end
    remembered = _last_seek.get(session.source_app_user_model_id or "")
    if not remembered:
        return None
    title, position, end, when = remembered
    if (now - when).total_seconds() > _REMEMBER_SECS or await _title(session) != title:
        return None
    # A paused player has only played up to the moment it last reported.
    until = now if playing else max(when, line.last_updated_time)
    position += max(0.0, (until - when).total_seconds()) * rate
    return min(position, end), 0.0, end


async def seek(seconds: int, *, sessions_provider=None, current_provider=None,
               now=None) -> TransportResult:
    """Move what is playing by `seconds`, negative for back.

    Windows gives the position as of when the player last said it, so a playing
    one is carried forward to now. Where that cannot be right, nothing moves."""
    try:
        sessions = await (sessions_provider or _winrt_sessions)()
        if not sessions:
            return TransportResult("no media sessions", blind=True)
        current = await current_provider() if current_provider else await _winrt_current()
        target = _pick(sessions, sessions, current, "")
    except Exception as e:
        logger.warning("[media-control] seek could not read media sessions: %s", e)
        return TransportResult("could not read media sessions", blind=True)
    try:
        info = target.get_playback_info()
        if not info.controls.is_playback_position_enabled:
            return TransportResult("That player can't skip around.")
        line = target.get_timeline_properties()
        now = now or datetime.now(timezone.utc)
        logger.info("[media-control] seek: reported %.0f of %.0f, %.0fs ago, status %s",
                    line.position.total_seconds(), line.end_time.total_seconds(),
                    (now - line.last_updated_time).total_seconds(), _status(target))
        found = await _where(target, info, line, now)
        if found is None:
            return TransportResult("I can't tell where that is up to, so I didn't move it.")
        position, start, end = found
        goal = min(max(position + seconds, start), end)
        moved = await target.try_change_playback_position_async(int(goal * _TICKS))
        if moved:
            _last_seek[target.source_app_user_model_id or ""] = (
                await _title(target), goal, end, now)
    except Exception as e:
        logger.warning("[media-control] seek failed: %s", e)
        moved = False
    if not moved:
        return TransportResult("That player wouldn't move.")
    logger.info("[media-control] seek %+ds: %.0f -> %.0f", seconds, position, goal)
    if position + seconds > end:
        return TransportResult("Skipped to the end.")
    if position + seconds < start:
        return TransportResult("Rewound to the start.")
    amount = f"{abs(seconds)} second{'' if abs(seconds) == 1 else 's'}"
    return TransportResult(f"{'Rewound' if seconds < 0 else 'Skipped ahead'} {amount}.")


async def _winrt_current():
    from winsdk.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    )
    manager = await SessionManager.request_async()
    return manager.get_current_session()


def _status(session) -> "int | None":
    try:
        return int(session.get_playback_info().playback_status)
    except Exception:
        return None


def _offers(session, verb: str) -> bool:
    """False only when the player says it cannot. A session that will not say is
    given the benefit of the doubt: the call itself reports failure."""
    try:
        return bool(getattr(session.get_playback_info().controls, _CONTROL[verb]))
    except Exception:
        return True


def _pick(candidates: list, sessions: list, current, app: str):
    """The one session a single-target verb acts on. Never more than one."""
    if app:
        playing = [s for s in candidates if _status(s) == _PLAYING]
        return (playing or candidates or [None])[0]
    if current is not None:
        return current
    playing = [s for s in sessions if _status(s) == _PLAYING]
    return (playing or sessions)[0]


async def _pause_one(session) -> str:
    try:
        if _status(session) != _PLAYING:
            return "Nothing was playing."
        if await session.try_pause_async():
            return "Paused."
    except Exception as e:
        logger.debug("[media-control] pause failed: %s", e)
    return "That player wouldn't pause."


async def transport(verb: str, app: str = "", *, sessions_provider=None,
                    names_provider=None, current_provider=None) -> TransportResult:
    """`_transport`, with any failure reported as blind so the caller falls back
    to the old route instead of the turn raising."""
    try:
        return await _transport(verb, app, sessions_provider=sessions_provider,
                                names_provider=names_provider,
                                current_provider=current_provider)
    except Exception as e:
        logger.warning("[media-control] transport failed: %s", e)
        return TransportResult(f"could not control media: {type(e).__name__}", blind=True)


async def _transport(verb: str, app: str = "", *, sessions_provider=None,
                     names_provider=None, current_provider=None) -> TransportResult:
    """Run one transport command and report what Windows said happened.

    `pause` stops every matching session that is playing. Every other verb acts
    on exactly one: Windows' current session, or -- when an app is named -- the
    matching one that is playing. The reply is built from what the calls
    returned and is never rewritten by a model. The seams are for tests."""
    verb, app = (verb or "").strip().lower(), (app or "").strip().lower()
    if verb not in TRANSPORT_VERBS:
        return TransportResult(f"media_control: unknown command {verb!r}")
    try:
        sessions = await (sessions_provider or _winrt_sessions)()
    except Exception as e:
        logger.warning("[media-control] could not read media sessions: %s", e)
        return TransportResult(f"could not read media sessions: {type(e).__name__}", blind=True)
    if not sessions:
        logger.info("[media-control] %s: Windows reports no media sessions; "
                    "falling back to the existing route", verb)
        return TransportResult("no media sessions", blind=True)

    names = await (names_provider or _app_names)() if app else {}
    candidates = [s for s in sessions
                  if not app or app in (s.source_app_user_model_id or "").lower()
                  or app in _display_name(s.source_app_user_model_id or "", names)]
    where = f" for {app!r}" if app else ""
    no_player = (f"I can't find a {app} player. "
                 "In a browser, drop the name and just say the command.")

    if verb == "pause":
        done = attempted = 0
        for s in candidates:
            if _status(s) != _PLAYING:
                continue
            attempted += 1
            try:
                done += 1 if await s.try_pause_async() else 0
            except Exception as e:
                logger.debug("[media-control] pause failed: %s", e)
        if done:
            reply = "Paused." if done == 1 else f"Paused {done} players."
        elif attempted:
            reply = "That player wouldn't pause."      # it was playing; it said no
        elif app and not candidates:
            reply = no_player
        else:
            reply = f"Nothing was playing{' in ' + app if app else ''}."
    else:
        current = await current_provider() if current_provider else await _winrt_current()
        target = _pick(candidates, sessions, current, app)
        if target is None:
            reply = no_player
        elif verb == "play" and _status(target) == _PLAYING:
            reply = "It's already playing."
        elif not _offers(target, verb):
            if verb == "stop":
                reply = await _pause_one(target)       # what "stop the video" means in practice
            else:
                reply = f"That player can't {_CANT[verb]}."
        else:
            try:
                if verb == "previous":
                    ok, reply = await _go_back(target)
                else:
                    ok = await getattr(target, _CALL[verb])()
                    reply = _DONE[verb] if ok else f"That player wouldn't {_CANT[verb]}."
            except Exception as e:
                logger.debug("[media-control] %s failed: %s", verb, e)
                reply = f"That player wouldn't {_CANT[verb]}."
    logger.info("[media-control] transport %s%s | %s", verb, where, reply)
    return TransportResult(reply)
