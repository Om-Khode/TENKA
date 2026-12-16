"""windows_ocr.py — read the text in a picture with the reader built into Windows.

It takes well under a second where the bundled model takes about ten, and needs
a Windows language pack. `read_lines` returns None when it cannot run, so the
caller can read some other way.

Windows gives no confidence per word, so none is claimed.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

logger = logging.getLogger("screen")

_SCALE = 2.0          # small interface text is missed at its own size
_PHRASE_GAP = 1.0     # words further apart than this many line heights are separate
_WAIT_SECS = 15.0


@dataclass(frozen=True)
class Word:
    text: str
    x0: int
    y0: int
    x1: int
    y1: int


def _max_side() -> int:
    from winsdk.windows.media.ocr import OcrEngine
    return OcrEngine.max_image_dimension


async def _recognise(img) -> "list[list[Word]]":
    from winsdk.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.security.cryptography import CryptographicBuffer

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise OSError("no Windows OCR language pack")
    pixels = img.convert("RGBA").tobytes("raw", "BGRA")
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        CryptographicBuffer.create_from_byte_array(bytearray(pixels)),
        BitmapPixelFormat.BGRA8, img.width, img.height)
    result = await engine.recognize_async(bitmap)
    lines = []
    for found in result.lines:
        words = []
        for w in found.words:
            r = w.bounding_rect
            words.append(Word(w.text, int(r.x), int(r.y),
                              int(r.x + r.width), int(r.y + r.height)))
        lines.append(words)
    return lines


def read_lines(img) -> "list[list[Word]] | None":
    """The words of `img`, line by line, in its own pixels; None if unreadable."""
    started = time.perf_counter()
    try:
        from PIL import Image
        scale = min(_SCALE, _max_side() / max(img.size))
        if scale != 1:
            img = img.resize((round(img.width * scale), round(img.height * scale)),
                             Image.LANCZOS)
        # Its own thread: callers are sync, and some already sit in the event loop.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            lines = pool.submit(lambda: asyncio.run(_recognise(img))).result(_WAIT_SECS)
        finally:
            pool.shutdown(wait=False)
    except Exception as e:
        logger.warning(f"[SCREEN] Windows OCR unavailable: {type(e).__name__}: {e}")
        return None
    logger.info(f"[SCREEN] Windows OCR read {len(lines)} lines in "
                f"{(time.perf_counter() - started) * 1000:.0f} ms")
    return [[Word(w.text, int(w.x0 / scale), int(w.y0 / scale),
                  int(w.x1 / scale), int(w.y1 / scale)) for w in words]
            for words in lines if words]


def _join(words: "list[Word]") -> Word:
    return Word(" ".join(w.text for w in words), min(w.x0 for w in words),
                min(w.y0 for w in words), max(w.x1 for w in words),
                max(w.y1 for w in words))


def _runs(lines: "list[list[Word]]") -> "list[list[Word]]":
    """Lines cut at wide gaps: a menu bar is several things, not one sentence."""
    out = []
    for words in lines:
        run = [words[0]]
        for w in words[1:]:
            if w.x0 - run[-1].x1 > _PHRASE_GAP * max(1, w.y1 - w.y0):
                out.append(run)
                run = []
            run.append(w)
        out.append(run)
    return out


def phrases(lines: "list[list[Word]]") -> "list[Word]":
    return [_join(run) for run in _runs(lines)]


def is_exactly(on_screen: str, text: str) -> bool:
    """`on_screen` is `text` and nothing more, give or take a label's trailing
    dots or colon."""
    def plain(value):
        return " ".join(value.replace("_", " ").split()).lower().rstrip(" .,:;\u2026")
    return plain(on_screen) == plain(text)


def find(lines: "list[list[Word]]", text: str) -> "list[tuple[int, int]]":
    """Centres of the words that read `text`, top to bottom. A short term must be
    whole words, or "play" would match "Playlist".

    An underscore counts as a space: Windows usually reads it as one. Where some
    phrase is exactly the text, ones that only contain it are left out."""
    wanted = " ".join(text.replace("_", " ").split()).lower()
    if not wanted:
        return []
    pattern = re.escape(wanted)
    if len(wanted) <= 5:
        pattern = rf"(?<!\w){pattern}(?!\w)"
    matches, exact = [], []
    for run in _runs(lines):
        block = _join(run).text.replace("_", " ")     # same length, so spans hold
        # A quoted call on screen is a log or source code, not something to press.
        if '("' in block or "('" in block:
            continue
        spans, at = [], 0
        for w in run:
            spans.append((at, at + len(w.text), w))
            at += len(w.text) + 1
        for hit in re.finditer(pattern, block.lower()):
            covered = [w for start, end, w in spans if start < hit.end() and end > hit.start()]
            if covered:
                box = _join(covered)
                matches.append(((box.x0 + box.x1) // 2, (box.y0 + box.y1) // 2))
                if is_exactly(block, wanted):
                    exact.append(matches[-1])
    return sorted(exact or matches, key=lambda m: (m[1], m[0]))
