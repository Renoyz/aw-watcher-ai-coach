"""Lightweight screenshot analysis module.

Strategy:
    - Capture screen only when trigger conditions are met
    - Core analysis: frame-to-frame difference detection (pure Pillow, zero deps)
    - Optional enhancement: OCR via tesseract (only if installed)
    - Store only analysis results, discard image immediately
    - Respect privacy: skip sensitive apps/URLs

What it tells you without OCR:
    - Difference ratio 0-3%   → user is reading static content (doc, image)
    - Difference ratio 3-20%  → user is scrolling / typing
    - Difference ratio 20-50% → user is watching video / animation
    - Difference ratio > 50%  → major context switch or full-screen change

Trigger rules:
    1. unknown mode > 10 min
    2. stuck risk + block > 20 min
    3. same window title > 30 min
    Max 5/hour, 20/day.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional, Set, Tuple, cast

from aw_coach.config import load_config
from aw_coach.vision import VisionActivityResult, VisionRequestError

if TYPE_CHECKING:
    from PIL import Image

# ---------------------------------------------------------------------------
# Auto-configure local tesseract (bundled with project)
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).parent.parent.parent
_LOCAL_TESSERACT = _PROJECT_ROOT / ".local" / "bin" / "tesseract"
_LOCAL_TESSDATA = _PROJECT_ROOT / ".local" / "share" / "tessdata"

if _LOCAL_TESSERACT.exists():
    os.environ.setdefault("TESSDATA_PREFIX", str(_LOCAL_TESSDATA))
    try:
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = str(_LOCAL_TESSERACT)
    except ImportError:
        pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configurable constants
# ---------------------------------------------------------------------------

MAX_PER_HOUR = 5
MAX_PER_DAY = 20

# Trigger thresholds
UNKNOWN_THRESHOLD_MIN = 10
STUCK_BLOCK_THRESHOLD_MIN = 20
SAME_TITLE_THRESHOLD_MIN = 30

# Apps to always skip (privacy-sensitive)
_SENSITIVE_APPS: Set[str] = set()
_SENSITIVE_TITLE_KEYWORDS = {
    "密码", "password", "login", "登录", "网银", "bank",
    "支付宝", "alipay", "微信钱包", "微信支付",
    "vpn", "ssh key", "private key", "token",
}

# OCR text length limits
MIN_OCR_LENGTH = 10
MAX_OCR_LENGTH = 2000

# Difference ratio thresholds for classification
DIFF_STATIC = 0.03       # 0-3%
DIFF_SCROLLING = 0.20    # 3-20%
DIFF_VIDEO = 0.50        # 20-50%


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class ScreenshotAnalysisResult:
    captured_at: datetime
    app: str
    title: str
    diff_ratio: float          # 0.0-1.0, pixel difference from previous capture
    content_type: str          # static / scrolling / video / major_change
    brightness: float          # 0.0-1.0, average brightness
    ocr_text: Optional[str]    # None if tesseract unavailable or disabled
    trigger_reason: str
    vision: Optional[VisionActivityResult] = None
    vision_status: str = ""
    vision_error_code: str = ""
    vision_http_status: Optional[int] = None
    vision_latency_ms: Optional[int] = None
    vision_request_id: str = ""


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

class ScreenshotCaptureError(Exception):
    pass


def _capture_screen_mss() -> Optional["Image.Image"]:
    """Capture primary monitor using mss (fast, cross-platform)."""
    try:
        import mss
        from PIL import Image

        with mss.mss() as sct:
            monitor = sct.monitors[1]  # primary monitor
            screenshot = sct.grab(monitor)
            return Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
    except Exception as e:
        logger.debug(f"mss capture failed: {e}")
        return None


def _capture_screen_pil() -> Optional["Image.Image"]:
    """Fallback: capture using PIL.ImageGrab."""
    try:
        from PIL import ImageGrab

        return ImageGrab.grab()
    except Exception as e:
        logger.debug(f"PIL capture failed: {e}")
        return None


def capture_screen() -> Optional["Image.Image"]:
    """Capture screen, trying mss first then PIL fallback."""
    img = _capture_screen_mss()
    if img is not None:
        return img
    return _capture_screen_pil()


# ---------------------------------------------------------------------------
# Analysis: difference detection (zero-dependency core)
# ---------------------------------------------------------------------------

def _resize_for_comparison(
    image: "Image.Image",
    size: Tuple[int, int] = (320, 180),
) -> "Image.Image":
    """Resize image to small size for fast comparison."""
    return image.convert("L").resize(size)


def _flattened_pixels(image: "Image.Image") -> List[int]:
    """Read pixels without Pillow 14's deprecated ``getdata`` path."""
    getter = getattr(image, "get_flattened_data", None)
    return cast(List[int], list(getter() if getter is not None else image.getdata()))


def compute_diff_ratio(
    current: "Image.Image",
    previous: "Image.Image",
) -> float:
    """Compute pixel difference ratio between two screenshots.

    Returns 0.0 (identical) to 1.0 (completely different).
    """
    try:
        cur_small = _resize_for_comparison(current)
        prev_small = _resize_for_comparison(previous)

        cur_pixels = _flattened_pixels(cur_small)
        prev_pixels = _flattened_pixels(prev_small)

        if len(cur_pixels) != len(prev_pixels):
            return 1.0

        total_diff = 0
        max_possible = 255 * len(cur_pixels)
        for a, b in zip(cur_pixels, prev_pixels):
            total_diff += abs(a - b)

        return min(1.0, total_diff / max_possible) if max_possible > 0 else 0.0
    except Exception as e:
        logger.debug(f"Diff computation failed: {e}")
        return 1.0


def classify_content_type(diff_ratio: float) -> str:
    """Classify screen content based on difference ratio."""
    if diff_ratio < DIFF_STATIC:
        return "static"
    if diff_ratio < DIFF_SCROLLING:
        return "scrolling"
    if diff_ratio < DIFF_VIDEO:
        return "video"
    return "major_change"


def compute_brightness(image: "Image.Image") -> float:
    """Compute average brightness (0.0 = black, 1.0 = white)."""
    try:
        gray = image.convert("L")
        pixels = _flattened_pixels(gray)
        return sum(pixels) / (255.0 * len(pixels)) if pixels else 0.5
    except Exception:
        return 0.5


# ---------------------------------------------------------------------------
# Optional: OCR
# ---------------------------------------------------------------------------

_tesseract_available: Optional[bool] = None


def _is_tesseract_available() -> bool:
    """Check if tesseract command is available."""
    global _tesseract_available
    if _tesseract_available is not None:
        return _tesseract_available
    try:
        import pytesseract

        pytesseract.get_tesseract_version()
        _tesseract_available = True
    except Exception:
        _tesseract_available = False
    return _tesseract_available


def extract_text(image: "Image.Image") -> Optional[str]:
    """Run OCR on image if tesseract is available.

    Returns extracted text or None if tesseract unavailable.
    """
    if not _is_tesseract_available():
        return None

    try:
        import pytesseract

        # Downscale large images to speed up OCR
        max_dim = 1920
        w, h = image.size
        if w > max_dim or h > max_dim:
            ratio = max_dim / max(w, h)
            image = image.resize((int(w * ratio), int(h * ratio)))

        extracted = pytesseract.image_to_string(image, lang="chi_sim+eng")
        if not isinstance(extracted, str):
            return None
        text = extracted.strip()
        if len(text) < MIN_OCR_LENGTH:
            return None
        return text[:MAX_OCR_LENGTH]
    except Exception as e:
        logger.warning(f"OCR failed: {e}")
        return None


# ---------------------------------------------------------------------------
# Trigger logic
# ---------------------------------------------------------------------------

class ScreenshotTrigger:
    """Decide whether to capture a screenshot based on current state and history."""

    def __init__(
        self,
        enabled: bool = True,
        blocklist_apps: Optional[List[str]] = None,
    ) -> None:
        self.enabled = enabled
        self.blocklist_apps: Set[str] = set(
            (a.lower() for a in (blocklist_apps or []))
        )
        self._history: List[Tuple[datetime, str, str]] = []
        self._state_history: List[Tuple[datetime, str, str]] = []
        self._last_capture_at: Optional[datetime] = None

    def should_capture(
        self,
        state,  # SemanticWorkState
        now: Optional[datetime] = None,
        rule_skip_screenshot: bool = False,
    ) -> Tuple[bool, str]:
        """Return (should_capture, reason)."""
        if now is None:
            now = datetime.now(timezone.utc).astimezone()

        if not self.enabled:
            return False, "disabled"

        if rule_skip_screenshot:
            return False, "rule_skip"

        # Privacy: skip sensitive apps
        app_lower = state.current_app.lower()
        title_lower = state.current_title.lower()
        if app_lower in _SENSITIVE_APPS:
            return False, "sensitive_app"
        if app_lower in self.blocklist_apps:
            return False, "blocklist_app"
        for kw in _SENSITIVE_TITLE_KEYWORDS:
            if kw.lower() in title_lower:
                return False, "sensitive_title"

        # Rate limiting
        if self._last_capture_at:
            hour_ago = now - timedelta(hours=1)
            day_ago = now - timedelta(days=1)
            captures_last_hour = sum(1 for t, _, _ in self._history if t > hour_ago)
            captures_last_day = sum(1 for t, _, _ in self._history if t > day_ago)
            if captures_last_hour >= MAX_PER_HOUR:
                return False, "rate_limit_hour"
            if captures_last_day >= MAX_PER_DAY:
                return False, "rate_limit_day"

        # Cooldown: at least 2 minutes between captures
        if self._last_capture_at and (now - self._last_capture_at).total_seconds() < 120:
            return False, "cooldown"

        # Trigger 1: unknown mode for too long
        if state.likely_mode == "unknown" and state.active_block_minutes >= UNKNOWN_THRESHOLD_MIN:
            return True, f"unknown_{state.active_block_minutes}min"

        # Trigger 2: stuck for too long
        if state.risk_level == "stuck" and state.active_block_minutes >= STUCK_BLOCK_THRESHOLD_MIN:
            return True, f"stuck_{state.active_block_minutes}min"

        # Trigger 3: same title for too long (static content like video/image)
        same_title_min = self._same_title_duration_min(now, state.current_title)
        if same_title_min >= SAME_TITLE_THRESHOLD_MIN:
            return True, f"same_title_{same_title_min}min"

        return False, "no_trigger"

    def should_capture_periodic(
        self,
        state,
        now: Optional[datetime] = None,
        *,
        interval_minutes: int = 10,
        max_per_hour: int = MAX_PER_HOUR,
        max_per_day: int = MAX_PER_DAY,
        rule_skip_screenshot: bool = False,
    ) -> Tuple[bool, str]:
        """Return (should_capture, reason) for low-frequency scheduled capture."""
        if now is None:
            now = datetime.now(timezone.utc).astimezone()

        base_ok, base_reason = self._base_capture_allowed(
            state,
            now,
            rule_skip_screenshot=rule_skip_screenshot,
            max_per_hour=max_per_hour,
            max_per_day=max_per_day,
        )
        if not base_ok:
            return False, base_reason

        interval_minutes = max(0, int(interval_minutes))
        if self._last_capture_at and interval_minutes > 0:
            elapsed = (now - self._last_capture_at).total_seconds()
            if elapsed < interval_minutes * 60:
                return False, "periodic_interval"

        return True, f"periodic_{interval_minutes}min"

    def _base_capture_allowed(
        self,
        state,
        now: datetime,
        *,
        rule_skip_screenshot: bool,
        max_per_hour: int,
        max_per_day: int,
    ) -> Tuple[bool, str]:
        if not self.enabled:
            return False, "disabled"

        if rule_skip_screenshot:
            return False, "rule_skip"

        app_lower = state.current_app.lower()
        title_lower = state.current_title.lower()
        if app_lower in _SENSITIVE_APPS:
            return False, "sensitive_app"
        if app_lower in self.blocklist_apps:
            return False, "blocklist_app"
        for kw in _SENSITIVE_TITLE_KEYWORDS:
            if kw.lower() in title_lower:
                return False, "sensitive_title"

        hour_ago = now - timedelta(hours=1)
        day_ago = now - timedelta(days=1)
        captures_last_hour = sum(1 for t, _, _ in self._history if t > hour_ago)
        captures_last_day = sum(1 for t, _, _ in self._history if t > day_ago)
        if captures_last_hour >= max_per_hour:
            return False, "rate_limit_hour"
        if captures_last_day >= max_per_day:
            return False, "rate_limit_day"

        return True, "allowed"

    def record_capture(self, now: datetime, app: str, title: str) -> None:
        self._last_capture_at = now
        self._history.append((now, app, title))
        # Prune old history (> 24h)
        cutoff = now - timedelta(days=1)
        self._history = [h for h in self._history if h[0] > cutoff]

    def record_state(self, now: datetime, app: str, title: str) -> None:
        """Record a per-minute state tick (independent of captures)."""
        self._state_history.append((now, app, title))
        # Prune old history (> 24h)
        cutoff = now - timedelta(days=1)
        self._state_history = [h for h in self._state_history if h[0] > cutoff]

    def _same_title_duration_min(self, now: datetime, title: str) -> int:
        """How many minutes the same title has been seen continuously.

        Uses per-minute state history rather than capture history so that
        the trigger works even when no previous screenshots were taken.
        """
        if not self._state_history:
            return 0
        streak = 0
        for t, _app, hist_title in reversed(self._state_history):
            if hist_title == title:
                streak = int((now - t).total_seconds() / 60)
            else:
                break
        return streak


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _persisted_screenshot_consent() -> bool:
    """Read the versioned privacy consent from the config file; fail closed."""
    try:
        return load_config().screenshot.consent_granted
    except Exception:
        logger.warning(
            "Screenshot consent could not be verified; skipping capture",
            exc_info=True,
        )
        return False


def capture_and_analyze(
    state,
    trigger: ScreenshotTrigger,
    previous_image: Optional["Image.Image"] = None,
    rule_skip_screenshot: bool = False,
    *,
    scheduled: bool = False,
    interval_minutes: int = 10,
    max_per_hour: int = MAX_PER_HOUR,
    max_per_day: int = MAX_PER_DAY,
    min_diff_ratio: float = 0.0,
    vision_analyzer=None,
    on_local_result: Optional[Callable[[ScreenshotAnalysisResult], None]] = None,
    consent_granted: Optional[bool] = None,
) -> Tuple[Optional[ScreenshotAnalysisResult], Optional["Image.Image"]]:
    """One-shot: decide, capture, analyze, return result (or None if skipped).

    Args:
        state: SemanticWorkState
        trigger: ScreenshotTrigger instance (keeps history)
        previous_image: Previous screenshot for diff comparison
        rule_skip_screenshot: Whether the matched rule requests skipping screenshots
        consent_granted: Privacy consent gate. ``None`` re-reads the persisted
            consent from the config file (fail closed); callers that already
            checked may pass the value explicitly.

    Returns:
        Tuple of (ScreenshotAnalysisResult or None, captured Image or None)
    """
    # Second consent gate behind the scheduler check: never capture without a
    # current privacy consent, even if a caller's in-memory config is stale.
    if consent_granted is None:
        consent_granted = _persisted_screenshot_consent()
    if not consent_granted:
        logger.info("Screenshot skipped: privacy consent not granted")
        return None, None

    now = datetime.now(timezone.utc).astimezone()

    if scheduled:
        should, reason = trigger.should_capture_periodic(
            state,
            now,
            interval_minutes=interval_minutes,
            max_per_hour=max_per_hour,
            max_per_day=max_per_day,
            rule_skip_screenshot=rule_skip_screenshot,
        )
    else:
        should, reason = trigger.should_capture(
            state, now, rule_skip_screenshot=rule_skip_screenshot
        )
    if not should:
        logger.debug(f"Screenshot skipped: {reason}")
        return None, None

    img = capture_screen()
    if img is None:
        logger.warning("Screenshot capture failed")
        return None, None

    # Difference detection
    diff_ratio = 1.0
    if previous_image is not None:
        diff_ratio = compute_diff_ratio(img, previous_image)

    content_type = classify_content_type(diff_ratio)
    brightness = compute_brightness(img)

    # A frame with no meaningful visual change cannot add report evidence.
    # Decide this before OCR or remote vision so static screens are effectively
    # free while still refreshing the small in-memory comparison reference.
    diff_reference = _resize_for_comparison(img)
    if previous_image is not None and diff_ratio < max(0.0, min_diff_ratio):
        trigger.record_capture(now, state.current_app, state.current_title)
        logger.debug(
            "Screenshot skipped as duplicate: diff=%.4f threshold=%.4f",
            diff_ratio,
            min_diff_ratio,
        )
        return None, diff_reference

    # Optional OCR
    ocr_text = _bounded_ocr_text(extract_text(img))

    trigger.record_capture(now, state.current_app, state.current_title)

    # Privacy: discard full-resolution image; keep only a tiny grayscale
    # thumbnail sufficient for frame-to-frame diff in the next tick.
    result = ScreenshotAnalysisResult(
        captured_at=now,
        app=state.current_app,
        title=state.current_title,
        diff_ratio=round(diff_ratio, 3),
        content_type=content_type,
        brightness=round(brightness, 2),
        ocr_text=ocr_text,
        trigger_reason=reason,
    )
    if on_local_result is not None:
        on_local_result(result)

    if vision_analyzer is not None:
        try:
            vision_result = vision_analyzer.analyze_image(img)
            result.vision = vision_result
            result.vision_status = "ok"
            result.vision_http_status = 200
            result.vision_latency_ms = vision_result.latency_ms
            result.vision_request_id = vision_result.request_id
        except VisionRequestError as error:
            result.vision_status = "failed"
            result.vision_error_code = error.code
            result.vision_http_status = error.http_status
            result.vision_latency_ms = error.latency_ms
            result.vision_request_id = error.request_id
            if error.raw_response:
                result.vision = VisionActivityResult(
                    raw_response=error.raw_response,
                    request_id=error.request_id,
                    latency_ms=error.latency_ms,
                )
            logger.warning(
                "Screenshot vision analysis failed: code=%s status=%s "
                "elapsed_ms=%s request_id=%s",
                error.code,
                error.http_status or "none",
                error.latency_ms,
                error.request_id or "none",
            )
        except Exception as error:
            result.vision_status = (
                "no_key" if str(error) == "no_api_key" else "failed"
            )
            result.vision_error_code = (
                "no_key" if result.vision_status == "no_key" else "unknown"
            )
            logger.warning(
                "Screenshot vision analysis failed: code=%s",
                result.vision_error_code,
            )
    return result, diff_reference


def _bounded_ocr_text(value: Optional[str]) -> Optional[str]:
    """Keep only a few short OCR fragments suitable for report evidence."""
    if not value:
        return None
    fragments = []
    for raw_line in value.splitlines():
        line = " ".join(raw_line.split()).strip()
        if len(line) < MIN_OCR_LENGTH:
            continue
        fragments.append(line[:120])
        if len(fragments) == 3:
            break
    return "\n".join(fragments) or None
