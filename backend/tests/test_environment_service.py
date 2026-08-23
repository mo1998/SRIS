"""
Tests for the environment analysis service provider abstraction
"""

from unittest.mock import patch

from app.services.environment_service import (
    DisabledEnvironmentAnalysisProvider,
    EnvironmentQualityResult,
    FakeEnvironmentAnalysisProvider,
    OpenCVEnvironmentAnalysisProvider,
    analyze_response_environment,
    get_environment_provider,
)


class TestFakeEnvironmentAnalysisProvider:

    def test_provider_attributes(self):
        provider = FakeEnvironmentAnalysisProvider()
        assert provider.name == "fake"
        assert provider.version == "1.0.0"

    async def test_analyze_video_returns_result(self):
        provider = FakeEnvironmentAnalysisProvider()
        result = await provider.analyze_video("/tmp/test_video.webm")
        assert isinstance(result, EnvironmentQualityResult)
        assert 0.0 <= result.background_quality <= 100.0
        assert 0.0 <= result.face_visibility <= 100.0
        assert 0.0 <= result.lighting <= 100.0


class TestDisabledEnvironmentAnalysisProvider:

    async def test_returns_none(self):
        provider = DisabledEnvironmentAnalysisProvider()
        assert await provider.analyze_video("/tmp/test_video.webm") is None


class TestOpenCVEnvironmentAnalysisProvider:

    def test_provider_attributes(self):
        provider = OpenCVEnvironmentAnalysisProvider()
        assert provider.name == "opencv"
        assert provider.version == "1.0.0"

    async def test_missing_video_returns_none(self):
        provider = OpenCVEnvironmentAnalysisProvider()
        assert await provider.analyze_video("/tmp/nonexistent_video_xyz.webm") is None

    async def test_unreadable_video_returns_none(self, tmp_path):
        provider = OpenCVEnvironmentAnalysisProvider()
        bogus = tmp_path / "bogus.webm"
        bogus.write_bytes(b"not a real video")
        assert await provider.analyze_video(str(bogus)) is None

    async def test_missing_deps_returns_none(self, tmp_path):
        provider = OpenCVEnvironmentAnalysisProvider()
        fake_video = tmp_path / "fake.webm"
        fake_video.write_bytes(b"data")
        with patch.dict("sys.modules", {"cv2": None, "numpy": None}):
            assert await provider.analyze_video(str(fake_video)) is None

    def test_lighting_score_bounds(self):
        provider = OpenCVEnvironmentAnalysisProvider()
        assert provider._lighting_score(135.0) == 100.0
        assert provider._lighting_score(110.0) == 100.0
        assert provider._lighting_score(165.0) == 100.0
        assert provider._lighting_score(5.0) == 0.0
        assert provider._lighting_score(250.0) == 0.0
        mid_dark = provider._lighting_score(70.0)
        assert 0.0 < mid_dark < 100.0


class TestGetEnvironmentProvider:

    def test_default_disabled(self):
        with patch("app.services.environment_service.settings.ENVIRONMENT_ANALYSIS_PROVIDER", "disabled"):
            assert get_environment_provider().name == "disabled"

    def test_fake(self):
        with patch("app.services.environment_service.settings.ENVIRONMENT_ANALYSIS_PROVIDER", "fake"):
            assert get_environment_provider().name == "fake"

    def test_opencv(self):
        with patch("app.services.environment_service.settings.ENVIRONMENT_ANALYSIS_PROVIDER", "opencv"):
            assert get_environment_provider().name == "opencv"


class TestAnalyzeResponseEnvironment:

    async def test_averages_across_videos(self):
        provider = FakeEnvironmentAnalysisProvider()
        result = await analyze_response_environment(provider, ["/a.webm", "/b.webm", ""])
        assert isinstance(result, EnvironmentQualityResult)
        # Fake returns fixed values; averaging identical values is a no-op.
        assert result.background_quality == 88.0
        assert result.face_visibility == 92.0
        assert result.lighting == 85.0

    async def test_returns_none_when_all_fail(self):
        provider = DisabledEnvironmentAnalysisProvider()
        assert await analyze_response_environment(provider, ["/a.webm", "/b.webm"]) is None

    async def test_returns_none_for_empty_paths(self):
        provider = FakeEnvironmentAnalysisProvider()
        assert await analyze_response_environment(provider, []) is None
