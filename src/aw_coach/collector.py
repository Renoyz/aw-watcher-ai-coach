"""Data collection and event merging from ActivityWatch."""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, urlsplit, urlunsplit


def sanitize_web_url(value: Optional[str]) -> Optional[str]:
    """Strip credentials and query secrets while preserving useful URL context."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname or ""
        if not parsed.scheme or not hostname:
            return None
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except (TypeError, ValueError):
        return None


def _local_to_utc(dt: datetime) -> datetime:
    """Convert naive/local datetime to UTC for aw-server queries."""
    # ``astimezone`` interprets a naive value using the timezone rules for the
    # value's own date.  Reusing today's fixed offset would be wrong across DST.
    return dt.astimezone(timezone.utc)


def _utc_to_local(dt: datetime) -> datetime:
    """Convert UTC datetime (from aw-server) to local timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


@dataclass
class ActivitySlice:
    start: datetime
    end: datetime
    duration: float  # seconds
    is_afk: bool
    primary_app: str
    primary_title: str
    web_url: Optional[str] = None
    # Enriched fields (Phase 3)
    domain: Optional[str] = None
    url_path: Optional[str] = None
    site_type: Optional[str] = None
    process_name: Optional[str] = None
    process_cwd: Optional[str] = None
    git_repo: Optional[str] = None
    git_branch: Optional[str] = None
    terminal_command: Optional[str] = None
    terminal_action: Optional[str] = None
    ssh_target: Optional[str] = None
    screen_context: Optional[str] = None
    semantic_project: Optional[str] = None
    task_id: Optional[str] = None
    task_label: Optional[str] = None
    task_confidence: float = 0.0
    presence: str = "unknown"
    confirmed_uid: Optional[str] = None


BROWSER_APPS = frozenset([
    "chrome", "google-chrome", "google-chrome-stable", "chromium",
    "firefox", "firefox_firefox", "safari", "edge",
    "msedge", "microsoft-edge", "arc", "brave", "vivaldi", "opera",
    "librewolf", "firefox-esr",
])


def merge_events(
    windows: List[Dict[str, Any]],
    afk: List[Dict[str, Any]],
    web_events: Optional[List[Dict[str, Any]]] = None,
    context_events: Optional[List[Dict[str, Any]]] = None,
) -> List[ActivitySlice]:
    if not windows:
        return []

    window_intervals = _parse_intervals(windows, "window")
    afk_intervals = _parse_intervals(afk, "afk", truncate=False)
    web_intervals = _parse_intervals(web_events or [], "web")
    context_intervals = _parse_intervals(context_events or [], "context")
    all_intervals = window_intervals + afk_intervals + web_intervals + context_intervals
    if not window_intervals:
        return []

    boundaries = sorted(
        {point for interval in all_intervals for point in (interval["start"], interval["end"])}
    )
    starts: Dict[datetime, List[Dict[str, Any]]] = {}
    ends: Dict[datetime, List[Dict[str, Any]]] = {}
    for interval in all_intervals:
        starts.setdefault(interval["start"], []).append(interval)
        ends.setdefault(interval["end"], []).append(interval)

    active: Dict[str, Dict[int, Dict[str, Any]]] = {
        "window": {},
        "afk": {},
        "web": {},
        "context": {},
    }
    slices: List[ActivitySlice] = []
    for index, seg_start in enumerate(boundaries[:-1]):
        for interval in ends.get(seg_start, []):
            active[interval["kind"]].pop(interval["id"], None)
        for interval in starts.get(seg_start, []):
            active[interval["kind"]][interval["id"]] = interval

        seg_end = boundaries[index + 1]
        duration = (seg_end - seg_start).total_seconds()
        win = _latest_active(active["window"])
        if win is None or duration <= 0:
            continue

        statuses = {item["data"].get("status") for item in active["afk"].values()}
        presence = "active" if statuses == {"not-afk"} else (
            "away" if statuses == {"afk"} else "unknown"
        )
        web = _matching_web_event(active["web"], str(win["data"].get("app") or ""))
        context = _latest_active(active["context"])
        win_data = win["data"]
        url = win_data.get("url")
        if not url and web is not None:
            url = web["data"].get("url")

        item = ActivitySlice(
            start=seg_start,
            end=seg_end,
            duration=duration,
            is_afk=presence == "away",
            presence=presence,
            primary_app=str(win_data.get("app") or "unknown"),
            primary_title=str(win_data.get("title") or ""),
            web_url=sanitize_web_url(str(url)) if url else None,
        )
        if context is not None and _context_applies(item, context["data"]):
            _apply_context_data(item, context["data"])
        _enrich_slice_from_url(item)
        _enrich_slice_from_git(item)

        if slices and _can_coalesce(slices[-1], item):
            slices[-1].end = item.end
            slices[-1].duration += item.duration
        else:
            slices.append(item)

    # Phase 3: enrich with domain, path, site_type
    # Note: process/git enrichment is NOT done here because it reads live
    # system state and would corrupt historical slices.  The scheduler
    # enriches only the latest slice on its tick.
    return slices


def _parse_intervals(
    events: List[Dict[str, Any]], kind: str, *, truncate: bool = True
) -> List[Dict[str, Any]]:
    intervals: List[Dict[str, Any]] = []
    for order, event in enumerate(events):
        try:
            start = event["timestamp"]
            raw_duration = event["duration"]
            duration = (
                raw_duration.total_seconds()
                if hasattr(raw_duration, "total_seconds")
                else float(raw_duration)
            )
        except (KeyError, TypeError, ValueError):
            continue
        if duration <= 0:
            continue
        data = event.get("data", {}) or {}
        if kind == "context" and data.get("type") != "context_snapshot":
            continue
        intervals.append(
            {
                "id": order,
                "order": order,
                "kind": kind,
                "start": start,
                "end": start + timedelta(seconds=duration),
                "data": data,
            }
        )
    return _truncate_superseded_intervals(intervals, kind) if truncate else intervals


def _truncate_superseded_intervals(
    intervals: List[Dict[str, Any]], kind: str
) -> List[Dict[str, Any]]:
    """Prevent an older heartbeat from resuming after a newer state ends."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for interval in intervals:
        if kind == "web":
            source = interval["data"].get("browser_app") or interval["data"].get(
                "app"
            )
            group = _browser_family(str(source)) if source else "__legacy_web__"
            group = group or str(source).lower()
        else:
            group = "__single_stream__"
        grouped.setdefault(group, []).append(interval)

    result: List[Dict[str, Any]] = []
    for stream in grouped.values():
        stream.sort(key=lambda item: (item["start"], item["order"]))
        for current, following in zip(stream, stream[1:]):
            if current["end"] > following["start"]:
                current["end"] = following["start"]
        result.extend(item for item in stream if item["end"] > item["start"])
    return result


def _latest_active(active: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not active:
        return None
    return max(active.values(), key=lambda item: (item["start"], item["order"]))


def _matching_web_event(
    active: Dict[int, Dict[str, Any]], app: str
) -> Optional[Dict[str, Any]]:
    target_family = _browser_family(app)
    if target_family is None or not active:
        return None
    matching = []
    unscoped = []
    for item in active.values():
        source = item["data"].get("browser_app") or item["data"].get("app")
        if not source:
            unscoped.append(item)
        elif _browser_family(str(source)) == target_family:
            matching.append(item)
    # Explicit events from another browser must never be used as a fallback.
    pool = matching or unscoped
    if not pool:
        return None
    return max(pool, key=lambda item: (item["start"], item["order"]))


def _browser_family(app: str) -> Optional[str]:
    normalized = app.strip().lower()
    if normalized not in BROWSER_APPS:
        return None
    if normalized in {
        "chrome",
        "google-chrome",
        "google-chrome-stable",
        "chromium",
    }:
        return "chrome"
    if normalized in {"firefox", "firefox_firefox", "firefox-esr", "librewolf"}:
        return "firefox"
    if normalized in {"edge", "msedge", "microsoft-edge"}:
        return "edge"
    return normalized


def _context_applies(s: ActivitySlice, data: Dict[str, Any]) -> bool:
    """Gate context attachment to the window the snapshot came from.

    Snapshots are captured from the active terminal window, so they may only
    enrich non-AFK slices of that same terminal app.  schema_version >= 2
    events additionally carry ``source_app`` and must match it exactly.
    """
    from aw_coach.process_context import is_terminal_app

    if s.is_afk or not is_terminal_app(s.primary_app):
        return False
    source_app = data.get("source_app")
    if source_app and s.primary_app != source_app:
        return False
    return True


def _apply_context_data(s: ActivitySlice, data: Dict[str, Any]) -> None:
    s.process_name = data.get("process_name")
    s.process_cwd = data.get("process_cwd")
    s.git_repo = data.get("git_repo")
    s.git_branch = data.get("git_branch")
    s.terminal_command = data.get("terminal_command_summary") or data.get("terminal_command")
    s.terminal_action = data.get("terminal_action")
    s.ssh_target = data.get("ssh_target") or None


def _can_coalesce(previous: ActivitySlice, current: ActivitySlice) -> bool:
    if previous.end != current.start:
        return False
    fields = (
        "is_afk",
        "presence",
        "primary_app",
        "primary_title",
        "web_url",
        "process_name",
        "process_cwd",
        "git_repo",
        "git_branch",
        "terminal_command",
        "terminal_action",
        "ssh_target",
    )
    return all(getattr(previous, field) == getattr(current, field) for field in fields)


def _enrich_with_web_urls(
    slices: List[ActivitySlice], web_events: List[Dict[str, Any]]
) -> None:
    """Attach URL from web bucket to browser slices (longest overlapping web event wins)."""
    parsed_web = []
    for event in web_events:
        ts = event["timestamp"]
        dur = event["duration"]
        dur_sec = dur.total_seconds() if hasattr(dur, "total_seconds") else float(dur)
        parsed_web.append({
            "start": ts,
            "end": ts + timedelta(seconds=dur_sec),
            "url": event["data"].get("url", ""),
            "duration": dur_sec,
        })

    for s in slices:
        if s.web_url:
            continue
        if s.primary_app.lower() not in BROWSER_APPS:
            continue

        best_url = None
        best_overlap = 0.0
        for w in parsed_web:
            overlap_start = max(s.start, w["start"])
            overlap_end = min(s.end, w["end"])
            overlap = (overlap_end - overlap_start).total_seconds()
            if overlap > best_overlap:
                best_overlap = overlap
                best_url = w["url"]

        if best_url:
            s.web_url = sanitize_web_url(best_url)


def _enrich_with_context_events(
    slices: List[ActivitySlice], context_events: List[Dict[str, Any]]
) -> None:
    """Attach lightweight process/git context by greatest time overlap."""
    parsed = []
    for event in context_events:
        data = event.get("data", {}) or {}
        if data.get("type") != "context_snapshot":
            continue
        ts = event["timestamp"]
        dur = event["duration"]
        dur_sec = dur.total_seconds() if hasattr(dur, "total_seconds") else float(dur)
        parsed.append({
            "start": ts,
            "end": ts + timedelta(seconds=dur_sec),
            "data": data,
        })

    for s in slices:
        best = None
        best_overlap = 0.0
        for ctx in parsed:
            overlap_start = max(s.start, ctx["start"])
            overlap_end = min(s.end, ctx["end"])
            overlap = (overlap_end - overlap_start).total_seconds()
            if overlap > best_overlap:
                best_overlap = overlap
                best = ctx["data"]
        if not best:
            continue

        s.process_name = best.get("process_name")
        s.process_cwd = best.get("process_cwd")
        s.git_repo = best.get("git_repo")
        s.git_branch = best.get("git_branch")
        s.terminal_command = (
            best.get("terminal_command_summary")
            or best.get("terminal_command")
        )
        s.terminal_action = best.get("terminal_action")


# ---------------------------------------------------------------------------
# Phase 3: slice enrichment helpers
# ---------------------------------------------------------------------------

def _enrich_slice_from_url(s: ActivitySlice) -> None:
    """Extract domain, url_path, site_type from web_url."""
    if not s.web_url:
        return
    try:
        parsed = urlparse(s.web_url)
    except Exception:
        return
    s.domain = parsed.netloc.lower()
    s.url_path = parsed.path

    path = parsed.path.lower()
    netloc = parsed.netloc.lower()

    # Site type inference
    if "/issues/" in path or "/issue/" in path:
        s.site_type = "issue"
    elif "/pull/" in path or "/merge_requests/" in path:
        s.site_type = "pr"
    elif "/blob/" in path or "/tree/" in path or "/commit/" in path:
        s.site_type = "repo"
    elif any(
        d in netloc
        for d in ("stackoverflow", "docs.", "readthedocs", "python.org", "developer.mozilla.org")
    ):
        s.site_type = "docs"
    elif "/search" in path or any(
        d in netloc for d in ("google.com", "bing.com", "duckduckgo.com")
    ):
        s.site_type = "search"
    elif any(d in netloc for d in ("youtube.com", "bilibili.com", "vimeo.com")):
        s.site_type = "video"
    elif any(d in netloc for d in ("slack.com", "discord.com", "telegram.org", "web.telegram.org")):
        s.site_type = "chat"
    else:
        s.site_type = "other"


def _enrich_slice_from_git(s: ActivitySlice) -> None:
    """Do not infer historical git context from the current filesystem.

    Context snapshots already carry the repo/branch observed at capture time.
    Re-reading ``process_cwd`` later would make old reports depend on whatever
    branch that directory is on today.
    """
    return


def clip_range(rows: List[ActivitySlice], start: datetime, end: datetime) -> List[ActivitySlice]:
    """Intersect in UTC so the two occurrences of a local DST hour stay distinct."""
    left, right = _local_to_utc(start), _local_to_utc(end)
    result = []
    for row in rows:
        a, b = max(left, _local_to_utc(row.start)), min(right, _local_to_utc(row.end))
        if b > a:
            result.append(replace(row, start=_utc_to_local(a), end=_utc_to_local(b),
                                  duration=(b - a).total_seconds()))
    return result


def _bounded_client(name: str) -> Any:
    import json

    import requests
    from aw_client import ActivityWatchClient

    class Client(ActivityWatchClient):
        def _request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
            response = requests.request(method, self._url(endpoint), timeout=(2, 10), **kwargs)
            response.raise_for_status()
            return response

        def _get(self, endpoint: str, params: Optional[dict] = None) -> Any:
            return self._request("GET", endpoint, params=params)

        def _post(self, endpoint: str, data: Any, params: Optional[dict] = None) -> Any:
            return self._request(
                "POST",
                endpoint,
                params=params,
                data=json.dumps(data),
                headers={"Content-Type": "application/json"},
            )

        def _delete(self, endpoint: str, data: Any = None) -> Any:
            return self._request("DELETE", endpoint, json=data or {})

    return Client(name)


class DataCollector:
    def __init__(self, client=None, client_name: str = "aw-coach-cli"):
        self._owns_client = client is None
        self._closed = False
        if client is None:
            client = _bounded_client(client_name)
        self.client = client
        self._hostname: Optional[str] = None
        self._bucket_cache: Optional[Any] = None
        self._buckets_at = 0.0
        self.bucket_hits = 0
        self.requests = 0
        self.failures = 0

    def close(self) -> None:
        if getattr(self, "_closed", True) or not self._owns_client:
            return
        self._closed = True
        client = getattr(self, "client", None)
        if client is None:
            return
        try:
            request_queue = getattr(client, "request_queue", None)
            if request_queue is not None and request_queue.is_alive():
                client.disconnect()
        except Exception:
            pass
        lock_file = getattr(getattr(client, "instance", None), "fp", None)
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass

    def __enter__(self) -> "DataCollector":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @property
    def hostname(self) -> str:
        if self._hostname is None:
            self._hostname = self._detect_hostname()
        return self._hostname

    def _detect_hostname(self) -> str:
        buckets = self._get_buckets()
        local_hostname = socket.gethostname().lower()
        candidates: List[str] = []
        for bucket_id in buckets:
            if isinstance(bucket_id, str) and bucket_id.startswith(
                "aw-watcher-window_"
            ):
                candidates.append(bucket_id.removeprefix("aw-watcher-window_"))
        for hostname in candidates:
            if hostname.lower() == local_hostname:
                return hostname
        for hostname in candidates:
            if local_hostname.startswith(hostname.lower()) or hostname.lower().startswith(
                local_hostname
            ):
                return hostname
        if candidates:
            return candidates[0]
        raise RuntimeError(
            "No aw-watcher-window bucket found. Is ActivityWatch running?"
        )

    def fetch_range(self, start: datetime, end: datetime) -> List[ActivitySlice]:
        # Convert local query range to UTC for aw-server
        utc_start = _local_to_utc(start)
        utc_end = _local_to_utc(end)

        windows = self._events(
            f"aw-watcher-window_{self.hostname}", start=utc_start, end=utc_end
        )
        try:
            afk = self._events(
                f"aw-watcher-afk_{self.hostname}", start=utc_start, end=utc_end
            )
        except (OSError, RuntimeError, ValueError):
            # Retain windows with unknown presence when the AFK watcher is unavailable.
            afk = []

        # Try to fetch web bucket data (may not exist)
        web_events_raw = self._fetch_web_events(utc_start, utc_end)
        context_events_raw = self._fetch_context_events(utc_start, utc_end)

        win_dicts = [
            {
                "timestamp": e.timestamp,
                "duration": e.duration,
                "data": e.data,
            }
            for e in windows
        ]
        afk_dicts = [
            {
                "timestamp": e.timestamp,
                "duration": e.duration,
                "data": e.data,
            }
            for e in afk
        ]
        web_dicts = list(web_events_raw)
        context_dicts = [
            {
                "timestamp": e.timestamp,
                "duration": e.duration,
                "data": e.data,
            }
            for e in context_events_raw
        ]

        slices = merge_events(
            win_dicts,
            afk_dicts,
            web_events=web_dicts,
            context_events=context_dicts,
        )
        return clip_range(slices, start, end)

    def _events(self, bucket_id: str, **kwargs: Any) -> Any:
        self.requests = getattr(self, "requests", 0) + 1
        try:
            return self.client.get_events(bucket_id, **kwargs)
        except Exception:
            self.failures = getattr(self, "failures", 0) + 1
            raise

    def _fetch_web_events(
        self, start: datetime, end: datetime
    ) -> List[Dict[str, Any]]:
        """Fetch all web watcher buckets, preserving their browser source."""
        buckets = self._get_buckets()
        result: List[Dict[str, Any]] = []
        known_hostnames = {
            bid.removeprefix("aw-watcher-window_")
            for bid in buckets
            if bid.startswith("aw-watcher-window_")
        }
        for bucket_id in sorted(bid for bid in buckets if bid.startswith("aw-watcher-web-")):
            metadata = buckets.get(bucket_id) if isinstance(buckets, dict) else None
            declared_hostname = (
                str(metadata.get("hostname") or "")
                if isinstance(metadata, dict)
                else ""
            )
            if declared_hostname and declared_hostname != self.hostname:
                continue

            suffix = bucket_id.removeprefix("aw-watcher-web-")
            encoded_hostname = next(
                (
                    hostname
                    for hostname in sorted(known_hostnames, key=len, reverse=True)
                    if suffix.endswith(f"_{hostname}")
                ),
                None,
            )
            if encoded_hostname and encoded_hostname != self.hostname:
                continue
            browser_app = (
                suffix[: -(len(encoded_hostname) + 1)]
                if encoded_hostname
                else suffix
            )
            try:
                events = self._events(bucket_id, start=start, end=end)
            except Exception:
                continue
            for event in events:
                data = dict(event.data or {})
                data["browser_app"] = browser_app
                result.append(
                    {
                        "timestamp": event.timestamp,
                        "duration": event.duration,
                        "data": data,
                    }
                )
        return result

    def _fetch_context_events(self, start: datetime, end: datetime) -> List[Any]:
        """Fetch aw-coach context events. Returns empty list if bucket doesn't exist."""
        bucket = f"aw-coach-context_{self.hostname}"
        try:
            buckets = self._get_buckets()
        except Exception:
            return []
        if bucket not in buckets:
            return []
        try:
            return list(self._events(bucket, start=start, end=end))
        except Exception:
            return []

    def invalidate_buckets(self) -> None:
        self._bucket_cache = None

    def _get_buckets(self) -> Any:
        cached = getattr(self, "_bucket_cache", None)
        now = time.monotonic()
        if cached is None or now - getattr(self, "_buckets_at", 0) >= 300:
            cached = self.client.get_buckets()
            self._bucket_cache = cached
            self._buckets_at = now
        else:
            self.bucket_hits = getattr(self, "bucket_hits", 0) + 1
        return cached

    def fetch_today(self) -> List[ActivitySlice]:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return self.fetch_range(today, datetime.now())
