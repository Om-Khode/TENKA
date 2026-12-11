"""shared_folders.py — The folders sandboxed scripts may read.

Read-only, and only for runs that carry the files capability. Files are granted
one at a time: granting a whole folder would also change a file that lives
somewhere else and is merely hard-linked into it.
"""

import json
import logging
import os
import stat
from pathlib import Path

from . import win_acl

logger = logging.getLogger("code_executor")

_SCHEMA_VERSION = 1


def _record_file() -> Path:
    from .. import config
    return config.SANDBOX_DIR / "sandbox" / "shared.json"


def _within(path: Path, folder: Path) -> bool:
    """True if `path` is `folder` or lies inside it."""
    inner = os.path.normcase(str(path))
    outer = os.path.normcase(str(folder)).rstrip(os.sep)
    return inner.rstrip(os.sep) == outer or inner.startswith(outer + os.sep)


def refusal_reason(folder: Path) -> str | None:
    """Why `folder` may never be shared, or None if it may."""
    from .. import config
    try:
        resolved = Path(folder).resolve()
        if not resolved.is_dir():
            return "it isn't a folder that exists"
    except OSError:
        return "it can't be read"
    if resolved == Path(resolved.anchor):
        return "it is a whole drive"
    if _within(Path.home().resolve(), resolved):
        return "it holds your whole user folder"
    source = Path(__file__).resolve().parents[2]
    for protected in (config.SANDBOX_DIR.resolve(), source):
        if _within(resolved, protected) or _within(protected, resolved):
            return "it holds TENKA's own files"
    return None


# ─── Granting ────────────────────────────────────────────────────────────────

def _walk(folder: Path):
    """Everything under `folder` as (path, is_dir, stat), never through a link."""
    pending = [str(folder)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                paths = [entry.path for entry in entries]
        except OSError:
            continue
        for path in paths:
            try:
                info = os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            # Junctions, symbolic links and cloud placeholders lead elsewhere.
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir:
                pending.append(path)
            yield Path(path), is_dir, info


def _share(folder: Path, sid: str) -> None:
    failed = 0

    def grant(path: Path, inherit: str) -> None:
        nonlocal failed
        try:
            win_acl.grant(path, sid, "read", inherit)
        except OSError:
            failed += 1

    # Folders pass the permission to folders only; each file gets its own.
    grant(folder, "folders")
    for path, is_dir, info in _walk(folder):
        if not is_dir and info.st_nlink > 1:
            continue
        grant(path, "folders" if is_dir else "none")
    if failed:
        logger.warning(f"[CODE] {failed} item(s) in '{folder}' could not be shared")


def _unshare(folder: Path, sid: str) -> bool:
    """Take the permission away again. False if some of it could not be."""
    if not folder.is_dir():
        return False
    complete = True
    # The folder first: that also removes what subfolders inherited from it.
    for path in (folder, *(found for found, _, _ in _walk(folder))):
        try:
            if win_acl.has_access(path, sid, "read"):
                win_acl.revoke(path, sid)
        except OSError:
            complete = False
    return complete


# ─── What was shared last time ───────────────────────────────────────────────

def _load_record() -> list[Path]:
    try:
        record = json.loads(_record_file().read_text(encoding="utf-8"))
        if record["schema_version"] != _SCHEMA_VERSION:
            raise ValueError("unknown version")
        return [Path(f) for f in record["folders"]]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning(f"[CODE] Could not read the shared-folder record: {e}")
        return []


def _save_record(folders: list[Path]) -> None:
    path = _record_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": _SCHEMA_VERSION,
                                "folders": [str(f) for f in folders]}), encoding="utf-8")


def refresh() -> list[Path]:
    """Share what is configured, unshare what no longer is.

    Returns the folders scripts can read now.
    """
    from .. import config
    sid = win_acl.capability_sid(win_acl.CAP_FILES)
    wanted: dict[str, Path] = {}
    for entry in config.CODE_SHARED_FOLDERS:
        folder = Path(entry).expanduser()
        reason = refusal_reason(folder)
        if reason:
            logger.warning(f"[CODE] Not sharing '{folder}': {reason}")
            continue
        resolved = folder.resolve()
        wanted[os.path.normcase(str(resolved))] = resolved

    # Anything that cannot be unshared now stays on record for next time.
    still_to_undo = [
        old for old in _load_record()
        if os.path.normcase(str(old)) not in wanted and not _unshare(old, sid)
    ]
    usable = list(wanted.values())
    # Recorded before granting, so an interrupted grant can still be undone.
    _save_record(still_to_undo + usable)
    for folder in usable:
        _share(folder, sid)
    return usable
