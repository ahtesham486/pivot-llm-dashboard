"""Local speech-to-text only. No frame analysis, speaker identification or voice profiling."""

import asyncio
import wave
from functools import lru_cache
from pathlib import Path

from app.core.errors import AppError

_local_lock = asyncio.Lock()


@lru_cache(maxsize=1)
def speech_model(model_name, cache_root, cpu_threads):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise AppError(
            "TRANSCRIPTION_CAPABILITY_UNAVAILABLE",
            "Install the speech runtime extra before audio transcription",
            503,
        ) from None
    Path(cache_root).mkdir(parents=True, exist_ok=True)
    return WhisperModel(
        model_name,
        device="cpu",
        compute_type="int8",
        download_root=str(Path(cache_root).resolve()),
        cpu_threads=cpu_threads,
        num_workers=1,
    )


def _transcribe(path, settings):
    import numpy as np

    model = speech_model(
        settings.local_speech_model, settings.local_speech_cache, settings.local_speech_threads
    )
    # prepare_audio already decoded into bounded mono 16 kHz PCM. Feed samples
    # directly: avoid a second container decoder and its embedded-protocol surface.
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
            raise AppError("AUDIO_EXTRACTION_FAILED", "Speech input must be normalized PCM", 422)
        samples = (
            np.frombuffer(audio.readframes(audio.getnframes()), dtype=np.int16).astype(np.float32)
            / 32768.0
        )
    segments, info = model.transcribe(
        samples, beam_size=5, vad_filter=True, condition_on_previous_text=False
    )
    observed = []
    for segment in segments:
        if segment.text.strip() and segment.no_speech_prob < 0.6:
            observed.append(
                {
                    "start_seconds": segment.start,
                    "end_seconds": segment.end,
                    "text": segment.text.strip(),
                    "average_log_probability": segment.avg_logprob,
                    "no_speech_probability": segment.no_speech_prob,
                }
            )
    text = " ".join(item["text"] for item in observed)
    if not text:
        raise AppError(
            "NO_SPEECH", "No intelligible speech was detected; provide a transcript instead", 422
        )
    if len(text) > 100000:
        raise AppError(
            "TRANSCRIPT_TOO_LONG", "Transcript exceeds the supported character limit", 422
        )
    return text, {
        "adapter": "local_whisper",
        "model": settings.local_speech_model,
        "language": info.language,
        "duration_seconds": info.duration,
        "segments": observed,
        "confidence_calibrated": False,
    }


async def local_transcribe(path, settings):
    async with _local_lock:
        future = asyncio.create_task(asyncio.to_thread(_transcribe, path, settings))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # Retain the CPU lease until this bounded inference finishes; do not
            # admit a second user job while an uncancellable native thread runs.
            try:
                await future
            finally:
                raise
