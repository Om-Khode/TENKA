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
from pathlib import Path

MAX_FILE_BYTES = 4096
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
        size = os.stat(path).st_size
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


def inside_any(path: "str | os.PathLike", folders: "list[str]") -> bool:
    """Is `path`, links resolved, inside (or equal to) any of `folders`?"""
    target = Path(path).resolve()
    chain = {_key(target)} | {_key(p) for p in target.parents}
    for folder in folders:
        if not folder:
            continue
        if _key(Path(folder).resolve()) in chain:
            return True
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
                       border=2)
    qr.add_data(text)
    qr.make(fit=True)
    return ["".join("1" if cell else "0" for cell in row)
            for row in qr.get_matrix()]
