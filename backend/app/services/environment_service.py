"""
Environment analysis service - background quality, face visibility, and
lighting metrics computed server-side from recorded interview videos.

Runs entirely on-premise with OpenCV (already a dependency of DeepFace):
  - face_visibility: share of sampled frames with a detected frontal face
  - lighting: mean frame luminance mapped to a 0-100 score (ideal range)
  - background_quality: combination of border-region clutter (edge density)
    and temporal luminance stability

The heavy dependencies (opencv/numpy) are imported lazily so the API server
does not pay the startup cost and tests without them still run.
"""

from dataclasses import dataclass
from typing import List, Optional
import asyncio
import logging
import os

logger = logging.getLogger(__name__)

from app.config import settings


@dataclass
class EnvironmentQualityResult:
    background_quality: float
    face_visibility: float
    lighting: float


class EnvironmentAnalysisProvider:
    name: str = "none"
    version: str = "1.0.0"

    async def analyze_video(self, video_path: str) -> Optional[EnvironmentQualityResult]:
        raise NotImplementedError


class DisabledEnvironmentAnalysisProvider(EnvironmentAnalysisProvider):
    name = "disabled"

    async def analyze_video(self, video_path: str) -> Optional[EnvironmentQualityResult]:
        return None


class FakeEnvironmentAnalysisProvider(EnvironmentAnalysisProvider):
    """Deterministic provider used in tests and fallback scenarios."""

    name = "fake"
    version = "1.0.0"

    async def analyze_video(self, video_path: str) -> Optional[EnvironmentQualityResult]:
        return EnvironmentQualityResult(
            background_quality=88.0,
            face_visibility=92.0,
            lighting=85.0,
        )


class OpenCVEnvironmentAnalysisProvider(EnvironmentAnalysisProvider):
    name = "opencv"
    version = "1.0.0"

    # Ideal 8-bit mean-luminance window; full marks inside, linear falloff outside.
    LIGHTING_IDEAL_MIN = 110.0
    LIGHTING_IDEAL_MAX = 165.0
    LIGHTING_FLOOR_DARK = 30.0
    LIGHTING_CEILING_BRIGHT = 235.0

    async def analyze_video(self, video_path: str) -> Optional[EnvironmentQualityResult]:
        if not video_path or not os.path.exists(video_path):
            logger.info("Environment analysis skipped: video file not found (%s)", video_path)
            return None

        cached = _cache_get(video_path)
        if cached is not None:
            return cached

        timeout = max(1, settings.ENVIRONMENT_ANALYSIS_TIMEOUT_SECONDS)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._analyze_video_sync, video_path),
                timeout=timeout,
            )
            _cache_set(video_path, result)
            return result
        except asyncio.TimeoutError:
            logger.warning("Environment analysis timed out after %ss: %s", timeout, video_path)
            return None
        except Exception as exc:
            logger.warning("Environment analysis failed: %s", exc)
            return None

    def _analyze_video_sync(self, video_path: str) -> Optional[EnvironmentQualityResult]:
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            logger.warning("OpenCV not installed; environment analysis unavailable: %s", exc)
            return None

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            logger.warning("Cannot open video for environment analysis: %s", video_path)
            return None

        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        sample_seconds = max(0.5, float(settings.ENVIRONMENT_FRAME_SAMPLE_SECONDS))
        frame_interval = max(1, int(round(fps * sample_seconds)))
        max_frames = max(1, settings.ENVIRONMENT_MAX_FRAMES)

        cascade = self._load_face_cascade(cv2)
        frame_count = 0
        face_frames = 0
        luminances: List[float] = []
        border_edge_ratios: List[float] = []

        frame_idx = 0
        while frame_count < max_frames:
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, frame = cap.read()
            if not ok:
                break
            frame_idx += frame_interval
            frame_count += 1

            scale = 480.0 / max(frame.shape[0], frame.shape[1])
            if scale < 1.0:
                frame = cv2.resize(frame, None, fx=scale, fy=scale)
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

            luminances.append(float(np.mean(gray)))

            # Border-band edge density: cluttered/busy backgrounds produce many
            # contours near the frame edges, away from the subject in the center.
            bh, bw = gray.shape
            band_h, band_w = max(1, int(bh * 0.22)), max(1, int(bw * 0.18))
            border = np.ones((bh, bw), dtype=bool)
            border[band_h:bh - band_h, band_w:bw - band_w] = False
            edges = cv2.Canny(gray, 80, 160)
            border_edge_ratios.append(float(np.count_nonzero(edges[border])) / float(np.count_nonzero(border)))

            if cascade is not None:
                faces = cascade.detectMultiScale(
                    gray, scaleFactor=1.1, minNeighbors=5,
                    minSize=(int(bw * 0.10), int(bh * 0.10)),
                )
                if len(faces) > 0:
                    face_frames += 1

        cap.release()

        if frame_count == 0:
            logger.info("No frames extracted from %s", video_path)
            return None

        mean_lum = float(np.mean(luminances))
        lighting = self._lighting_score(mean_lum)

        lum_std = float(np.std(luminances)) if len(luminances) > 1 else 0.0
        stability = max(0.0, 100.0 - lum_std * 4.0)
        avg_clutter = float(np.mean(border_edge_ratios))
        clutter_score = max(0.0, 100.0 - avg_clutter * 350.0)
        background = round(0.65 * clutter_score + 0.35 * stability, 1)

        face_visibility = round(100.0 * face_frames / frame_count, 1)

        return EnvironmentQualityResult(
            background_quality=max(0.0, min(100.0, background)),
            face_visibility=face_visibility,
            lighting=round(max(0.0, min(100.0, lighting)), 1),
        )

    def _lighting_score(self, mean_lum: float) -> float:
        if self.LIGHTING_IDEAL_MIN <= mean_lum <= self.LIGHTING_IDEAL_MAX:
            return 100.0
        if mean_lum < self.LIGHTING_IDEAL_MIN:
            span = max(1.0, self.LIGHTING_IDEAL_MIN - self.LIGHTING_FLOOR_DARK)
            return max(0.0, 100.0 * (mean_lum - self.LIGHTING_FLOOR_DARK) / span)
        span = max(1.0, self.LIGHTING_CEILING_BRIGHT - self.LIGHTING_IDEAL_MAX)
        return max(0.0, 100.0 * (self.LIGHTING_CEILING_BRIGHT - mean_lum) / span)

    @staticmethod
    def _load_face_cascade(cv2):
        try:
            cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
            detector = cv2.CascadeClassifier(cascade_path)
            if detector.empty():
                logger.warning("Face cascade failed to load from %s", cascade_path)
                return None
            return detector
        except Exception as exc:
            logger.warning("Face cascade unavailable (%s); face visibility will read 0", exc)
            return None


def get_environment_provider() -> EnvironmentAnalysisProvider:
    provider_name = settings.ENVIRONMENT_ANALYSIS_PROVIDER or "disabled"
    if provider_name == "opencv":
        return OpenCVEnvironmentAnalysisProvider()
    if provider_name == "fake":
        return FakeEnvironmentAnalysisProvider()
    return DisabledEnvironmentAnalysisProvider()


async def analyze_response_environment(
    provider: EnvironmentAnalysisProvider, video_paths: List[str]
) -> Optional[EnvironmentQualityResult]:
    """Average environment metrics across all of a response's answer videos."""
    results = []
    for path in video_paths:
        if not path:
            continue
        result = await provider.analyze_video(path)
        if result is not None:
            results.append(result)
    if not results:
        return None
    n = float(len(results))
    return EnvironmentQualityResult(
        background_quality=round(sum(r.background_quality for r in results) / n, 1),
        face_visibility=round(sum(r.face_visibility for r in results) / n, 1),
        lighting=round(sum(r.lighting for r in results) / n, 1),
    )


# Bounded in-process cache so repeated evaluations of the same video file do not
# re-run frame sampling. Keyed by path + file mtime so re-recording invalidates
# stale results.
_CACHE_MAX_ENTRIES = 128
_cache: "dict[str, tuple[str, float, EnvironmentQualityResult | None]]" = {}


def _cache_key(path: str) -> "tuple[str, float]":
    try:
        stat = os.stat(path)
        return (path, stat.st_mtime)
    except OSError:
        return (path, 0.0)


def _cache_get(path: str) -> Optional[EnvironmentQualityResult]:
    key = _cache_key(path)
    entry = _cache.get(key[0])
    if entry and entry[0] == key[1]:
        return entry[1]
    return None


def _cache_set(path: str, result: Optional[EnvironmentQualityResult]) -> None:
    if len(_cache) >= _CACHE_MAX_ENTRIES:
        _cache.clear()
    key = _cache_key(path)
    _cache[key[0]] = (key[1], result)
