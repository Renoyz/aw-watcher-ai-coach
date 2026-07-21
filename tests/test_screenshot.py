"""Tests for screenshot module.

These tests mock image capture to avoid actually taking screenshots.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from aw_coach.screenshot import (
    ScreenshotTrigger,
    VisionActivityResult,
    _reset_screenshot_environment_cache,
    capture_and_analyze,
    classify_content_type,
    compute_brightness,
    compute_diff_ratio,
    prepare_screenshot_environment,
)
from aw_coach.vision import VisionRequestError


class TestClassifyContentType:
    def test_static(self):
        assert classify_content_type(0.01) == "static"
        assert classify_content_type(0.029) == "static"

    def test_scrolling(self):
        assert classify_content_type(0.05) == "scrolling"
        assert classify_content_type(0.15) == "scrolling"

    def test_video(self):
        assert classify_content_type(0.25) == "video"
        assert classify_content_type(0.40) == "video"

    def test_major_change(self):
        assert classify_content_type(0.60) == "major_change"
        assert classify_content_type(0.99) == "major_change"


class TestComputeBrightness:
    def test_black_image(self):
        from PIL import Image

        img = Image.new("RGB", (100, 100), color=(0, 0, 0))
        assert compute_brightness(img) == 0.0

    def test_white_image(self):
        from PIL import Image

        img = Image.new("RGB", (100, 100), color=(255, 255, 255))
        assert compute_brightness(img) == 1.0

    def test_gray_image(self):
        from PIL import Image

        img = Image.new("RGB", (100, 100), color=(128, 128, 128))
        bright = compute_brightness(img)
        assert 0.49 < bright < 0.51


class TestComputeDiffRatio:
    def test_identical(self):
        from PIL import Image

        img = Image.new("RGB", (100, 100), color=(128, 128, 128))
        assert compute_diff_ratio(img, img) == 0.0

    def test_completely_different(self):
        from PIL import Image

        img1 = Image.new("RGB", (100, 100), color=(0, 0, 0))
        img2 = Image.new("RGB", (100, 100), color=(255, 255, 255))
        diff = compute_diff_ratio(img1, img2)
        assert diff > 0.9

    def test_slightly_different(self):
        from PIL import Image

        img1 = Image.new("RGB", (100, 100), color=(128, 128, 128))
        img2 = Image.new("RGB", (100, 100), color=(130, 130, 130))
        diff = compute_diff_ratio(img1, img2)
        assert 0.0 < diff < 0.1


class TestScreenshotEnvironment:
    def test_auto_restores_missing_process_environment_from_systemd(
        self, tmp_path, monkeypatch
    ):
        authority = tmp_path / "Xauthority"
        authority.write_text("cookie", encoding="utf-8")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setattr("aw_coach.screenshot.shutil.which", lambda name: "/bin/systemctl")
        runner = Mock(
            returncode=0,
            stdout=f"IGNORED=secret\nDISPLAY=:9\nXAUTHORITY={authority}\n",
            stderr="",
        )
        monkeypatch.setattr("aw_coach.screenshot.subprocess.run", Mock(return_value=runner))
        _reset_screenshot_environment_cache()

        status = prepare_screenshot_environment(source="auto")

        assert status.ready is True
        assert status.source == "systemd"
        assert status.display == ":9"
        assert status.xauthority == str(authority)
        assert status.changed is True
        assert os.environ["DISPLAY"] == ":9"
        assert os.environ["XAUTHORITY"] == str(authority)

    def test_process_source_does_not_query_systemd(self, tmp_path, monkeypatch):
        authority = tmp_path / "Xauthority"
        authority.write_text("cookie", encoding="utf-8")
        monkeypatch.setenv("DISPLAY", ":2")
        monkeypatch.setenv("XAUTHORITY", str(authority))
        run = Mock()
        monkeypatch.setattr("aw_coach.screenshot.subprocess.run", run)
        _reset_screenshot_environment_cache()

        status = prepare_screenshot_environment(source="process")

        assert status.ready is True
        assert status.source == "process"
        assert status.changed is False
        run.assert_not_called()

    def test_forced_auto_refresh_replaces_stale_process_values(
        self, tmp_path, monkeypatch
    ):
        old_authority = tmp_path / "old.Xauthority"
        new_authority = tmp_path / "new.Xauthority"
        old_authority.write_text("old", encoding="utf-8")
        new_authority.write_text("new", encoding="utf-8")
        monkeypatch.setenv("DISPLAY", ":1")
        monkeypatch.setenv("XAUTHORITY", str(old_authority))
        monkeypatch.setattr("aw_coach.screenshot.shutil.which", lambda name: "/bin/systemctl")
        result = Mock(
            returncode=0,
            stdout=f"DISPLAY=:0\nXAUTHORITY={new_authority}\n",
            stderr="",
        )
        monkeypatch.setattr(
            "aw_coach.screenshot.subprocess.run", Mock(return_value=result)
        )
        _reset_screenshot_environment_cache()

        status = prepare_screenshot_environment(
            source="auto", force_refresh=True
        )

        assert status.ready is True
        assert status.display == ":0"
        assert status.xauthority == str(new_authority)
        assert status.changed is True

    def test_explicit_source_reports_missing_authority(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

        status = prepare_screenshot_environment(
            source="explicit",
            display=":7",
            xauthority=str(tmp_path / "missing.Xauthority"),
            apply=False,
        )

        assert status.ready is False
        assert status.error_code == "xauthority_missing"


class TestScreenshotTrigger:
    def _make_state(self, mode, risk, block_min=0, app="Code", title="test"):
        from aw_coach.enriched_state import SemanticWorkState

        return SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app=app,
            current_title=title,
            likely_mode=mode,
            risk_level=risk,
            active_block_minutes=block_min,
        )

    def test_no_trigger_normal(self):
        trigger = ScreenshotTrigger()
        state = self._make_state("coding", "normal", block_min=5)
        should, reason = trigger.should_capture(state)
        assert not should
        assert reason == "no_trigger"

    def test_trigger_unknown_long(self):
        trigger = ScreenshotTrigger()
        state = self._make_state("unknown", "normal", block_min=15)
        should, reason = trigger.should_capture(state)
        assert should
        assert "unknown" in reason

    def test_trigger_stuck_long(self):
        trigger = ScreenshotTrigger()
        state = self._make_state("debugging", "stuck", block_min=25)
        should, reason = trigger.should_capture(state)
        assert should
        assert "stuck" in reason

    def test_skip_sensitive_title(self):
        trigger = ScreenshotTrigger()
        state = self._make_state("browsing", "normal", title="Login Page")
        should, reason = trigger.should_capture(state)
        assert not should
        assert reason == "sensitive_title"

    def test_rate_limit(self):
        trigger = ScreenshotTrigger()
        now = datetime.now(timezone.utc).astimezone()
        # Fill history to max
        for i in range(20):
            trigger.record_capture(now, "Code", "test")
        state = self._make_state("unknown", "normal", block_min=15)
        should, reason = trigger.should_capture(state)
        assert not should
        assert "rate_limit" in reason

    def test_cooldown(self):
        trigger = ScreenshotTrigger()
        now = datetime.now(timezone.utc).astimezone()
        trigger.record_capture(now, "Code", "test")
        state = self._make_state("unknown", "normal", block_min=15)
        should, reason = trigger.should_capture(state)
        assert not should
        assert reason == "cooldown"

    def test_periodic_capture_uses_configured_interval(self):
        trigger = ScreenshotTrigger()
        now = datetime.now(timezone.utc).astimezone()
        state = self._make_state("coding", "normal", block_min=1)

        should, reason = trigger.should_capture_periodic(
            state,
            now,
            interval_minutes=10,
            max_per_hour=6,
            max_per_day=72,
        )
        assert should
        assert reason == "periodic_10min"

        trigger.record_capture(now, "Code", "test")
        later = now + timedelta(minutes=9)
        should, reason = trigger.should_capture_periodic(
            state,
            later,
            interval_minutes=10,
            max_per_hour=6,
            max_per_day=72,
        )
        assert not should
        assert reason == "periodic_interval"

    def test_periodic_capture_respects_configured_rate_limit(self):
        trigger = ScreenshotTrigger()
        now = datetime.now(timezone.utc).astimezone()
        state = self._make_state("coding", "normal", block_min=1)
        for minutes_ago in (50, 40, 30, 20, 10, 1):
            trigger.record_capture(now - timedelta(minutes=minutes_ago), "Code", "test")

        should, reason = trigger.should_capture_periodic(
            state,
            now,
            interval_minutes=0,
            max_per_hour=6,
            max_per_day=72,
        )

        assert not should
        assert reason == "rate_limit_hour"


class TestCaptureAndAnalyze:
    @patch("aw_coach.screenshot.extract_text")
    @patch("aw_coach.screenshot.capture_screen")
    def test_static_duplicate_skips_ocr_and_remote_vision(
        self, mock_capture, mock_extract_text
    ):
        from PIL import Image

        from aw_coach.enriched_state import SemanticWorkState

        image = Image.new("RGB", (100, 100), color=(128, 128, 128))
        mock_capture.return_value = image
        analyzer = Mock()
        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="coding",
            risk_level="normal",
            active_block_minutes=1,
        )

        result, reference = capture_and_analyze(
            state,
            ScreenshotTrigger(),
            previous_image=image,
            scheduled=True,
            min_diff_ratio=0.02,
            vision_analyzer=analyzer,
            consent_granted=True,
        )

        assert result is None
        assert reference is not None
        mock_extract_text.assert_not_called()
        analyzer.analyze_image.assert_not_called()

    @patch("aw_coach.screenshot.capture_screen")
    @patch("aw_coach.screenshot._is_tesseract_available")
    def test_successful_capture_no_ocr(self, mock_tesseract, mock_capture):
        from PIL import Image

        mock_tesseract.return_value = False
        img = Image.new("RGB", (100, 100), color=(128, 128, 128))
        mock_capture.return_value = img

        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger()

        result, img = capture_and_analyze(state, trigger, consent_granted=True)
        assert result is not None
        assert img is not None
        assert result.diff_ratio == 1.0  # no previous image
        assert result.content_type == "major_change"
        assert result.ocr_text is None  # tesseract unavailable
        assert result.brightness == 0.5

    @patch("aw_coach.screenshot.capture_screen")
    def test_capture_failed(self, mock_capture):
        mock_capture.return_value = None

        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger()

        result, img = capture_and_analyze(state, trigger, consent_granted=True)
        assert result is None
        assert img is None

    @patch("aw_coach.screenshot.capture_screen")
    @patch("aw_coach.screenshot._is_tesseract_available")
    def test_capture_runs_vision_analyzer_when_provided(self, mock_tesseract, mock_capture):
        from PIL import Image

        persisted_statuses = []

        class FakeVisionAnalyzer:
            def analyze_image(self, image):
                assert image.size == (100, 100)
                assert persisted_statuses == ["pending"]
                return VisionActivityResult(
                    activity="editing tests",
                    category="开发",
                    summary="用户正在编辑测试文件",
                    task_label="测试视觉时间线",
                    project_hint="aw-coach",
                    visible_text=["pytest"],
                    ui_entities=["VS Code"],
                    confidence=0.86,
                    concerns=[],
                )

        mock_tesseract.return_value = False
        mock_capture.return_value = Image.new("RGB", (100, 100), color=(128, 128, 128))

        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="coding",
            risk_level="normal",
            active_block_minutes=1,
        )
        trigger = ScreenshotTrigger()

        def persist_pending(local_result):
            local_result.vision_status = "pending"
            persisted_statuses.append(local_result.vision_status)

        result, _img = capture_and_analyze(
            state,
            trigger,
            scheduled=True,
            interval_minutes=10,
            max_per_hour=6,
            max_per_day=72,
            vision_analyzer=FakeVisionAnalyzer(),
            on_local_result=persist_pending,
            consent_granted=True,
        )

        assert result is not None
        assert persisted_statuses == ["pending"]
        assert result.vision is not None
        assert result.vision.summary == "用户正在编辑测试文件"
        assert result.vision_status == "ok"

    @patch("aw_coach.screenshot.capture_screen")
    @patch("aw_coach.screenshot._is_tesseract_available")
    def test_capture_persists_structured_vision_failure(
        self, mock_tesseract, mock_capture
    ):
        from PIL import Image

        from aw_coach.enriched_state import SemanticWorkState

        class FailingVisionAnalyzer:
            def analyze_image(self, _image):
                raise VisionRequestError(
                    "timeout",
                    latency_ms=90012,
                    request_id="request-timeout",
                )

        mock_tesseract.return_value = False
        mock_capture.return_value = Image.new(
            "RGB", (100, 100), color=(128, 128, 128)
        )
        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="coding",
            risk_level="normal",
            active_block_minutes=1,
        )

        result, _image = capture_and_analyze(
            state,
            ScreenshotTrigger(),
            scheduled=True,
            vision_analyzer=FailingVisionAnalyzer(),
            consent_granted=True,
        )

        assert result is not None
        assert result.vision_status == "failed"
        assert result.vision_error_code == "timeout"
        assert result.vision_latency_ms == 90012
        assert result.vision_request_id == "request-timeout"

    @patch("aw_coach.screenshot.capture_screen")
    def test_capture_skipped_without_consent(self, mock_capture):
        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )

        result, img = capture_and_analyze(
            state, ScreenshotTrigger(), consent_granted=False
        )

        assert result is None
        assert img is None
        mock_capture.assert_not_called()

    @patch("aw_coach.screenshot.capture_screen")
    def test_capture_default_consent_read_fails_closed(self, mock_capture):
        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )

        with patch(
            "aw_coach.screenshot.load_config",
            side_effect=RuntimeError("config unreadable"),
        ):
            result, img = capture_and_analyze(state, ScreenshotTrigger())

        assert result is None
        assert img is None
        mock_capture.assert_not_called()

    @patch("aw_coach.screenshot.capture_screen")
    @patch("aw_coach.screenshot._is_tesseract_available")
    def test_capture_default_consent_read_allows_granted_config(
        self, mock_tesseract, mock_capture
    ):
        from PIL import Image

        from aw_coach.config import (
            CURRENT_SCREENSHOT_CONSENT_VERSION,
            Config,
            ScreenshotConfig,
        )
        from aw_coach.enriched_state import SemanticWorkState

        mock_tesseract.return_value = False
        mock_capture.return_value = Image.new("RGB", (100, 100), color=(128, 128, 128))
        granted = Config(
            screenshot=ScreenshotConfig(
                enabled=True,
                consent_version=CURRENT_SCREENSHOT_CONSENT_VERSION,
            )
        )
        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )

        with patch("aw_coach.screenshot.load_config", return_value=granted):
            result, img = capture_and_analyze(state, ScreenshotTrigger())

        assert result is not None
        assert img is not None
        mock_capture.assert_called_once()


class TestScreenshotConfig:
    def test_disabled_config(self):
        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger(enabled=False)
        should, reason = trigger.should_capture(state)
        assert not should
        assert reason == "disabled"

    def test_blocklist_app(self):
        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="1Password",
            current_title="vault",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger(blocklist_apps=["1password", "keepass"])
        should, reason = trigger.should_capture(state)
        assert not should
        assert reason == "blocklist_app"

    def test_rule_skip_screenshot(self):
        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="1Password",
            current_title="vault",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger()
        should, reason = trigger.should_capture(state, rule_skip_screenshot=True)
        assert not should
        assert reason == "rule_skip"

    def test_same_title_uses_state_history(self):
        from aw_coach.enriched_state import SemanticWorkState

        trigger = ScreenshotTrigger()
        now = datetime.now(timezone.utc).astimezone()
        # Feed 35 minutes of same-title state history without any captures
        for i in range(35):
            t = now - timedelta(minutes=34 - i)
            trigger.record_state(t, "Chrome", "GitHub")
        state = SemanticWorkState(
            updated_at=now,
            current_app="Chrome",
            current_title="GitHub",
            likely_mode="coding",
            risk_level="normal",
            active_block_minutes=5,
        )
        should, reason = trigger.should_capture(state)
        assert should
        assert "same_title" in reason

    def test_no_double_capture(self):
        from unittest.mock import MagicMock, patch

        from aw_coach.enriched_state import SemanticWorkState

        state = SemanticWorkState(
            updated_at=datetime.now(timezone.utc).astimezone(),
            current_app="Code",
            current_title="test",
            likely_mode="unknown",
            risk_level="normal",
            active_block_minutes=15,
        )
        trigger = ScreenshotTrigger()
        mock_img = MagicMock()
        with patch("aw_coach.screenshot.capture_screen") as mock_capture:
            mock_capture.return_value = mock_img
            result, img = capture_and_analyze(state, trigger, consent_granted=True)
            assert result is not None
            # Privacy: returned image is a downsampled diff reference,
            # not the original full-resolution capture
            assert img is not None
            # capture_screen should be called exactly once inside capture_and_analyze
            assert mock_capture.call_count == 1
