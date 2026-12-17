"""
tts.py — Text-to-Speech module using the Kokoro Python library.

Generates speech audio locally (no Docker, no cloud) and plays it
through the system speakers via sounddevice.

Also notifies Unity (via the bridge) when talking starts/stops so
the avatar can animate lip-sync.

Kokoro is eagerly initialized at startup via init_tts() to avoid
first-use delay.

Vocal Voice — Single voicepack (af_heart) + CPU post-processing
(scipy resample pitch shift, EQ boost, tremolo, volume) for consistent
anime-style character voice across all emotions. Kokoro's native speed
param handles emotional pacing. No librosa dependency.
"""

import asyncio
import logging
import threading
import numpy as np
import sounddevice as sd
import warnings
import os

from ... import config
from ...core.redact import redact_secrets

logger = logging.getLogger("tts")


# Track current voice to avoid unnecessary pipeline reloads
_current_voice: str = ""

# Eagerly-loaded Kokoro pipeline (set by init_tts)
_pipeline = None


def voice_and_speed(emotion: str) -> tuple[str, float]:
    """The Kokoro voice and speed for one emotion, scaled by `tts_speed`."""
    # Clamped: /set does not range-check, and Kokoro cannot synthesise at 0.
    rate = min(2.0, max(0.5, config.TTS_SPEED))
    if config.VOCAL_VOICE_ENABLED:
        # Single voicepack, all emotion expression via post-processing
        profile = config.EMOTION_VOICE_PROFILES.get(
            emotion, config.EMOTION_VOICE_PROFILES["neutral"]
        )
        # Shifting up N semitones by resampling shortens audio by 2^(N/12),
        # so synthesise that much slower to compensate.
        pitch_factor = 2 ** (profile["pitch"] / 12.0)
        return config.VOCAL_VOICE_BASE, profile["speed"] * rate / pitch_factor
    # Legacy: emotion-based voicepack swapping
    voice, speed = config.LEGACY_EMOTION_VOICE_MAP.get(
        emotion, (config.TTS_VOICE, 1.0)
    )
    return voice, speed * rate


def init_tts() -> bool:
    """
    Eagerly initialize the Kokoro TTS pipeline at startup.

    Suppresses noisy internal logs from Kokoro, phonemizer, and torch
    during loading, then logs a single success/failure line.

    Returns:
        True if initialization succeeded, False otherwise.
    """
    global _pipeline

    if _pipeline is not None:
        return True  # Already initialized

    # Suppress warnings before kokoro import — they fire at import time
    warnings.filterwarnings("ignore")
    os.environ["TOKENIZERS_PARALLELISM"] = "false"

    # Suppress logging-based noise
    for noisy_logger in ("kokoro", "phonemizer", "torch", "espeak",
                        "httpx", "huggingface_hub", "transformers"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    try:
        from kokoro import KPipeline
        device = pick_tts_device(config.TTS_DEVICE, _cuda_available())
        try:
            _pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M",
                                  device=device)  # 'a' = American English
        except ImportError:
            raise
        except Exception as e:
            if device == "cpu":
                raise
            logger.warning("[tts] Kokoro could not start on the graphics card "
                           "(%s); using the processor", type(e).__name__)
            device = "cpu"
            _pipeline = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M",
                                  device=device)
        logger.info(f"[tts] Kokoro initialized successfully (device={device})")

        # Log vocal voice status
        if config.VOCAL_VOICE_ENABLED:
            logger.info(f"[tts] Vocal voice ENABLED — base voice: {config.VOCAL_VOICE_BASE}")
        else:
            logger.info("[tts] Vocal voice DISABLED — using legacy voicepack swapping")

        return True

    except ImportError as e:
        # Reported as an absence for as long as this handler existed, and on
        # 2026-08-25 that was wrong: `kokoro` was installed and `torch\_C.pyd`
        # had been blocked by Windows Smart App Control, so the log told the
        # operator to install a package that was already there. Kokoro is the
        # voice -- when this fires TENKA starts mute -- so the line has to name
        # the real cause.
        from ...core.import_diagnostics import describe_import_failure
        logger.error(
            "[tts] Kokoro initialization failed: %s",
            describe_import_failure(e, "kokoro", "torch"),
        )
        _notice_mute()
        return False
    except Exception as e:
        logger.error(f"[tts] Kokoro initialization failed: {e}")
        _notice_mute()
        return False


_mute_noticed = False


def _cuda_available() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def pick_tts_device(setting: str, cuda_available: bool) -> str:
    """"cuda" or "cpu". Asking for a card that is not there gives the processor:
    a slow voice beats none."""
    wanted = (setting or "").strip().lower()
    if wanted == "cpu" or not cuda_available:
        return "cpu"
    return "cuda"


def _notice_mute() -> None:
    """Tell the person once that she has no voice; the log says why."""
    global _mute_noticed
    if _mute_noticed:
        return
    _mute_noticed = True
    try:
        from ..ui_bus import ui_bus
        ui_bus.notice("attention", "Voice unavailable",
                      "Speech could not start. Replies are shown here; "
                      "the log has the cause.")
    except Exception as e:
        logger.warning("[tts] notice not published: %s", type(e).__name__)


def _format_for_tts(text: str) -> str:
    """
    Pre-process text before passing to Kokoro TTS.
    Converts long digit sequences (7+ digits) to space-separated digits
    so they are spoken naturally rather than as large numbers.
    e.g. "9876543210" → "9 8 7 6 5 4 3 2 1 0"
    """
    import re
    from ...core.speech_text import speakable

    # First: markup and addresses go before anything rewrites their digits.
    text = speakable(text)

    def _space_digits(match):
        return " ".join(list(match.group(0)))
    # Match standalone digit sequences of 7 or more digits
    return re.sub(r'\b\d{7,}\b', _space_digits, text)


def _spoken_name(name: str) -> str:
    """How to write the assistant's name so the voice says it as a word.

    The phonemizer reads an all-caps word letter by letter -- "TENKA" came out
    as "T E N K A" -- and says the same word in title case as a word. A short
    all-caps name (up to three letters: "DJ", "AI") is almost always meant as
    letters, so it is left alone. Any other casing is the owner's choice.
    """
    if len(name) > 3 and name.isalpha() and name.isupper():
        return name.capitalize()
    return name


def _preprocess_for_speech(text: str) -> str:
    """
    Clean up LLM-generated text for natural TTS output.
    
    Handles anime personality quirks that Kokoro reads badly:
    - Strips leftover emotion tags like [flustered], [annoyed] that aren't
      in the valid set (valid ones should already be stripped by parse_emotion_tag)
    - Converts stuttering: 'D-don't' → 'don't', 'I-it's' → 'it's'
      (TTS reads the hyphen as a pause and spells the stutter letter)
    - Replaces interjections with speakable equivalents:
      'Hmph' → 'Humph' (Kokoro spells H-M-P-H otherwise)
      'Tch' → removed (unspeakable consonant cluster)
    """
    import re
    
    # 1. Strip markdown formatting (LLM outputs *italic*, **bold**, etc.)
    text = re.sub(r'\*{2,}(.+?)\*{2,}', r'\1', text)  # **bold**
    text = re.sub(r'(?<!\w)\*(.+?)\*(?!\w)', r'\1', text)  # *italic*
    text = re.sub(r'~~(.+?)~~', r'\1', text)  # ~~strikethrough~~
    text = re.sub(r'\*', '', text)  # stray asterisks

    # 2. Remove any leftover emotion tags like [flustered] [annoyed]
    text = re.sub(r'^\[[\w]+\]\s*', '', text)
    
    # 3. Convert stuttering: drop the stutter letter before hyphen
    #    'D-don't' → 'don't', 'I-it's' → 'it's', 'B-baka' → 'baka'
    text = re.sub(r'(?<!\w)[A-Za-z]-([A-Za-z])', r'\1', text)

    # 4. Fix capitalization: after sentence-ending punctuation
    def _cap_after_punct(m):
        return m.group(1) + m.group(2).upper()
    text = re.sub(r'([.!?]\s+)([a-z])', _cap_after_punct, text)
    # Capitalize first character if lowercase
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    
    # 5. Replace unspeakable interjections with TTS-friendly versions.
    # Anchor with word boundaries so we don't eat substrings inside real words
    # (e.g., 'tch ' inside "ca[tch t]hat" used to delete to "cathat").
    text = re.sub(r'\bHmph\b', 'Humph', text)
    text = re.sub(r'\bhmph\b', 'humph', text)
    # Tch! / tch, etc. — only when standalone interjection, then drop with
    # any immediately-following punctuation/whitespace so we don't leave
    # double spaces.
    text = re.sub(r'\b[Tt]ch\b[!.,]?\s*', '', text)
    # Collapse any whitespace that resulted from the deletion.
    text = re.sub(r'\s{2,}', ' ', text)
    
    # 5b. The assistant's own name, as a word rather than spelled out.
    name = getattr(config, "ASSISTANT_NAME", "") or ""
    spoken = _spoken_name(name)
    if spoken != name:
        text = re.sub(rf'\b{re.escape(name)}\b', spoken, text)

    # 6. Clean up whitespace
    text = re.sub(r'  +', ' ', text).strip()
    
    return text


def _pitch_shift_resample(audio: np.ndarray, sr: int, semitones: float) -> np.ndarray:
    """
    Pitch shift via scipy resample — fast, clean, no metallic artifacts.

    How it works: resampling to fewer samples and playing at the original
    sample rate raises the pitch. Duration gets shorter by factor
    1/2^(semitones/12), which is compensated by adjusting Kokoro's speed
    parameter in speak().

    Args:
        audio: numpy float32 array
        sr: sample rate (unused in computation but kept for API consistency)
        semitones: how many semitones to shift up (positive = higher pitch)

    Returns:
        Pitch-shifted numpy float32 array (shorter duration)
    """
    if semitones == 0:
        return audio

    from scipy.signal import resample

    factor = 2 ** (semitones / 12.0)
    new_len = int(len(audio) / factor)

    if new_len < 1:
        return audio

    return resample(audio, new_len).astype(np.float32)


def process_vocal_voice(audio: np.ndarray, sr: int, emotion: str = "neutral") -> np.ndarray:
    """
    Apply vocal voice character + emotion effects to Kokoro TTS output.

    Effects chain (all CPU-only, ~5-25ms total for 5s of audio):
      1. Pitch shift — scipy resample (fast, artifact-free)
      2. High EQ boost — brightness / anime quality
      3. Tremolo — voice shaking (sad/worried only)
      4. Volume — emotion intensity
      5. Clip — prevent distortion

    Note: Emotional pacing (speed) is NOT done here — it's handled by
    Kokoro's native speed parameter in speak() for natural-sounding results.

    Args:
        audio: numpy float32 array from Kokoro TTS
        sr: sample rate (24000 for Kokoro)
        emotion: emotion string from bridge expression

    Returns:
        Processed numpy float32 array, same sample rate
    """
    # Guard: empty or very short audio
    if audio is None or len(audio) < sr // 10:  # less than 100ms
        return audio if audio is not None else np.array([], dtype=np.float32)

    profile = config.EMOTION_VOICE_PROFILES.get(
        emotion, config.EMOTION_VOICE_PROFILES["neutral"]
    )

    # 1. Pitch shift (character identity + emotion)
    if profile["pitch"] != 0:
        audio = _pitch_shift_resample(audio, sr, profile["pitch"])

    # 2. High EQ boost (brightness / anime quality)
    if profile["eq_boost_db"] > 0:
        from scipy.signal import butter, sosfilt
        sos = butter(2, [2000, 6000], btype="band", fs=sr, output="sos")
        boosted = sosfilt(sos, audio)
        gain = 10 ** (profile["eq_boost_db"] / 20.0)
        audio = audio + boosted * (gain - 1.0)

    # 3. Tremolo (voice shaking for sad/worried)
    if profile["tremolo_hz"] > 0 and profile["tremolo_depth"] > 0:
        t = np.arange(len(audio)) / sr
        tremolo = 1.0 + profile["tremolo_depth"] * np.sin(
            2 * np.pi * profile["tremolo_hz"] * t
        )
        audio = audio * tremolo

    # 4. Volume (emotion intensity)
    audio = audio * profile["volume"]

    # 5. Clip to prevent distortion
    audio = np.clip(audio, -1.0, 1.0)

    return audio.astype(np.float32)


def _publish_reply(text: str) -> None:
    """Put one whole reply on the UI bus. Never raises into speech."""
    try:
        import re
        import uuid
        from ..ui_bus import ui_bus
        # A leading emotion tag is a voice instruction, not something she said.
        ui_bus.reply(re.sub(r'^\s*\[[\w]+\]\s*', '', text), uuid.uuid4().hex,
                     final=True)
    except Exception as e:
        logger.warning("[tts] reply not published: %s", type(e).__name__)


# One voice model, and more than one thread may ask it to speak.
_synthesis_lock = threading.Lock()


def _on_cpu(pipeline) -> bool:
    try:
        return pipeline.model.device.type == "cpu"
    except Exception:
        return True


def synthesize(pipeline, text: str, voice: str, speed: float):
    """The audio for `text`, or None. Blocks for seconds: call it off the loop."""
    def run():
        chunks = []
        for _, _, audio in pipeline(text, voice=voice, speed=speed):
            if audio is not None:
                # On the card these are tensors; numpy cannot join them.
                chunks.append(audio.cpu().numpy() if hasattr(audio, "cpu") else audio)
        return np.concatenate(chunks) if chunks else None

    with _synthesis_lock:
        try:
            return run()
        except RuntimeError as e:
            # Another program took the card's memory after the voice loaded.
            # Move the voice to the processor, once, and say the line again.
            if "out of memory" not in str(e).lower() or _on_cpu(pipeline):
                raise
            logger.warning("[tts] the graphics card is full; moving the voice "
                           "to the processor")
            pipeline.model.to("cpu")
            try:
                import torch
                torch.cuda.empty_cache()
            except Exception:
                pass
            return run()


async def speak(text: str, bridge=None, emotion: str = "neutral",
                publish: bool = True, private: bool = False) -> bool:
    """
    Convert text to speech and play it through the speakers.

    Args:
        text:    The text to speak.
        bridge:  Optional UnityBridge instance — used to send
                 set_talking and show_subtitle commands to Unity.
        emotion: Emotion string from bridge expression value.

    Returns:
        True if audio was played successfully, False otherwise.
    """
    # Shown before it is spoken, and whether or not it can be: a reply the
    # speaker cannot play is still a reply, and the notch is where it is read.
    # The written text, not the speech-shaped one below.
    if publish:
        _publish_reply(text)
    from . import playback
    since = playback.since_now()

    if playback.mark() != since:
        return False    # stopped: no audio to make

    text = _format_for_tts(text)
    text = _preprocess_for_speech(text)

    if not text or not text.strip():
        logger.warning("Empty text, nothing to speak")
        return False

    # redact_secrets(), not the raw text: this line reaches debug.log
    # (DEBUG_LOG defaults to true on a fresh install), and nothing upstream
    # of speak() guarantees `text` is free of secret-shaped content -- a
    # slash command's response, an error message, anything a future call
    # site hands to TTS. Generic, same as main.py/intent.py's use of it: this
    # closes the class (whatever looks secret-shaped), not the specific
    # instance (a pair code, which is too short to trip redact_secrets' own
    # heuristics -- see slash_commands.py's `_studio_pair` for the
    # complementary fix that keeps a pair code off the *first line* of its
    # response in the first place, which is the only text that ever reaches
    # this function for a non-chat source).
    # `!r` as well as redact_secrets(): the two close different classes.
    # redact_secrets() takes out what looks like a credential; repr() takes
    # out the newline that would otherwise let spoken text -- a slash
    # command's response, a chat reply -- forge a whole extra line in
    # debug.log. Same shape as routes/pairing.py and intent.py.
    # `private`: words drawn from an attached file stay out of the log.
    logger.info(f"Speaking: {'<private reply>' if private else redact_secrets(text)!r}")

    # surface "Speaking" in the notch status — set RIGHT BEFORE the
    # audio actually plays (not at function entry) so the status appears
    # coincident with the sound. Setting it before Kokoro synthesis would
    # leave Speaking showing during the 1-2s of silent generation.
    _status_bus = None
    _StatusPhase = None
    try:
        from assistant.io.status_broadcaster import status as _status_bus, StatusPhase as _StatusPhase  # noqa: E501
    except Exception:
        _status_bus = None

    # Nobody can hear it: no synthesis, no talking animation, no wait for
    # silence to finish. The reply is already on screen.
    if not playback.audible():
        if bridge:
            await bridge.send_command("show_subtitle", text=text,
                                      _log_payload=not private)
        if _status_bus is not None:
            try: _status_bus.set(_StatusPhase.IDLE)
            except Exception: pass
        return False

    try:
        # Ensure pipeline is ready (fallback if init_tts wasn't called)
        if _pipeline is None:
            if not init_tts():
                logger.error("TTS not available — cannot speak")
                return False

        pipeline = _pipeline

        # ─── Voice + speed selection ──────────────────────────────────────
        global _current_voice

        voice, speed = voice_and_speed(emotion)

        if _current_voice != voice:
            logger.info(f"[tts] Voice: {voice}, vocal_mode: {config.VOCAL_VOICE_ENABLED}")
            _current_voice = voice

        # ─── Generate audio using Kokoro ──────────────────────────────────
        full_audio = await asyncio.to_thread(synthesize, pipeline, text, voice, speed)

        if full_audio is None:
            logger.error("Kokoro returned no audio")
            return False

        # ─── Vocal voice post-processing ──────────────────────────────────
        if config.VOCAL_VOICE_ENABLED:
            full_audio = await asyncio.to_thread(
                process_vocal_voice,
                full_audio, sr=config.TTS_SAMPLE_RATE, emotion=emotion
            )

        duration = len(full_audio) / config.TTS_SAMPLE_RATE
        logger.info(f"Generated {duration:.1f}s of audio")

        # Tell Unity we're about to start talking
        if bridge:
            await bridge.send_command("set_talking", value=True)
            await bridge.send_command("show_subtitle", text=text,
                                      _log_payload=not private)

        # show Speaking NOW (synthesis is done, audio about to play)
        if _status_bus is not None:
            try: _status_bus.set(_StatusPhase.SPEAKING, detail="" if private else text[:48])
            except Exception: pass

        # Play audio on a thread so asyncio doesn't skip past sd.wait()
        import asyncio as _asyncio
        loop = _asyncio.get_running_loop()
        global _is_speaking
        _is_speaking = True
        try:
            await loop.run_in_executor(
                None,
                lambda: playback.play(full_audio, config.TTS_SAMPLE_RATE,
                                      since=since)
            )
        finally:
            _is_speaking = False

        # Tell Unity we stopped talking
        if bridge:
            await bridge.send_command("set_talking", value=False)

        # clear Speaking — the notch's Done flash takes care of the
        # brief "completed" UX.
        if _status_bus is not None:
            try: _status_bus.set(_StatusPhase.IDLE)
            except Exception: pass

        return True

    except Exception as e:
        logger.error(f"TTS error: {e}")
        _is_speaking = False
        # Make sure we reset the talking state even on error
        if bridge:
            try:
                await bridge.send_command("set_talking", value=False)
            except Exception:
                pass
        if _status_bus is not None:
            try: _status_bus.set(_StatusPhase.IDLE)
            except Exception: pass
        return False


_is_speaking = False


def is_speaking() -> bool:
    """Check if non-streaming audio is currently playing."""
    return _is_speaking
