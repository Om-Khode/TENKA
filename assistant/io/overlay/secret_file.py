# assistant/io/overlay/secret_file.py
"""Files and codes for the notch's private cards. Pure helpers, no Qt.

- **A recovery file is plain text** with the phrase on a line of its own and
  a line saying that whoever holds the file and the backup can open it.
- **Reading one is bounded.** More than `MAX_FILE_BYTES` is refused unread;
  what is read must hold exactly one phrase-shaped line (or be nothing but
  the words). The words are checked against the real list by the handler
  that receives them, not here.
- **TENKA's own folders are refused**, compared after resolving links, so a
  junction or symlink into one counts as inside it.
- **Messages are plain and never quote the file or its path.**
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

MAX_FILE_BYTES = 4096
QR_QUIET_ZONE = 4          # modules of light border the QR standard asks for
PHRASE_WORDS = 12
_PHRASE_LINE = re.compile(r"[a-z]+(?: [a-z]+){%d}" % (PHRASE_WORDS - 1))

RECOVERY_FILE_HEADER = "TENKA backup recovery key"
RECOVERY_FILE_WARNING = ("Anyone holding this file and your backup can open "
                         "the backup.")


def recovery_file_text(phrase: str) -> str:
    return (f"{RECOVERY_FILE_HEADER}\n\n{phrase}\n\n{RECOVERY_FILE_WARNING}\n"
            "Keep it somewhere private, outside TENKA's folders.\n")


class FileRefused(Exception):
    """A plain message for the person, safe to show; never quotes the file."""


def phrase_from_text(text: str) -> str:
    """The one phrase in `text`, or `FileRefused`."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    found = {line for line in lines if _PHRASE_LINE.fullmatch(line)}
    if len(found) == 1:
        return found.pop()
    if not found:
        words = text.split()
        if len(words) == PHRASE_WORDS and _PHRASE_LINE.fullmatch(" ".join(words)):
            return " ".join(words)
        raise FileRefused("That file doesn't hold a recovery key.")
    raise FileRefused("That file holds more than one key. Use the file TENKA saved.")


def read_recovery_file(path: "str | os.PathLike") -> str:
    """The phrase in the file at `path`, or `FileRefused`."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise FileRefused("That isn't a file TENKA can read.")
        size = st.st_size
        if size > MAX_FILE_BYTES:
            raise FileRefused("That file is too large to be a recovery file.")
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
    except FileRefused:
        raise
    except OSError:
        raise FileRefused("Couldn't read that file.") from None
    if len(raw) > MAX_FILE_BYTES:
        raise FileRefused("That file is too large to be a recovery file.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileRefused("That file doesn't hold a recovery key.") from None
    return phrase_from_text(text)


def _key(p: Path) -> str:
    return os.path.normcase(str(p))


def _identity(p: "Path | str") -> "tuple[int, int] | None":
    """The file identity (volume, file index) of an existing path, links
    followed; `None` if it cannot be read."""
    try:
        st = os.stat(p)
    except (OSError, ValueError):
        return None
    if not st.st_ino:
        return None
    return (st.st_dev, st.st_ino)


def inside_any(path: "str | os.PathLike", folders: "list[str]") -> bool:
    """Is `path` inside (or equal to) any of `folders`?

    Compared two ways, either of which refuses: by name after resolving
    links, and by file identity -- the nearest existing ancestor of `path`
    and every folder above it against each folder that exists -- so a
    second name for the same folder (a junction, a symlink, a mapped drive,
    a short name) counts as the folder."""
    target = Path(path).absolute()
    resolved = target.resolve()
    names = {_key(resolved)} | {_key(p) for p in resolved.parents}

    nearest = target
    while not nearest.exists() and nearest.parent != nearest:
        nearest = nearest.parent
    ids = {i for i in (_identity(p) for p in (nearest, *nearest.parents)) if i}

    for folder in folders:
        if not folder:
            continue
        if _key(Path(folder).resolve()) in names:
            return True
        ident = _identity(folder)
        if ident is not None and ident in ids:
            return True
    return False


def is_regular_file(path: "str | os.PathLike") -> bool:
    """An existing regular file (links followed): not a folder, device,
    pipe or anything else that only looks like a file name."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


def qr_rows(text: str) -> "list[str]":
    """`text` as a QR code: one string per row, "1" dark and "0" light,
    quiet zone included. Empty if no QR library is installed."""
    if not text:
        return []
    try:
        import qrcode
    except ImportError:
        return []
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                       border=QR_QUIET_ZONE)
    qr.add_data(text)
    qr.make(fit=True)
    return ["".join("1" if cell else "0" for cell in row)
            for row in qr.get_matrix()]
