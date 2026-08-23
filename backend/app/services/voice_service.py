"""
Voice quality service - server-side audio quality metrics from recorded
interview answers.

Decodes the media's audio track to mono 16 kHz PCM via the ffmpeg CLI
(present in the backend image) and computes a deterministic 0-100 quality
score from the waveform:
  - speaking level: RMS dBFS of active speech, penalizing too quiet/loud
  - speech activity: share of audible frames, penalizing silence-dominated
    or continuous-noise recordings
  - signal-to-noise proxy: distance between speech level and noise floor
  - clipping penalty for distorted (maxed-out) samples

The heavy work runs in a thread via ffmpeg subprocess; nothing but numpy
is imported at module load.
"""

from dataclasses import dataclass
from typing import List, Optional
import asyncio
import logging
import os
import shutil
import subprocess

logger = logging.getLogger(__name__)

from app.config import settings


@dataclass
class VoiceQualityResult:
    voice_quality: float


class VoiceAnalysisProvider:
    name: str = "none"
    version: str = "1.0.0"

    async def analyze_audio(self, media_path: str) -> Optional[VoiceQualityResult]:
        raise NotImplementedError


class DisabledVoiceAnalysisProvider(VoiceAnalysisProvider):
    name = "disabled"

    async def analyze_audio(self, media_path: str) -> Optional[VoiceQualityResult]:
        return None


class FakeVoiceAnalysisProvider(VoiceAnalysisProvider):
    """Deterministic provider used in tests and fallback scenarios."""

    name = "fake"
    version = "1.0.0"

    async def analyze_audio(self, media_path: str) -> Optional[VoiceQualityResult]:
        return VoiceQualityResult(voice_quality=90.0)


class WaveformVoiceAnalysisProvider(VoiceAnalysisProvider):
    name = "waveform"
    version = "1.0.0"

    SAMPLE_RATE = 16000
    FRAME_MS = 20

    async def analyze_audio(self, media_path: str) -> Optional[VoiceQualityResult]:
        if not media_path or not os.path.exists(media_path):
            logger.info("Voice analysis skipped: media file not found (%s)", media_path)
            return None

        cached = _cache_get(media_path)
        if cached is not None:
            return cached

        timeout = max(1, settings.VOICE_ANALYSIS_TIMEOUT_SECONDS)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._analyze_sync, media_path),
                timeout=timeout,
            )
            _cache_set(media_path, result)
            return result
        except asyncio.TimeoutError:
            logger.warning("Voice analysis timed out after %ss: %s", timeout, media_path)
            return None
        except Exception as exc:
            logger.warning("Voice analysis failed: %s", exc)
            return None

    def _decode_pcm(self, media_path: str) -> bytes:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg binary not available")
        proc = subprocess.run(
            [
                ffmpeg, "-v", "error", "-i", media_path,
                "-ac", "1", "-ar", str(self.SAMPLE_RATE),
                "-f", "f32le", "-",
            ],
            capture_output=True,
            timeout=30,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"ffmpeg decode failed: {proc.stderr.decode(errors='replace')[:200]}")
        return proc.stdout

    def _analyze_sync(self, media_path: str) -> Optional[VoiceQualityResult]:
        import numpy as np

        pcm = self._decode_pcm(media_path)
        samples = np.frombuffer(pcm, dtype=np.float32)
        if samples.size < self.SAMPLE_RATE // 2:
            logger.info("Audio too short for voice analysis: %s", media_path)
            return None

        frame_size = int(self.SAMPLE_RATE * self.FRAME_MS / 1000)
        usable = samples[: len(samples) - len(samples) % frame_size]
        frames = usable.reshape(-1, frame_size)

        rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
        rms_dbfs = np.full(len(rms), -120.0)
        nonzero = rms > 0
        rms_dbfs[nonzero] = 20.0 * np.log10(rms[nonzero])

        clip_ratio = float(np.count_nonzero(np.abs(samples) > 0.98)) / float(len(samples))

        noise_floor = float(np.percentile(rms_dbfs, 10))
        speech_level = float(np.percentile(rms_dbfs, 75))
        threshold = max(noise_floor + 8.0, -45.0)
        active_ratio = float(np.count_nonzero(rms_dbfs > threshold)) / float(len(rms_dbfs))

        snr_db = speech_level - noise_floor

        quality = (
            0.40 * self._level_score(speech_level)
            + 0.30 * self._activity_score(active_ratio)
            + 0.30 * self._snr_score(snr_db)
            - min(30.0, clip_ratio * 3000.0)
        )
        return VoiceQualityResult(voice_quality=round(max(0.0, min(100.0, quality)), 1))

    @staticmethod
    def _level_score(speech_dbfs: float) -> float:
        """Full marks for speech peaks in -24..-10 dBFS; linear falloff outside."""
        if -24.0 <= speech_dbfs <= -10.0:
            return 100.0
        if speech_dbfs < -24.0:
            span = 36.0  # down to -60 dBFS
            return max(0.0, 100.0 * (speech_dbfs - (-60.0)) / span)
        span = 10.0  # up to 0 dBFS
        return max(0.0, 100.0 * (0.0 - speech_dbfs) / span)

    @staticmethod
    def _activity_score(active_ratio: float) -> float:
        """Full marks for 25%-85% audible frames; linear falloff to 0 outside."""
        if 0.25 <= active_ratio <= 0.85:
            return 100.0
        if active_ratio < 0.25:
            return max(0.0, 100.0 * active_ratio / 0.25)
        return max(0.0, 100.0 * (1.0 - active_ratio) / 0.15)

    @staticmethod
    def _snr_score(snr_db: float) -> float:
        """Full marks at >= 25 dB separation from the noise floor."""
        if snr_db >= 25.0:
            return 100.0
        return max(0.0, 100.0 * (snr_db + 5.0) / 30.0)


def get_voice_provider() -> VoiceAnalysisProvider:
    provider_name = settings.VOICE_ANALYSIS_PROVIDER or "disabled"
    if provider_name == "waveform":
        return WaveformVoiceAnalysisProvider()
    if provider_name == "fake":
        return FakeVoiceAnalysisProvider()
    return DisabledVoiceAnalysisProvider()


async def analyze_response_voice(
    provider: VoiceAnalysisProvider, media_paths: List[str]
) -> Optional[VoiceQualityResult]:
    """Average voice quality across all of a response's answer media files."""
    results = []
    for path in media_paths:
        if not path:
            continue
        result = await provider.analyze_audio(path)
        if result is not None:
            results.append(result)
    if not results:
        return None
    n = float(len(results))
    return VoiceQualityResult(
        voice_quality=round(sum(r.voice_quality for r in results) / n, 1)
    )


# Bounded in-process cache so repeated evaluations of the same media file do
# not re-run ffmpeg decoding. Keyed by path + file mtime so re-recording
# invalidates stale results.
_CACHE_MAX_ENTRIES = 128
_cache: "dict[str, tuple[str, float, VoiceQualityResult | None]]" = {}


def _cache_key(path: str) -> "tuple[str, float]":
    try:
        stat = os.stat(path)
        return (path, stat.st_mtime)
    except OSError:
        return (path, 0.0)


def _cache_get(path: str) -> Optional[VoiceQualityResult]:
    key = _cache_key(path)
    entry = _cache.get(key[0])
    if entry and entry[0] == key[1]:
        return entry[1]
    return None


def _cache_set(path: str, result: Optional[VoiceQualityResult]) -> None:
    if len(_cache) >= _CACHE_MAX_ENTRIES:
        _cache.clear()
    key = _cache_key(path)
    _cache[key[0]] = (key[1], result)
