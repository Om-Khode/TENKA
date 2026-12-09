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

logger = logging.getLogger("event_bus.media_control")

_PLAYING = 4  # Windows.Media.Control.GlobalSystemMediaTransportControlsSessionPlaybackStatus

# App ids this module paused and has not yet resumed.
_paused: set[str] = set()

VERBS = frozenset({"pause", "resume"})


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
