"""
io/backup/orchestrator.py — Archive, encrypt, upload, and restore.

run_backup() builds an archive, encrypts it with the in-memory unlocked
key, uploads it via the configured provider, and applies a fixed-count
retention policy. run_restore() downloads, decrypts, and extracts a
backup into a holding folder; apply_pending_restore() swaps it into
SANDBOX_DIR at the next start. start()/stop() run a background scheduler
thread that checks periodically and calls run_backup() when a backup
is due (see _maybe_run_scheduled_backup()).
"""
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("backup.orchestrator")

# Directories under SANDBOX_DIR that are never archived, at any depth.
# Checked against every path part of every candidate file, so a nested
# copy (Sessions/captures/, memory/debug/) is skipped too.
_EXCLUDED_DIRS = {
    "credentials",     # OAuth tokens + API keys: machine-scoped secrets.
                       # Reconnecting a provider is cheap; putting live
                       # credentials inside a cloud-hosted archive is not.
    "captures",        # vision-loop screenshots — regenerable, large
    "debug",           # code_executor code dumps — dev artifacts only
    "debug_captures",  # vision debug frames — dev artifacts only
    "browser-cache",   # Playwright's bundled Chromium profile — pure cache
}

# Files SQLite keeps beside a database. A snapshot already contains what is in
# them, and a leftover one would be replayed over a restored database.
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

# A restore waiting for the next start, under SANDBOX_DIR. Never archived.
_PENDING_DIR = ".restore"
_PENDING_MARKER = "ready.json"   # written last: no marker, no restore
_PENDING_VERSION = 1

_RETENTION_COUNT = 3

_BACKUP_CHECK_SECONDS = 6 * 60 * 60   # check every 6 hours
_BACKUP_INTERVAL_HOURS = 24           # run at most once per 24h

_backup_thread: Optional[threading.Thread] = None
_backup_stop_event = threading.Event()

# In-memory only — the recovery phrase (and the key derived from it) is
# NEVER written to disk. This means scheduled backups only run in a
# process that has had the phrase entered at least once since it
# started; that's the direct, intended consequence of "never persisted".
_unlocked_key: bytes | None = None


def _backed_up_dirs() -> tuple[str, ...]:
    """Top-level SANDBOX_DIR directories a restore needs, by name.

    config.py owns constants for only three of these; the rest are
    created by their owning module, cited below. Anything not listed
    here is not backed up — _EXCLUDED_DIRS names the ones that is
    deliberate for. Add a line here when a new durable data directory
    appears; the alternative is silently losing it.
    """
    from ... import config
    return (
        "memory",                  # SQLite DB + FAISS index/ID-map (storage/db.py)
        config.MANIFESTS_DIR.name,
        config.NOTES_DIR.name,
        config.SESSIONS_DIR.name,
        "faces",                   # face embeddings (faces.py:19)
        "scripts",                 # saved generated scripts (code_executor/templates.py:17)
        "knowledge",               # per-service knowledge JSON (knowledge.py:69)
        "service_data",            # messaging session data (io/messaging_bridge.py:78)
    )


def _build_archive(dest_path: Path) -> None:
    """Tar up everything under SANDBOX_DIR a restore needs.

    Every SQLite database is snapshotted into a temp file first, rather
    than tarring the live .db file directly — WAL mode means the .db file
    alone can be mid-write, or missing recent rows. The directory list
    comes from _backed_up_dirs(); _EXCLUDED_DIRS prunes regenerable
    caches and machine-scoped secrets wherever they appear inside it.
    """
    from ... import config
    from ...storage.db import get_db, snapshot_file

    db = get_db()
    if db is None:
        raise RuntimeError("DB not initialized — cannot build backup archive.")

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        db_snapshot = Path(tmp) / "tenka.db"
        db.backup_to(db_snapshot)

        with tarfile.open(dest_path, "w") as tar:
            tar.add(db_snapshot, arcname="memory/tenka.db")

            for top_level in _backed_up_dirs():
                src_dir = config.SANDBOX_DIR / top_level
                if not src_dir.exists():
                    continue
                for item in src_dir.rglob("*"):
                    if item.is_dir():
                        continue
                    if item.name.endswith(tuple(".db" + s for s in _SIDECAR_SUFFIXES)):
                        continue
                    rel = item.relative_to(config.SANDBOX_DIR)
                    if any(part in _EXCLUDED_DIRS for part in rel.parts):
                        continue
                    if rel.as_posix() == "memory/tenka.db":
                        continue  # already snapshotted above
                    if item.suffix == ".db":
                        # Another program's database (a messaging login).
                        snapshot = Path(tmp) / "other.db"
                        snapshot.unlink(missing_ok=True)
                        try:
                            snapshot_file(item, snapshot)
                        except sqlite3.Error as exc:
                            logger.warning(f"[BACKUP] Left out {rel}, could not read it: {exc}")
                            continue
                        tar.add(snapshot, arcname=rel.as_posix())
                        continue
                    tar.add(item, arcname=str(rel))

    logger.info(f"[BACKUP] Archive built at {dest_path} ({dest_path.stat().st_size} bytes)")


def set_unlocked_key(key: bytes | None) -> None:
    """Cache the derived AES key in process memory for this session."""
    global _unlocked_key
    _unlocked_key = key


def get_unlocked_key() -> bytes | None:
    return _unlocked_key


def is_unlocked() -> bool:
    return _unlocked_key is not None


def _apply_retention(provider, keep: int = _RETENTION_COUNT) -> None:
    versions = provider.list_versions()  # newest first
    for stale_label in versions[keep:]:
        provider.delete(stale_label)


def run_backup(provider_name: str = "google_drive") -> None:
    """Build, encrypt, and upload one backup snapshot.

    Raises RuntimeError if no key is unlocked, or BackupProviderError /
    whatever the provider raises on upload failure. Callers (the
    scheduler loop, the manage_backup handler) decide how to report it.
    """
    from . import crypto, backup_provider_registry
    from ...storage.db import get_db
    from ...storage.repos.settings import SettingsRepo

    if not is_unlocked():
        raise RuntimeError("Backup key is not unlocked — provide the recovery phrase first.")

    provider = backup_provider_registry.require(provider_name)

    with tempfile.TemporaryDirectory() as tmp:
        archive_path = Path(tmp) / "tenka_backup.tar"
        _build_archive(archive_path)
        encrypted = crypto.encrypt(archive_path.read_bytes(), _unlocked_key)

    # Microsecond resolution: two backups in the same wall-clock second
    # (e.g. rapid manual retries, or a tight retention test loop) would
    # otherwise collide onto one label and silently overwrite each other.
    label = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")

    db = get_db()
    settings = SettingsRepo(db) if db is not None else None

    try:
        provider.upload(encrypted, label)
        _apply_retention(provider)
    except Exception:
        if settings is not None:
            settings.set("backup_last_backup_status", "failed", source="backup_run")
        raise

    if settings is not None:
        settings.set("backup_last_backup_at", datetime.now(timezone.utc).isoformat(), source="backup_run")
        settings.set("backup_last_backup_status", "success", source="backup_run")
        settings.set("backup_last_backup_size_bytes", len(encrypted), source="backup_run")

    logger.info(f"[BACKUP] Uploaded version '{label}' to {provider_name}")


def get_state() -> dict:
    """Read the current backup configuration and most recent run outcome.

    Settings, not provider.list_versions(), because run_backup() and
    _maybe_run_scheduled_backup() already write here on every run --
    scheduled or manual, from this process or a prior one -- and
    BackupProvider has no size-reporting method to fall back on anyway.
    A missing DB (not yet initialized) degrades to all-defaults rather
    than raising, since this is a read a status panel polls freely.
    """
    from ...storage.db import get_db
    from ...storage.repos.settings import SettingsRepo

    db = get_db()
    if db is None:
        return {
            "enabled": False, "provider": "google_drive",
            "last_backup_at": "", "last_result": "", "size_bytes": 0,
        }
    settings = SettingsRepo(db)
    return {
        "enabled": bool(settings.get("backup_enabled", False)),
        "provider": str(settings.get("backup_provider", "google_drive")),
        "last_backup_at": str(settings.get("backup_last_backup_at") or ""),
        "last_result": str(settings.get("backup_last_backup_status") or ""),
        "size_bytes": int(settings.get("backup_last_backup_size_bytes", 0) or 0),
    }


def run_restore(
    recovery_phrase: str,
    provider_name: str = "google_drive",
    label: str | None = None,
) -> None:
    """Download, decrypt, and extract a backup, ready for the next start.

    Nothing live is touched: apply_pending_restore() does the swap, once
    this process is gone and no file is open. The caller must therefore
    ask for a restart.

    Raises RuntimeError with a user-facing message on a wrong phrase, a
    corrupted blob, no backups found, or a structurally bad archive, and
    OSError if it cannot be written to disk. Each candidate archive is
    extracted into a scratch directory first (with tarfile's 'data'
    filter, guarding against path traversal via malicious member
    paths/symlinks — PEP 706).

    When label is None, every stored version is a fallback candidate,
    newest first: a decrypt (InvalidTag) or extract failure on one
    version moves on to the next rather than failing the whole restore.
    This is safe even though InvalidTag can't distinguish "wrong
    phrase" from "corrupted blob" — a wrong phrase fails identically
    against every version, so falling through the whole list still
    ends in the same correct error; a corrupted latest version with a
    correct phrase now recovers via the next-older one instead of
    failing outright. An explicit label is a specific request, so it
    is tried alone with no fallback.
    """
    from cryptography.exceptions import InvalidTag

    from . import crypto, backup_provider_registry
    from ... import config

    provider = backup_provider_registry.require(provider_name)

    versions = provider.list_versions()
    if not versions:
        raise RuntimeError("No backups found for this provider.")
    candidates = [label] if label else versions

    key = crypto.derive_key(recovery_phrase)

    with tempfile.TemporaryDirectory() as tmp:
        staging_dir = None
        target_label = None
        last_error: RuntimeError = RuntimeError("No backups found for this provider.")

        for candidate in candidates:
            encrypted = provider.download(candidate)
            try:
                archive_bytes = crypto.decrypt(encrypted, key)
            except InvalidTag:
                last_error = RuntimeError("Recovery phrase is incorrect, or the backup is corrupted.")
                continue

            archive_path = Path(tmp) / f"restore_{candidate}.tar"
            archive_path.write_bytes(archive_bytes)

            candidate_staging = Path(tmp) / f"extracted_{candidate}"
            candidate_staging.mkdir()
            try:
                with tarfile.open(archive_path, "r") as tar:
                    tar.extractall(candidate_staging, filter="data")
            except (tarfile.TarError, OSError) as exc:
                last_error = RuntimeError("Backup archive is corrupted and could not be extracted.")
                logger.warning(f"[BACKUP] Version '{candidate}' is unusable, trying older version: {exc}")
                continue

            staging_dir = candidate_staging
            target_label = candidate
            break

        if staging_dir is None:
            raise last_error

        _stage_restore(staging_dir, target_label)

    logger.info(f"[BACKUP] Version '{target_label}' from {provider_name} "
                "is ready; it is applied at the next start")


def _stage_restore(extracted: Path, label: str) -> None:
    """Copy an extracted archive into the holding folder, then mark it ready."""
    from ... import config

    pending = config.SANDBOX_DIR / _PENDING_DIR
    shutil.rmtree(pending, ignore_errors=True)
    pending.mkdir(parents=True)
    try:
        shutil.copytree(extracted, pending / "new")
        (pending / _PENDING_MARKER).write_text(
            json.dumps({"version": _PENDING_VERSION, "label": label}),
            encoding="utf-8",
        )
    except OSError:
        shutil.rmtree(pending, ignore_errors=True)
        raise


def apply_pending_restore() -> bool:
    """Swap in a restore left by run_restore(). True if one was applied.

    Call at startup, before anything opens a file under SANDBOX_DIR. All or
    nothing: replaced files are moved aside, and moved back if any other file
    cannot be replaced. Files the backup does not have are left alone.
    """
    from ... import config

    pending = config.SANDBOX_DIR / _PENDING_DIR
    if not pending.exists():
        return False
    try:
        marker = json.loads((pending / _PENDING_MARKER).read_text(encoding="utf-8"))
        version = marker.get("version")
    except (OSError, ValueError, AttributeError):
        version = None
    if version != _PENDING_VERSION:
        logger.warning("[BACKUP] Discarding an unfinished or outdated restore")
        shutil.rmtree(pending, ignore_errors=True)
        return False

    new_dir, old_dir = pending / "new", pending / "old"
    # True when an earlier start was interrupted partway through this swap.
    resumed = old_dir.exists()
    moves: list[tuple[Path, Path]] = []

    def move(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        moves.append((src, dst))

    try:
        for staged in sorted(p for p in new_dir.rglob("*") if p.is_file()):
            live = config.SANDBOX_DIR / staged.relative_to(new_dir)
            outgoing = [live]
            if live.suffix == ".db":
                outgoing += [live.with_name(live.name + s) for s in _SIDECAR_SUFFIXES]
            for path in outgoing:
                if path.exists():
                    move(path, old_dir / path.relative_to(config.SANDBOX_DIR))
            move(staged, live)
    except OSError as exc:
        logger.error(f"[BACKUP] Restore failed, putting your files back: {exc}")
        stuck = False
        for src, dst in reversed(moves):
            try:
                os.replace(dst, src)
            except OSError as undo_exc:
                stuck = True
                logger.error(f"[BACKUP] Could not put back {src}: {undo_exc}")
        if stuck or resumed:
            kept = pending.with_name(f"{_PENDING_DIR}-failed-{int(time.time())}")
            os.replace(pending, kept)
            logger.error(f"[BACKUP] Your previous files are in {kept / 'old'}")
        else:
            shutil.rmtree(pending, ignore_errors=True)
        return False

    (pending / _PENDING_MARKER).unlink(missing_ok=True)
    shutil.rmtree(pending, ignore_errors=True)
    logger.info("[BACKUP] Restore applied")
    return True


def start() -> None:
    """Start the background backup scheduler thread."""
    global _backup_thread

    if _backup_thread and _backup_thread.is_alive():
        logger.debug("[BACKUP] Scheduler already running")
        return

    _backup_stop_event.clear()
    _backup_thread = threading.Thread(
        target=_backup_loop,
        name="cloud-backup-scheduler",
        daemon=True,
    )
    _backup_thread.start()
    logger.info("[BACKUP] Scheduler started")


def stop() -> None:
    """Stop the background backup scheduler thread."""
    _backup_stop_event.set()
    if _backup_thread:
        _backup_thread.join(timeout=5)
    logger.info("[BACKUP] Scheduler stopped")


def _backup_loop() -> None:
    # Let everything else finish initializing first. Waited on the stop
    # event (not a plain time.sleep) so stop() can interrupt this delay
    # immediately instead of blocking for up to 30s.
    if _backup_stop_event.wait(timeout=30.0):
        return

    while not _backup_stop_event.is_set():
        try:
            _maybe_run_scheduled_backup()
        except Exception as e:
            logger.warning(f"[BACKUP] Error in scheduled backup check: {e}")

        for _ in range(_BACKUP_CHECK_SECONDS):
            if _backup_stop_event.is_set():
                return
            time.sleep(1)


def _maybe_run_scheduled_backup() -> None:
    from ...storage.db import get_db
    from ...storage.repos.settings import SettingsRepo

    db = get_db()
    if db is None:
        return
    settings = SettingsRepo(db)

    if not settings.get("backup_enabled", False):
        return
    if not is_unlocked():
        # WARNING, not DEBUG. Backup is enabled, the user believes it is
        # running, and every scheduled attempt is being skipped because the
        # in-memory key died with the last restart. At DEBUG this was invisible
        # in a default install: a week passed with backup_enabled true, the
        # panel showing a stale "last backup" date, and nothing written.
        # Logged once per skipped cycle is the correct volume -- it is one line
        # per interval, and the condition genuinely persists until someone acts.
        logger.warning(
            "[BACKUP] Backup is enabled but the key is NOT unlocked this session "
            "— every scheduled backup is being skipped. Unlock it (say 'unlock "
            "backup', or use Studio's Settings page) to resume."
        )
        return

    last_at = settings.get("backup_last_backup_at")
    if last_at:
        try:
            last_dt = datetime.fromisoformat(last_at)
            hours_elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600
            if hours_elapsed < _BACKUP_INTERVAL_HOURS:
                return
        except (ValueError, TypeError):
            pass  # corrupted timestamp -> run anyway

    provider_name = settings.get("backup_provider", "google_drive")
    logger.info("[BACKUP] Running scheduled backup")
    run_backup(provider_name)
