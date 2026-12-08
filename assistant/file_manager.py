"""
file_manager.py — File search and read operations for TENKA.
Windows-aware: uses SHGetKnownFolderPath to get real folder locations.
"""

import zipfile
from dataclasses import dataclass
import os
import logging
import ctypes
import ctypes.wintypes
from pathlib import Path

logger = logging.getLogger("file_manager")

READABLE_EXTENSIONS = {
    ".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".log",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env", ".xml",
    ".html", ".htm", ".css", ".rst", ".bat", ".sh"
}

MAX_READ_CHARS = 3000

# Tier search timeout in seconds
TIER2_TIMEOUT = 15.0
TIER3_TIMEOUT = 90.0


def get_user_folder(name: str) -> Path:
    """
    Get real Windows user folder path using shell API.
    Falls back to Path.home() / name if shell API fails.
    Handles OneDrive redirection automatically.
    """
    # Known folder GUIDs for Windows shell folders
    FOLDER_GUIDS = {
        "desktop":   "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
        "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
        "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
        "pictures":  "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
        "music":     "{4BD8D571-6D19-48D3-BE97-422220080E43}",
        "videos":    "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    }

    guid = FOLDER_GUIDS.get(name.lower())
    if guid:
        try:
            # Use SHGetKnownFolderPath via ctypes
            from ctypes import windll, wintypes
            # No comtypes import here as it wasn't mentioned in user's prompt but ctypes works fine

            # Parse GUID
            import uuid
            folder_id = uuid.UUID(guid)
            guid_bytes = (ctypes.c_byte * 16)(*folder_id.bytes_le)

            buf = ctypes.c_wchar_p()
            result = windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(guid_bytes), 0, None, ctypes.byref(buf)
            )
            if result == 0 and buf.value:
                return Path(buf.value)
        except Exception as e:
            logger.debug(f"[FILE] SHGetKnownFolderPath failed for {name}: {e}")

    # Fallback: try common OneDrive path first, then plain home
    home = Path.home()
    onedrive = home / "OneDrive"
    candidates = {
        "desktop":   [home / "Desktop", onedrive / "Desktop"],
        "documents": [onedrive / "Documents", home / "Documents"],
        "downloads": [home / "Downloads"],
        "pictures":  [onedrive / "Pictures", home / "Pictures"],
        "music":     [home / "Music"],
        "videos":    [home / "Videos"],
    }
    for candidate in candidates.get(name.lower(), [home / name]):
        if candidate.exists():
            return candidate

    return home / name


def _get_tier1_folders() -> list[Path]:
    """Get all standard user folders that actually exist."""
    names = ["desktop", "documents", "downloads", "pictures", "music", "videos"]
    folders = []
    for name in names:
        p = get_user_folder(name)
        if p.exists():
            folders.append(p)
    return folders


def _get_drives() -> "list[Path]":
    """Every mounted drive root, in walk order.

    Its own function so a test can hand `find_files` a set of ordinary
    directories: the alphabetical, first-is-largest shape of real drive
    letters is exactly what the fair-share budget exists to survive, and it
    cannot be reproduced from a temp folder otherwise.
    """
    import string
    return [Path(f"{d}:\\") for d in string.ascii_uppercase
            if Path(f"{d}:\\").exists()]


class SearchResult(list):
    """The matches, plus whether the search actually finished.

    A plain list cannot tell "looked everywhere, it is not there" from "gave up
    after fifteen seconds", so the caller reported the first while meaning the
    second -- "I did a thorough search of your entire computer and couldn't find
    any file called X" after covering part of one drive out of three.

    Subclasses `list` because three of the four callers only ever ask for tier
    1, which has no deadline and cannot be cut short. They keep working
    untouched, and the one caller that reports to the user gains the fact it
    was missing.
    """

    def __init__(self, matches=(), *, exhaustive: bool = True,
                 unsearched=()) -> None:
        super().__init__(matches)
        self.exhaustive = bool(exhaustive)
        self.unsearched = tuple(str(u) for u in unsearched)


def find_files(
    name: str,
    tier: int = 1,
    limit: int = 10,
    timeout_seconds: float = 90.0,
) -> list[Path]:
    """
    Search for files matching a name pattern across tiers.

    Tier 1 — Instant (~0.5s):
        Desktop, Documents, Downloads, Pictures, Music, Videos.
        Recursive, no timeout needed.

    Tier 2 — Fast (~5-15s):
        All available drives, 3 levels deep only.
        Runs with timeout safety.

    Tier 3 — Deep (~30-120s):
        All available drives, fully recursive.
        Stops at timeout_seconds or when limit reached.

    Args:
        name:            Filename or partial name (case-insensitive).
        tier:            Search depth tier (1, 2, or 3).
        limit:           Max results to return.
        timeout_seconds: Max seconds to spend searching (Tier 2/3 only).

    Returns:
        List of matching Path objects, up to limit results.
    """
    import time
    import string
    from collections import deque

    name_lower = name.lower().strip()
    matches = []
    deadline = time.time() + timeout_seconds

    def _add(p: Path) -> bool:
        """Add a match. Returns True if limit reached."""
        matches.append(p)
        return len(matches) >= limit

    # ── Tier 1: common user folders, fully recursive ──────────────────────
    for folder in _get_tier1_folders():
        try:
            for p in folder.rglob("*"):
                try:
                    if p.is_file() and name_lower in p.name.lower():
                        if _add(p):
                            return SearchResult(matches)
                except (PermissionError, OSError):
                    continue
        except (PermissionError, OSError):
            continue

    if tier == 1 or matches:
        # Tier 1 has no deadline and always finishes, so "not found" here
        # really does mean not found in those folders.
        return SearchResult(matches)

    # ── Tier 2/3: every drive, each with a fair share of the clock ────────
    #
    # This used to be one deadline for the whole walk, with the drives taken
    # in alphabetical order. On a machine where the system drive is both first
    # and by far the largest, that is a starvation bug wearing a timeout's
    # clothing: C:\ takes ~37s at tier 2's depth here and the tier-2 budget is
    # 15s, so C:\ consumed all of it and D:\ was never opened. A file two
    # directories below D:\ was reported as "not on your computer" by a search
    # that never looked at the drive it was on -- twice, once per tier.
    #
    # Each drive now gets an equal share of whatever time remains, and a drive
    # that finishes early hands its remainder to the ones behind it. Nothing
    # here knows which drive is the system drive; that is a fact about one
    # machine, and the rule is about fairness, not about C:.
    drives = _get_drives()

    max_depth = 3 if tier == 2 else 999  # 999 = effectively unlimited (tier 3)

    # The per-drive deadline, in a cell so `_scan_dir` reads the current one
    # rather than closing over a value fixed before the loop starts.
    budget = {"until": deadline}
    unsearched: list[str] = []

    def _scan_drive(root: Path, max_depth: int) -> bool:
        """Breadth-first walk of one drive. True if the result limit was hit.

        Depth-first is how tier 3 managed to find *less* than tier 2: with
        `max_depth` effectively unlimited, the first large subtree in
        alphabetical order consumed the drive's whole share before the sibling
        holding the file was ever opened. `D:\Code` before `D:\VR Model`, and
        the file sat two directories down the whole time.

        Breadth-first makes a shallow file cheap to find regardless of what
        else is on the drive, and makes each tier a superset of the one below
        it by construction rather than by hope -- which is the property a
        "deeper search" is supposed to have.
        """
        queue = deque([(root, 0)])
        while queue:
            if time.time() > budget["until"]:
                return False
            folder, depth = queue.popleft()
            try:
                for item in folder.iterdir():
                    if time.time() > budget["until"]:
                        return False
                    try:
                        if item.is_file():
                            if name_lower in item.name.lower() and _add(item):
                                return True
                        elif item.is_dir() and depth < max_depth:
                            queue.append((item, depth + 1))
                    except (PermissionError, OSError):
                        continue
            except (PermissionError, OSError):
                continue
        return False

    for position, drive in enumerate(drives):
        now = time.time()
        if now >= deadline:
            unsearched.extend(str(d) for d in drives[position:])
            logger.info(
                f"[FILE] Tier {tier} search out of time — never opened "
                f"{', '.join(str(d) for d in drives[position:])}"
            )
            break

        remaining_drives = len(drives) - position
        budget["until"] = min(
            deadline, now + (deadline - now) / remaining_drives
        )

        if _scan_drive(drive, max_depth):
            # Stopped on the result limit, not on the clock: there may be more.
            return SearchResult(
                matches, exhaustive=False,
                unsearched=[str(d) for d in drives[position + 1:]],
            )

        if time.time() > budget["until"]:
            unsearched.append(str(drive))
            logger.info(
                f"[FILE] Tier {tier} search ran out of its share on {drive}"
            )

    return SearchResult(matches, exhaustive=not unsearched,
                        unsearched=unsearched)

# ─── Rich document extraction ────────────────────────────────────────────────
# Each entry maps an extension to (pip package name, lazy extractor). Adding a
# new format is a one-row change — read_file dispatches generically (THE rule).

def _extract_docx(path: Path) -> str:
    import docx  # python-docx
    doc = docx.Document(str(path))
    parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_pdf(path: Path) -> str:
    from pypdf import PdfReader
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            pass
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _extract_xlsx(path: Path) -> str:
    from openpyxl import load_workbook
    wb = load_workbook(str(path), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        out.append(f"# Sheet: {ws.title}")
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None]
            if cells:
                out.append(", ".join(cells))
    wb.close()
    return "\n".join(out)


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation  # python-pptx
    prs = Presentation(str(path))
    out = []
    for i, slide in enumerate(prs.slides, 1):
        out.append(f"# Slide {i}")
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                out.append(shape.text_frame.text.strip())
    return "\n".join(out)


# extension → (pip package, extractor)
_DOC_EXTRACTORS = {
    ".docx": ("python-docx", _extract_docx),
    ".pdf":  ("pypdf", _extract_pdf),
    ".xlsx": ("openpyxl", _extract_xlsx),
    ".xlsm": ("openpyxl", _extract_xlsx),
    ".pptx": ("python-pptx", _extract_pptx),
}
RICH_DOC_EXTENSIONS = frozenset(_DOC_EXTRACTORS)


def _extract_document_text(path: Path) -> str:
    """Extract plain text from a rich document format. Returns a user-facing
    message (never raises) on missing dependency or extraction failure."""
    pkg, extractor = _DOC_EXTRACTORS[path.suffix.lower()]
    try:
        text = extractor(path)
    except ImportError:
        return (
            f"I need the '{pkg}' library to read {path.suffix} files. "
            f"Install it with: pip install {pkg}"
        )
    except Exception as e:
        logger.warning(f"[FILE] Failed to extract {path.suffix} from {path.name}: {e}")
        return (
            f"I couldn't read that {path.suffix} file — it may be corrupted, "
            f"empty, or password-protected."
        )
    text = (text or "").strip()
    if not text:
        return f"That {path.suffix} file opened, but I found no readable text in it."
    return text


# ─── Attachments ─────────────────────────────────────────────────────────────
# A larger reading than `read_file`'s, for a file the person hands over, with
# failure kept apart from content so an error is never answered about as text.

ATTACH_MAX_BYTES = 20_000_000
ATTACH_MAX_UNPACKED = 200_000_000
ATTACH_MAX_PAGES = 200
_ZIPPED = frozenset({".docx", ".xlsx", ".xlsm", ".pptx"})


@dataclass
class Extracted:
    text: str = ""
    pages: "int | None" = None
    cut: bool = False        # a limit stopped the reading
    partial: bool = False    # some of it would not read
    error: str = ""


def extract_for_attachment(path: Path, limit: int) -> Extracted:
    suffix = path.suffix.lower()
    if suffix not in RICH_DOC_EXTENSIONS and suffix not in READABLE_EXTENSIONS:
        return Extracted(error=f"I can't read {suffix or 'that kind of'} files.")
    try:
        if path.stat().st_size > ATTACH_MAX_BYTES:
            return Extracted(error="That file is too big.")
        if suffix in _ZIPPED:
            with zipfile.ZipFile(path) as archive:
                if sum(i.file_size for i in archive.infolist()) > ATTACH_MAX_UNPACKED:
                    return Extracted(error="That file is too big once unpacked.")
        got = Extracted()
        if suffix == ".pdf":
            _read_pdf(path, limit, got)
        elif suffix in RICH_DOC_EXTENSIONS:
            got.text = _DOC_EXTRACTORS[suffix][1](path)
        else:
            data = path.read_bytes()
            if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
                got.text = data.decode("utf-16")
            elif b"\x00" in data:
                return Extracted(error="That looks like a binary file; I can't read it.")
            else:
                try:
                    got.text = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    got.text = data.decode("cp1252", errors="replace")
    except Exception as e:
        logger.info(f"[FILE] Attachment would not read: {type(e).__name__}")
        return Extracted(error="I couldn't read that file. It may be damaged "
                               "or password-protected.")
    got.text = (got.text or "").strip()
    if not got.text:
        return Extracted(error="I found no readable text in that file.")
    # Kept a little over the limit, so the caller can tell it was cut.
    if len(got.text) > limit * 2:
        got.text, got.cut = got.text[:limit * 2], True
    return got


def _read_pdf(path: Path, limit: int, got: Extracted) -> None:
    from pypdf import PdfReader
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        reader.decrypt("")
    got.pages = len(reader.pages)
    texts, length = [], 0
    for number, page in enumerate(reader.pages):
        if number >= ATTACH_MAX_PAGES or length > limit:
            got.cut = True
            break
        try:
            texts.append(page.extract_text() or "")
        except Exception:
            got.partial = True
            continue
        length += len(texts[-1])
    got.text = "\n".join(texts)


def read_file(path: Path) -> str:
    """Read a file and return its text contents (plain-text or rich documents)."""
    if not path.exists():
        return f"File not found: {path}"
    if not path.is_file():
        return f"That path is a folder, not a file."

    suffix = path.suffix.lower()

    if suffix in RICH_DOC_EXTENSIONS:
        content = _extract_document_text(path)
        if len(content) > MAX_READ_CHARS:
            content = content[:MAX_READ_CHARS] + "\n... (truncated)"
        return content

    if suffix not in READABLE_EXTENSIONS:
        return (
            f"I can't read {path.suffix} files yet — I support text formats "
            f"(.txt, .md, .py, .json, .csv …) and documents "
            f"(.docx, .pdf, .xlsx, .pptx)."
        )
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            content = path.read_text(encoding=encoding)
            if len(content) > MAX_READ_CHARS:
                content = content[:MAX_READ_CHARS] + f"\n... (truncated)"
            return content
        except UnicodeDecodeError:
            continue
        except PermissionError:
            return "I don't have permission to read that file."
        except Exception as e:
            return f"Error reading file: {e}"
    return "Could not decode the file — it may be binary."


def list_folder(path: Path, extensions: list[str] | None = None) -> list[dict]:
    """List contents of a folder, safely skipping broken symlinks."""
    if not path.exists() or not path.is_dir():
        return []
    results = []
    try:
        for item in sorted(path.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
            try:
                # Skip broken symlinks and shell shortcuts
                if not item.exists():
                    continue
                if extensions and item.is_file() and item.suffix.lower() not in extensions:
                    continue
                stat = item.stat()
                results.append({
                    "name": item.name,
                    "type": "file" if item.is_file() else "folder",
                    "size_kb": round(stat.st_size / 1024, 1) if item.is_file() else None,
                    "modified": stat.st_mtime,
                    "path": item,
                })
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError):
        return []
    return results[:50]


def open_path(path: Path) -> str:
    """Open a file or folder with its default application."""
    if not path.exists():
        return f"Could not find: {path}"
    try:
        os.startfile(str(path))
        return f"Opened {path.name}"
    except Exception as e:
        return f"Failed to open {path.name}: {e}"


def get_file_info(path: Path) -> dict:
    """Get metadata about a file."""
    if not path.exists():
        return {}
    try:
        from datetime import datetime
        stat = path.stat()
        return {
            "name": path.name,
            "extension": path.suffix.lower(),
            "size_kb": round(stat.st_size / 1024, 1),
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "created": datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M"),
            "path": str(path),
        }
    except Exception as e:
        logger.warning(f"[FILE] get_file_info failed: {e}")
        return {}


def write_file(path: Path, content: str) -> str:
    """Create or overwrite a file with UTF-8 encoding."""
    logger.info(f"[FILE] write_file: {path}")
    try:
        is_overwrite = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        content_bytes = content.encode("utf-8")
        path.write_bytes(content_bytes)
        
        action = "Overwrote" if is_overwrite else "Created"
        return f"{action} {path.name} in {path.parent} ({len(content_bytes)} bytes)"
    except Exception as e:
        return f"Error: {e}"


def rename_path(path: Path, new_name: str) -> tuple[str, Path]:
    """Rename a file or folder, preserving original extension if not provided."""
    logger.info(f"[FILE] rename_path: {path} -> {new_name}")
    try:
        final_name = new_name
        if path.is_file() and "." not in new_name and path.suffix:
            final_name = f"{new_name}{path.suffix}"
            
        new_path = path.with_name(final_name)
        new_path = path.rename(new_path)
        return (f"Renamed '{path.name}' to '{new_path.name}'", new_path)
    except Exception as e:
        return (f"Error: {e}", path)


def move_path(src: Path, dest_folder: Path) -> tuple[str, Path]:
    """Move a file or folder into an existing destination folder."""
    logger.info(f"[FILE] move_path: {src} -> {dest_folder}")
    try:
        if not dest_folder.exists() or not dest_folder.is_dir():
            return (f"Error: Destination folder is missing or invalid: {dest_folder}", src)
            
        new_path = dest_folder / src.name
        if new_path.exists():
            if src.is_file():
                new_path = dest_folder / f"{src.stem} (moved){src.suffix}"
            else:
                new_path = dest_folder / f"{src.name} (moved)"
                
        import shutil
        shutil.move(str(src), str(new_path))
        return (f"Moved '{src.name}' to {dest_folder}", new_path)
    except Exception as e:
        return (f"Error: {e}", src)


def delete_path(path: Path) -> str:
    """Send a file or folder to the Recycle Bin using send2trash."""
    logger.info(f"[FILE] delete_path: {path}")
    try:
        from send2trash import send2trash
        send2trash(str(path.resolve()))
        return f"Deleted '{path.name}' — it's in your Recycle Bin if you need it back."
    except Exception as e:
        return f"Error: {e}"


def is_protected_path(path: Path) -> bool:
    """Check if a path is in a protected system location or is a drive root."""
    logger.info(f"[FILE] is_protected_path: {path}")
    try:
        resolved = path.resolve()
        
        if resolved == Path(resolved.anchor):
            return True
            
        protected_locations = [
            Path(r"C:\Windows").resolve(),
            Path(r"C:\Program Files").resolve(),
            Path(r"C:\Program Files (x86)").resolve(),
            Path(r"C:\System Volume Information").resolve(),
            (Path.home() / "AppData").resolve(),
            Path(__file__).resolve().parent,
        ]
        
        for protected in protected_locations:
            if resolved.is_relative_to(protected):
                return True
                
        return False
    except Exception:
        return True
