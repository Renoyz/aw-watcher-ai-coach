"""Unified interactive web server for the AI Coach dashboard."""

from __future__ import annotations

import hmac
import html as html_lib
import json
import logging
import secrets
import threading
import time
from contextlib import nullcontext
from datetime import date as date_type
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse

from aw_coach.ai.cost import CostController
from aw_coach.ai.summary import generate_ai_summary
from aw_coach.collector import DataCollector
from aw_coach.config import CURRENT_SCREENSHOT_CONSENT_VERSION
from aw_coach.correction import VALID_ACTIVITY_TYPES
from aw_coach.day_snapshot import build_day_snapshot
from aw_coach.private_permissions import ensure_private_path
from aw_coach.storage import ReportVersionConflict, Storage
from aw_coach.time_utils import format_local_timestamp, parse_stored_timestamp
from aw_coach.vision_timeline import build_visual_timeline
from aw_coach.web.dashboard import dashboard_html, render_template
from aw_coach.web.data import (
    DashboardConflictError,
    DashboardDataService,
    DashboardNotFoundError,
)
from aw_coach.web.helpers import build_slice_timeline

logger = logging.getLogger(__name__)

MAX_REQUEST_BODY = 64 * 1024
MAX_REJECT_DRAIN = 1024 * 1024
REJECT_DRAIN_TIMEOUT = 1.0
SESSION_COOKIE = "aw_coach_session"


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return parsed


def _non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if parsed < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return parsed


class InteractiveReportServer:
    def __init__(self, config, target: date_type, port: int = 5601):
        self.config = config
        self.target = target
        self.port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._home_html = render_template(
            "dashboard_v2.html", {"target_date": target.isoformat()}
        )
        self._report_editor_html = render_template("report_editor.html", {})
        self._legacy_html = ""
        static_dir = resources.files("aw_coach").joinpath("web").joinpath("static")
        self._assets = {
            "/assets/visual-timeline.css": (
                static_dir.joinpath("visual-timeline.css").read_bytes(),
                "text/css; charset=utf-8",
            ),
            "/assets/visual-timeline.js": (
                static_dir.joinpath("visual-timeline.js").read_bytes(),
                "text/javascript; charset=utf-8",
            ),
            "/assets/report-editor.js": (
                static_dir.joinpath("report-editor.js").read_bytes(),
                "text/javascript; charset=utf-8",
            ),
        }
        self._slices: List[Any] = []
        self._rules: List[Any] = []
        self._analysis: Optional[Any] = None
        self._timeline_by_id: Dict[str, Dict[str, Any]] = {}
        self._bootstrap_token = secrets.token_urlsafe(32)
        self._session_token = secrets.token_urlsafe(32)
        self._bootstrap_lock = threading.Lock()
        self._script_nonce = secrets.token_urlsafe(24)
        self._refresh_lock = threading.RLock()
        self.dashboard_data = DashboardDataService(config)
        discovery_dir = Path(
            getattr(config, "data_dir", None) or config.reports_dir
        )
        self.bootstrap_path = discovery_dir / ".serve-url"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def bootstrap_url(self) -> str:
        return f"{self.url}?{urlencode({'token': self._bootstrap_token})}"

    def _consume_bootstrap_token(self, supplied: str) -> bool:
        """Atomically exchange the one-time bootstrap token.

        A successful exchange immediately rotates the token, so the
        discovery file always holds exactly one usable one-time URL.
        """
        with self._bootstrap_lock:
            if not hmac.compare_digest(supplied, self._bootstrap_token):
                return False
            self._bootstrap_token = secrets.token_urlsafe(32)
            self._write_bootstrap_file()
            return True

    def _write_bootstrap_file(self) -> None:
        try:
            self.bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
            self.bootstrap_path.write_text(self.bootstrap_url + "\n", encoding="utf-8")
            ensure_private_path(self.bootstrap_path)
        except OSError:
            logger.warning("Could not write dashboard discovery file", exc_info=True)

    def _rotate_auth_tokens(self) -> None:
        """Start a fresh auth session when this server object is restarted."""
        with self._bootstrap_lock:
            self._bootstrap_token = secrets.token_urlsafe(32)
            self._session_token = secrets.token_urlsafe(32)
            self._script_nonce = secrets.token_urlsafe(24)

    def refresh(self) -> None:
        with self._refresh_lock:
            collector = DataCollector(client_name="aw-coach-web")
            start = datetime.combine(self.target, datetime.min.time())
            end = (
                datetime.now()
                if self.target == date_type.today()
                else start + timedelta(days=1)
            )
            try:
                with (Storage(self.config.db_path, readonly=True)
                      if self.config.db_path.exists() else nullcontext()) as db:
                    snap = build_day_snapshot(self.target, self.config, collector=collector,
                                              storage=db, end=end)
                    analysis, slices, rules = snap.analysis, snap.slices, snap.rules
            finally:
                collector.close()
            timeline = build_slice_timeline(slices, rules)
            legacy_html = dashboard_html(
                self.config,
                self.target,
                analysis,
                slices=slices,
                rules=rules,
                interactive=True,
                script_nonce=self._script_nonce,
            )
            self._slices = slices
            self._rules = rules
            self._analysis = analysis
            self._timeline_by_id = {item["id"]: item for item in timeline}
            self._legacy_html = legacy_html

    def start(self) -> None:
        if self._httpd is not None:
            return

        self.refresh()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if not self._authorize_request():
                    return
                path = urlparse(self.path).path
                if path == "/report-editor.html":
                    self._send_html(server._report_editor_html)
                    return
                if path.startswith("/api/reports"):
                    try:
                        if path.endswith("/download"):
                            body, filename = server.get_report_download(path)
                            self._send_download(body, filename)
                        else:
                            self._send_json(server.get_report_api(self.path))
                    except DashboardNotFoundError as e:
                        self._send_json({"error": str(e)}, status=404)
                    except (TypeError, ValueError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Report API read failed")
                        self._send_json({"error": "Report unavailable"}, status=500)
                    return
                if path == "/api/privacy":
                    self._send_json(server.get_privacy_state())
                    return
                if path.startswith("/api/v2/"):
                    try:
                        self._send_json(server.get_dashboard_v2(self.path))
                    except DashboardNotFoundError as e:
                        self._send_json({"error": str(e)}, status=404)
                    except (TypeError, ValueError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Dashboard V2 read failed")
                        self._send_json(
                            {"error": "Dashboard data unavailable"}, status=500
                        )
                    return
                if path in {"/", "/index.html", "/index-v2.html"}:
                    self._send_html(server._home_html)
                    return
                if path == "/legacy.html":
                    try:
                        server.refresh()
                    except Exception:
                        logger.exception("Dashboard refresh failed")
                        self._send_json({"error": "Dashboard refresh failed"}, status=503)
                        return
                    self._send_html(server._legacy_html)
                    return
                if path in server._assets:
                    body, content_type = server._assets[path]
                    self._send_bytes(body, content_type)
                    return
                if path.startswith("/reports/"):
                    try:
                        self._send_html(server.get_report_page(path))
                    except DashboardNotFoundError:
                        self.send_error(404)
                    return
                if path == "/api/timeline":
                    try:
                        server.refresh()
                    except Exception:
                        logger.exception("Timeline refresh failed")
                        self._send_json({"error": "Timeline refresh failed"}, status=503)
                        return
                    self._send_json({"items": list(server._timeline_by_id.values())})
                    return
                if path == "/api/inbox":
                    storage = Storage(server.config.db_path)
                    try:
                        items = storage.get_inbox_items(limit=50)
                        health = storage.get_inbox_health()
                        for item in items:
                            item["local_timestamp"] = format_local_timestamp(
                                item["timestamp"]
                            )
                            item["local_last_seen"] = format_local_timestamp(
                                item.get("last_seen_at") or item["timestamp"]
                            )
                    finally:
                        storage.close()
                    self._send_json({"items": items, "counts": health["counts"]})
                    return
                if path == "/api/messages":
                    storage = Storage(server.config.db_path)
                    try:
                        items = storage.get_messages(limit=50)
                        health = storage.get_message_health()
                        for item in items:
                            item["local_timestamp"] = format_local_timestamp(
                                item["timestamp"]
                            )
                    finally:
                        storage.close()
                    self._send_json({"items": items, "counts": health["counts"]})
                    return
                if path == "/api/tasks":
                    storage = Storage(server.config.db_path)
                    try:
                        day = server.target.isoformat()
                        summary = storage.get_task_daily_summary(day)
                        sessions = storage.get_task_sessions_for_day(day)
                    finally:
                        storage.close()
                    self._send_json({"summary": summary, "sessions": sessions})
                    return
                if path == "/api/work-content":
                    try:
                        self._send_json(server.get_work_content())
                    except Exception:
                        logger.exception("Work content API failed")
                        self._send_json(
                            {"error": "Work content unavailable"}, status=500
                        )
                    return
                if path == "/api/screenshot-events":
                    try:
                        self._send_json(server.get_screenshot_events())
                    except Exception:
                        logger.exception("Screenshot events API failed")
                        self._send_json(
                            {"error": "Screenshot events unavailable"}, status=500
                        )
                    return
                if path == "/api/daily-insights":
                    try:
                        self._send_json(server.get_daily_insights())
                    except Exception:
                        logger.exception("Daily insights API failed")
                        self._send_json(
                            {"error": "Daily insights unavailable"}, status=500
                        )
                    return
                if path == "/api/visual-timeline":
                    try:
                        self._send_json(server.get_visual_timeline())
                    except Exception:
                        logger.exception("Visual timeline API failed")
                        self._send_json(
                            {"error": "Visual timeline unavailable"}, status=500
                        )
                    return
                self.send_error(404)

            def do_POST(self) -> None:
                if not self._authorize_request() or not self._validate_origin():
                    return
                payload = self._read_json_body()
                if payload is None:
                    return
                path = urlparse(self.path).path
                if path.startswith("/api/reports/"):
                    try:
                        self._send_json(server.update_report_api(path, payload))
                    except ReportVersionConflict as e:
                        self._send_json(
                            {"error": str(e), "document": e.current}, status=409
                        )
                    except DashboardNotFoundError as e:
                        self._send_json({"error": str(e)}, status=404)
                    except (TypeError, ValueError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Report API update failed")
                        self._send_json({"error": "Report update failed"}, status=500)
                    return
                if path == "/api/privacy/consent":
                    try:
                        self._send_json(server.update_privacy_consent(payload))
                    except (TypeError, ValueError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Privacy preference update failed")
                        self._send_json(
                            {"error": "Privacy preference update failed"}, status=500
                        )
                    return
                if path.startswith("/api/v2/"):
                    try:
                        self._send_json(server.update_dashboard_v2(path, payload))
                    except DashboardConflictError as e:
                        self._send_json({"error": str(e)}, status=409)
                    except DashboardNotFoundError as e:
                        self._send_json({"error": str(e)}, status=404)
                    except (TypeError, ValueError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Dashboard V2 update failed")
                        self._send_json({"error": "Dashboard update failed"}, status=500)
                    return
                if path == "/api/summary":
                    try:
                        server.refresh()
                        response = server.generate_summary()
                    except ValueError as e:
                        self._send_json({"error": str(e)}, status=400)
                        return
                    except Exception:
                        logger.exception("Summary API failed")
                        self._send_json({"error": "Summary generation failed"}, status=500)
                        return

                    self._send_json(response)
                    return

                if path in {"/api/inbox/respond", "/api/inbox/dismiss"}:
                    try:
                        item_id = int(payload.get("id", 0))
                        if item_id <= 0:
                            raise ValueError("id must be a positive integer")
                        action = (
                            "dismissed"
                            if path == "/api/inbox/dismiss"
                            else str(payload.get("action", "")).strip().lower()
                        )
                        action = {"accept": "accepted", "dismiss": "dismissed"}.get(
                            action, action
                        )
                        if action not in {"accepted", "dismissed"}:
                            raise ValueError("action must be accept or dismiss")
                        storage = Storage(server.config.db_path)
                        try:
                            result = storage.resolve_inbox_item(item_id, action)
                        finally:
                            storage.close()
                        if result == "not_found":
                            self._send_json({"error": "Inbox item not found"}, status=404)
                            return
                        if result == "conflict":
                            self._send_json(
                                {"error": "Inbox item is already resolved"}, status=409
                            )
                            return
                        self._send_json(
                            {"ok": True, "id": item_id, "status": action}
                        )
                    except (ValueError, TypeError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Inbox dismiss API failed")
                        self._send_json({"error": "Inbox update failed"}, status=500)
                    return

                if path == "/api/inbox/bulk-respond":
                    try:
                        raw_ids = payload.get("ids")
                        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 50:
                            raise ValueError("ids must be a non-empty list of at most 50 items")
                        if any(
                            isinstance(item_id, bool)
                            or not isinstance(item_id, int)
                            or item_id <= 0
                            for item_id in raw_ids
                        ):
                            raise ValueError("ids must contain positive integers")
                        action = str(payload.get("action", "")).strip().lower()
                        action = {"accept": "accepted", "dismiss": "dismissed"}.get(
                            action, action
                        )
                        if action not in {"accepted", "dismissed"}:
                            raise ValueError("action must be accept or dismiss")
                        storage = Storage(server.config.db_path)
                        try:
                            outcomes = storage.resolve_inbox_items(raw_ids, action)
                        finally:
                            storage.close()
                        self._send_json(
                            {"ok": True, "status": action, "outcomes": outcomes}
                        )
                    except (ValueError, TypeError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Inbox bulk response API failed")
                        self._send_json({"error": "Inbox update failed"}, status=500)
                    return

                if path == "/api/messages/read":
                    try:
                        mark_all = payload.get("all") is True
                        raw_ids = payload.get("ids", [])
                        if not mark_all:
                            if (
                                not isinstance(raw_ids, list)
                                or not raw_ids
                                or len(raw_ids) > 50
                            ):
                                raise ValueError(
                                    "ids must be a non-empty list of at most 50 items"
                                )
                            if any(
                                isinstance(item_id, bool)
                                or not isinstance(item_id, int)
                                or item_id <= 0
                                for item_id in raw_ids
                            ):
                                raise ValueError("ids must contain positive integers")
                        storage = Storage(server.config.db_path)
                        try:
                            updated = storage.mark_messages_read(
                                raw_ids if not mark_all else None,
                                all_messages=mark_all,
                            )
                        finally:
                            storage.close()
                        self._send_json({"ok": True, "updated": updated})
                    except (ValueError, TypeError) as e:
                        self._send_json({"error": str(e)}, status=400)
                    except Exception:
                        logger.exception("Message read API failed")
                        self._send_json({"error": "Message update failed"}, status=500)
                    return

                if path != "/api/corrections":
                    self.send_error(404)
                    return

                try:
                    response = server.add_correction(
                        str(payload.get("slice_id", "")),
                        str(payload.get("corrected_type", "")),
                    )
                except ValueError as e:
                    self._send_json({"error": str(e)}, status=400)
                    return
                except Exception:
                    logger.exception("Correction API failed")
                    self._send_json({"error": "Correction save failed"}, status=500)
                    return

                self._send_json(response)

            def log_message(self, format: str, *args) -> None:
                logger.debug(format % args)

            def end_headers(self) -> None:
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
                )
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; "
                    f"script-src 'self' 'nonce-{server._script_nonce}'; "
                    "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
                    "form-action 'none'",
                )
                super().end_headers()

            def _authorize_request(self) -> bool:
                host = self.headers.get("Host", "")
                allowed_hosts = {
                    f"127.0.0.1:{server.port}",
                    f"localhost:{server.port}",
                }
                if host.lower() not in allowed_hosts:
                    self.send_error(421, "Invalid Host header")
                    return False

                parsed = urlparse(self.path)
                cookie = SimpleCookie()
                try:
                    cookie.load(self.headers.get("Cookie", ""))
                    morsel = cookie.get(SESSION_COOKIE)
                    authenticated = bool(
                        morsel
                        and hmac.compare_digest(morsel.value, server._session_token)
                    )
                except Exception:
                    authenticated = False
                if authenticated:
                    return True

                supplied = parse_qs(parsed.query).get("token", [])
                if supplied and server._consume_bootstrap_token(supplied[-1]):
                    location = parsed.path or "/"
                    self.send_response(303)
                    self.send_header("Location", location)
                    self.send_header(
                        "Set-Cookie",
                        f"{SESSION_COOKIE}={server._session_token}; Path=/; "
                        "HttpOnly; SameSite=Strict",
                    )
                    self.end_headers()
                    return False

                self.send_error(401, "Authentication required")
                return False

            def _validate_origin(self) -> bool:
                host = self.headers.get("Host", "")
                origin = self.headers.get("Origin", "")
                parsed = urlparse(origin)
                if parsed.scheme != "http" or parsed.netloc.lower() != host.lower():
                    self.send_error(403, "Cross-origin request rejected")
                    return False
                return True

            def _read_json_body(self) -> Optional[dict]:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json({"error": "Invalid Content-Length"}, status=400)
                    return None
                if length < 0:
                    self._send_json({"error": "Invalid Content-Length"}, status=400)
                    return None
                if length > MAX_REQUEST_BODY:
                    self._drain_rejected_body(length)
                    self.close_connection = True
                    self._send_json({"error": "Request body too large"}, status=413)
                    return None
                content_type = self.headers.get("Content-Type", "")
                if length and not content_type.lower().startswith("application/json"):
                    self._send_json({"error": "Content-Type must be application/json"}, status=415)
                    return None
                try:
                    decoded = self.rfile.read(length).decode("utf-8") if length else "{}"
                    payload = json.loads(decoded or "{}")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json({"error": "Invalid JSON body"}, status=400)
                    return None
                if not isinstance(payload, dict):
                    self._send_json({"error": "JSON body must be an object"}, status=400)
                    return None
                return payload

            def _drain_rejected_body(self, length: int) -> None:
                remaining = min(length, MAX_REJECT_DRAIN)
                deadline = time.monotonic() + REJECT_DRAIN_TIMEOUT
                previous_timeout = self.connection.gettimeout()
                try:
                    while remaining > 0:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            break
                        self.connection.settimeout(timeout)
                        chunk = self.rfile.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except (OSError, TimeoutError):
                    pass
                finally:
                    self.connection.settimeout(previous_timeout)

            def _send_html(self, body: str, status: int = 200) -> None:
                data = body.encode("utf-8")
                self._send_bytes(data, "text/html; charset=utf-8", status)

            def _send_bytes(
                self,
                body: bytes,
                content_type: str,
                status: int = 200,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, body: dict, status: int = 200) -> None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                if self.close_connection:
                    self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def _send_download(self, body: bytes, filename: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{filename}"'
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        start_port = self.port
        for port in range(start_port, start_port + 20):
            try:
                self._httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
                self.port = self._httpd.server_port
                break
            except OSError:
                logger.warning("Port %s already in use, trying %s", port, port + 1)
        if self._httpd is None:
            raise OSError(f"No available localhost port in range {start_port}-{start_port + 19}")

        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="aw-coach-interactive-web",
        )
        self._thread.start()
        self._write_bootstrap_file()

    def add_correction(self, slice_id: str, corrected_type: str) -> dict:
        if corrected_type not in VALID_ACTIVITY_TYPES:
            raise ValueError(f"Invalid corrected_type: {corrected_type}")

        with self._refresh_lock:
            item = self._timeline_by_id.get(slice_id)
            if item is None:
                raise ValueError(f"Unknown slice_id: {slice_id}")

            index = int(slice_id)
            source_slice = self._slices[index]
            source_rule = self._rules[index]
            if corrected_type == source_rule.activity_type:
                raise ValueError("The corrected type is identical to the current type")
            storage = Storage(self.config.db_path)
            try:
                storage.add_correction(
                    timestamp=source_slice.start.isoformat(),
                    app=source_slice.primary_app,
                    title=source_slice.primary_title,
                    original_type=source_rule.activity_type,
                    corrected_type=corrected_type,
                )
            finally:
                storage.close()
        return {
            "ok": True,
            "slice_id": slice_id,
            "app": source_slice.primary_app,
            "original_type": source_rule.activity_type,
            "corrected_type": corrected_type,
        }

    def get_report_page(self, path: str) -> str:
        from aw_coach.reports.presentation import split_report_audit

        prefix = "/reports/"
        suffix = ".html"
        if not path.startswith(prefix) or not path.endswith(suffix):
            raise DashboardNotFoundError("Daily report not found")
        day = path[len(prefix) : -len(suffix)]
        try:
            target = date_type.fromisoformat(day)
        except ValueError as exc:
            raise DashboardNotFoundError("Daily report not found") from exc
        report_path = self.config.reports_dir / "daily" / f"{target.isoformat()}.md"
        try:
            markdown = report_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise DashboardNotFoundError("Daily report not found") from exc
        main_markdown, audit_markdown = split_report_audit(markdown)
        return render_template(
            "report.html",
            {
                "target_date": target.isoformat(),
                "report_main": html_lib.escape(main_markdown, quote=True),
                "report_audit": html_lib.escape(audit_markdown, quote=True),
                "audit_hidden": "" if audit_markdown else "hidden",
            },
        )

    def get_report_api(self, raw_path: str) -> dict:
        from aw_coach.reports.service import ReportService

        parsed = urlparse(raw_path)
        parts = parsed.path.strip("/").split("/")
        query = parse_qs(parsed.query)
        with Storage(self.config.db_path) as storage:
            service = ReportService(self.config, storage)
            if parts == ["api", "reports"]:
                kind = str(query.get("kind", ["daily"])[-1])
                raw_start = str(
                    query.get("start", [self.target.isoformat()])[-1]
                )
                try:
                    period_start = date_type.fromisoformat(raw_start)
                except ValueError as exc:
                    raise ValueError("start must be an ISO date") from exc
                document = service.get(kind, period_start)
                if document is None:
                    raise DashboardNotFoundError("Report not found")
                return {"document": document}
            if len(parts) == 3 and parts[:2] == ["api", "reports"]:
                document = service.get_by_id(_positive_int(parts[2], "report id"))
                if document is None:
                    raise DashboardNotFoundError("Report not found")
                return {"document": document}
            if (
                len(parts) == 4
                and parts[:2] == ["api", "reports"]
                and parts[3] == "revisions"
            ):
                report_id = _positive_int(parts[2], "report id")
                if service.get_by_id(report_id) is None:
                    raise DashboardNotFoundError("Report not found")
                return {"items": service.revisions(report_id)}
        raise DashboardNotFoundError("Report endpoint not found")

    def get_report_download(self, path: str) -> tuple[bytes, str]:
        from aw_coach.reports.service import ReportService

        parts = path.strip("/").split("/")
        if (
            len(parts) != 4
            or parts[:2] != ["api", "reports"]
            or parts[3] != "download"
        ):
            raise DashboardNotFoundError("Report download not found")
        report_id = _positive_int(parts[2], "report id")
        with Storage(self.config.db_path) as storage:
            document = ReportService(self.config, storage).get_by_id(report_id)
        if document is None:
            raise DashboardNotFoundError("Report not found")
        filename = f"{document['kind']}-{document['period_start']}.md"
        return str(document["content_md"]).encode("utf-8"), filename

    def update_report_api(self, path: str, payload: dict) -> dict:
        from aw_coach.reports.service import ReportService

        parts = path.strip("/").split("/")
        if len(parts) not in {3, 4} or parts[:2] != ["api", "reports"]:
            raise DashboardNotFoundError("Report endpoint not found")
        report_id = _positive_int(parts[2], "report id")
        version = _non_negative_int(payload.get("version"), "version")
        with Storage(self.config.db_path) as storage:
            service = ReportService(self.config, storage)
            if service.get_by_id(report_id) is None:
                raise DashboardNotFoundError("Report not found")
            if len(parts) == 3:
                content = payload.get("content_md")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("content_md must be a non-empty string")
                if len(content.encode("utf-8")) > MAX_REQUEST_BODY:
                    raise ValueError("content_md is too large")
                document = service.save_edit(
                    report_id, content, expected_version=version
                )
                return {"ok": True, "document": document}
            if parts[3] == "restore":
                revision = _positive_int(payload.get("revision"), "revision")
                try:
                    document = service.restore(
                        report_id,
                        revision,
                        expected_version=version,
                        expected_candidate=(
                            revision if payload.get("accept_candidate") is True else None
                        ),
                    )
                except KeyError as exc:
                    raise DashboardNotFoundError("Report revision not found") from exc
                return {"ok": True, "document": document}
        raise DashboardNotFoundError("Report endpoint not found")

    def get_privacy_state(self) -> dict:
        screenshot = self.config.screenshot
        consent_granted = bool(getattr(screenshot, "consent_granted", True))
        consent_version = int(
            getattr(
                screenshot,
                "consent_version",
                CURRENT_SCREENSHOT_CONSENT_VERSION if consent_granted else 0,
            )
        )
        return {
            "screenshot_enabled": bool(
                screenshot.enabled and consent_granted
            ),
            "configured_enabled": bool(screenshot.enabled),
            "consent_version": consent_version,
            "current_consent_version": CURRENT_SCREENSHOT_CONSENT_VERSION,
            "review_required": not consent_granted,
            "remote_vision_enabled": bool(self.config.vision.enabled),
            "raw_images_persisted": False,
            "local_ocr": "opportunistic",
        }

    def update_privacy_consent(self, payload: dict) -> dict:
        from aw_coach.cli import _update_config_values
        accepted = payload.get("accepted")
        if not isinstance(accepted, bool):
            raise ValueError("accepted must be a boolean")
        source_path = self.config.source_path
        if source_path is None:
            raise ValueError("Config source is unavailable; use aw-coach privacy review")
        _update_config_values(
            {
                "screenshot.enabled": accepted,
                "screenshot.consent_version": CURRENT_SCREENSHOT_CONSENT_VERSION,
            },
            config_path=source_path,
        )
        self.config.screenshot.enabled = accepted
        self.config.screenshot.consent_version = CURRENT_SCREENSHOT_CONSENT_VERSION
        return {"ok": True, **self.get_privacy_state()}

    def get_dashboard_v2(self, raw_path: str) -> dict:
        parsed = urlparse(raw_path)
        path = parsed.path
        query = parse_qs(parsed.query)
        day = str(query.get("date", [self.target.isoformat()])[-1])
        if path == "/api/v2/trends":
            return self.dashboard_data.get_trends(
                day, int(query.get("days", ["7"])[-1]), query.get("project", [""])[-1]
            )
        if path == "/api/v2/day":
            return self.dashboard_data.get_day(day)
        if path == "/api/v2/raw-events":
            return self.dashboard_data.get_raw_events(
                day,
                cursor=str(query.get("cursor", [""])[-1]),
                limit=int(query.get("limit", ["50"])[-1]),
                query=str(query.get("q", [""])[-1]),
            )
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:3] == ["api", "v2", "visual-attempts"]:
            return self.dashboard_data.get_visual_attempt(int(parts[3]), day)
        if len(parts) == 4 and parts[:3] == ["api", "v2", "stages"]:
            return self.dashboard_data.get_stage(parts[3], day)
        raise DashboardNotFoundError("Dashboard endpoint not found")

    def update_dashboard_v2(self, path: str, payload: dict) -> dict:
        parts = path.strip("/").split("/")
        day = str(payload.get("date") or self.target.isoformat())
        if (
            len(parts) == 5
            and parts[:3] == ["api", "v2", "stages"]
            and parts[4] == "key"
        ):
            is_key = payload.get("is_key")
            if not isinstance(is_key, bool):
                raise ValueError("is_key must be a boolean")
            return self.dashboard_data.set_stage_key(
                parts[3], day, is_key, self._dashboard_version(payload)
            )
        if (
            len(parts) == 5
            and parts[:3] == ["api", "v2", "stages"]
            and parts[4] == "corrections"
        ):
            return self.dashboard_data.correct_stage(
                parts[3],
                day,
                str(payload.get("corrected_type") or ""),
                str(payload.get("scope") or ""),
                self._dashboard_version(payload),
            )
        if (
            len(parts) == 5
            and parts[:3] == ["api", "v2", "corrections"]
            and parts[4] == "undo"
        ):
            return self.dashboard_data.undo_correction(int(parts[3]))
        if (
            len(parts) == 5
            and parts[:3] == ["api", "v2", "day"]
            and parts[4] == "summary"
        ):
            return self.dashboard_data.generate_summary(parts[3])
        raise DashboardNotFoundError("Dashboard endpoint not found")

    @staticmethod
    def _dashboard_version(payload: dict) -> int:
        value = payload.get("version")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("version must be a non-negative integer")
        return value

    def generate_summary(self) -> dict:
        if self._analysis is None:
            raise ValueError("Analysis is not ready.")

        storage = Storage(self.config.db_path)
        try:
            cost_controller = CostController(self.config.cost, storage)
            corrections = storage.get_corrections_last_30_days()
            summary = generate_ai_summary(
                self._analysis,
                self.config,
                corrections=corrections,
                cost_controller=cost_controller,
            )
        finally:
            storage.close()

        return {
            "ok": True,
            "summary": summary,
        }

    def get_screenshot_events(self) -> dict:
        storage = Storage(self.config.db_path)
        try:
            day = self.target.isoformat()
            rows = storage.get_screenshot_events(day)
            return {"events": [self._format_screenshot_event(row) for row in rows]}
        finally:
            storage.close()

    def get_daily_insights(self) -> dict:
        storage = Storage(self.config.db_path)
        try:
            day = self.target.isoformat()
            rows = storage.get_daily_insights(day)
            if not rows:
                from aw_coach.daily_insights import generate_daily_insights

                insights = generate_daily_insights(self.target, storage, self._analysis)
                rows = [item.to_dict() for item in insights]
            return {"items": [self._format_daily_insight(row) for row in rows]}
        finally:
            storage.close()

    def get_work_content(self) -> dict:
        from aw_coach.work_content_pipeline import get_or_generate_work_content

        storage = Storage(self.config.db_path)
        try:
            return {
                "items": get_or_generate_work_content(
                    storage, self.target, config=self.config, analysis=self._analysis
                )
            }
        finally:
            storage.close()

    def get_visual_timeline(self) -> dict:
        storage = Storage(self.config.db_path)
        try:
            day = self.target.isoformat()
            min_confidence = getattr(
                getattr(self.config, "vision", None),
                "min_confidence",
                0.55,
            )
            items = build_visual_timeline(
                storage.get_task_timeline(day),
                storage.get_screenshot_events(day),
                min_confidence=min_confidence,
            )
            screenshot_enabled = bool(
                self.config.screenshot.enabled
                and getattr(self.config.screenshot, "consent_granted", True)
            )
            return {
                "items": items,
                "status": (
                    "disabled"
                    if not screenshot_enabled
                    else "ready"
                    if items
                    else "collecting"
                ),
                "screenshot_enabled": screenshot_enabled,
                "vision_enabled": bool(self.config.vision.enabled),
            }
        finally:
            storage.close()

    @staticmethod
    def _format_screenshot_event(row: dict) -> dict:
        item = dict(row)
        timestamp = str(item.get("timestamp") or "")
        if timestamp:
            try:
                item["local_timestamp"] = format_local_timestamp(timestamp)
                item["time"] = parse_stored_timestamp(timestamp).astimezone().strftime("%H:%M")
            except (TypeError, ValueError):
                item["time"] = timestamp[11:16] if len(timestamp) >= 16 else timestamp

        app = item.get("app") or "unknown_app"
        title = item.get("title") or "unknown_title"
        note_parts = [f"{app} / {title}"]
        if item.get("content_type"):
            note_parts.append(f"[{item['content_type']}]")
        if item.get("trigger_reason"):
            note_parts.append(f"trigger={item['trigger_reason']}")
        if item.get("ocr_text"):
            text = str(item["ocr_text"]).strip().replace("\n", " ")
            if len(text) > 120:
                text = text[:117] + "..."
            note_parts.append(f"OCR: {text}")
        item["note"] = " ".join(note_parts)
        return item

    @staticmethod
    def _format_daily_insight(row: dict) -> dict:
        item = dict(row)
        title = str(item.get("title") or "")
        body = str(item.get("body") or "")
        item["summary"] = f"{title}: {body}" if title and body else title or body
        return item

    def stop(self) -> None:
        if self._httpd is not None:
            thread = self._thread
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=5)
            self._thread = None
            self._rotate_auth_tokens()
            self.bootstrap_path.unlink(missing_ok=True)
