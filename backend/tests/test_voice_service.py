"""
Tests for the voice quality analysis service provider abstraction
"""

from unittest.mock import patch

from app.services.voice_service import (
    DisabledVoiceAnalysisProvider,
    FakeVoiceAnalysisProvider,
    VoiceQualityResult,
    WaveformVoiceAnalysisProvider,
    analyze_response_voice,
    get_voice_provider,
)


class TestFakeVoiceAnalysisProvider:

    def test_provider_attributes(self):
        provider = FakeVoiceAnalysisProvider()
        assert provider.name == "fake"
        assert provider.version == "1.0.0"

    async def test_analyze_audio_returns_result(self):
        provider = FakeVoiceAnalysisProvider()
        result = await provider.analyze_audio("/tmp/test.webm")
        assert isinstance(result, VoiceQualityResult)
        assert 0.0 <= result.voice_quality <= 100.0


class TestDisabledVoiceAnalysisProvider:

    async def test_returns_none(self):
        provider = DisabledVoiceAnalysisProvider()
        assert await provider.analyze_audio("/tmp/test.webm") is None


class TestWaveformVoiceAnalysisProvider:

    def test_provider_attributes(self):
        provider = WaveformVoiceAnalysisProvider()
        assert provider.name == "waveform"
        assert provider.version == "1.0.0"

    async def test_missing_media_returns_none(self):
        provider = WaveformVoiceAnalysisProvider()
        assert await provider.analyze_audio("/tmp/nonexistent_media_xyz.webm") is None

    async def test_unreadable_media_returns_none(self, tmp_path):
        provider = WaveformVoiceAnalysisProvider()
        bogus = tmp_path / "bogus.webm"
        bogus.write_bytes(b"not a real media file")
        assert await provider.analyze_audio(str(bogus)) is None


class TestScoringHelpers:

    def test_level_score_bounds(self):
        provider = WaveformVoiceAnalysisProvider()
        assert provider._level_score(-20.0) == 100.0
        assert provider._level_score(-24.0) == 100.0
        assert provider._level_score(-10.0) == 100.0
        assert provider._level_score(-70.0) == 0.0
        assert 0.0 < provider._level_score(-40.0) < 100.0
        assert 0.0 < provider._level_score(-5.0) < 100.0

    def test_activity_score_bounds(self):
        provider = WaveformVoiceAnalysisProvider()
        assert provider._activity_score(0.5) == 100.0
        assert provider._activity_score(0.25) == 100.0
        assert provider._activity_score(0.85) == 100.0
        assert provider._activity_score(0.0) == 0.0
        assert provider._activity_score(1.0) == 0.0
        assert 0.0 < provider._activity_score(0.1) < 100.0

    def test_snr_score_bounds(self):
        provider = WaveformVoiceAnalysisProvider()
        assert provider._snr_score(30.0) == 100.0
        assert provider._snr_score(-10.0) == 0.0
        assert 0.0 < provider._snr_score(10.0) < 100.0

    def test_clipping_penalty_caps_quality(self, tmp_path):
        import shutil
        import struct

        import numpy as np
        import pytest

        if shutil.which("ffmpeg") is None:
            pytest.skip("ffmpeg binary not available")

        # Build a loud clipped wav and confirm the penalty path keeps score in bounds.
        provider = WaveformVoiceAnalysisProvider()

        sample_rate = 16000
        t = np.arange(sample_rate * 3) / sample_rate
        waveform = np.clip(4.0 * np.sin(2 * np.pi * 220 * t), -1.0, 1.0).astype(np.float32)
        raw = (waveform * np.iinfo(np.int16).max).astype(np.int16)

        import wave

        wav_path = tmp_path / "clipped.wav"
        with wave.open(str(wav_path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(sample_rate)
            handle.writeframes(raw.tobytes())

        result = provider._analyze_sync(str(wav_path))
        assert isinstance(result, VoiceQualityResult)
        assert 0.0 <= result.voice_quality <= 100.0


class TestGetVoiceProvider:

    def test_default_disabled(self):
        with patch("app.services.voice_service.settings.VOICE_ANALYSIS_PROVIDER", "disabled"):
            assert get_voice_provider().name == "disabled"

    def test_fake(self):
        with patch("app.services.voice_service.settings.VOICE_ANALYSIS_PROVIDER", "fake"):
            assert get_voice_provider().name == "fake"

    def test_waveform(self):
        with patch("app.services.voice_service.settings.VOICE_ANALYSIS_PROVIDER", "waveform"):
            assert get_voice_provider().name == "waveform"


class TestAnalyzeResponseVoice:

    async def test_averages_across_media(self):
        provider = FakeVoiceAnalysisProvider()
        result = await analyze_response_voice(provider, ["/a.webm", "/b.webm", ""])
        assert isinstance(result, VoiceQualityResult)
        assert result.voice_quality == 90.0

    async def test_returns_none_when_all_fail(self):
        provider = DisabledVoiceAnalysisProvider()
        assert await analyze_response_voice(provider, ["/a.webm"]) is None

    async def test_returns_none_for_empty_paths(self):
        provider = FakeVoiceAnalysisProvider()
        assert await analyze_response_voice(provider, []) is None
