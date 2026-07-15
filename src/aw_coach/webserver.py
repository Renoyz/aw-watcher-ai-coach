"""Tiny HTTP server to serve reports dashboard via localhost.

Avoids Snap Firefox / Chromium restrictions on file:// URLs inside
hidden directories like ~/.local.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
from http.cookies import SimpleCookie
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlencode, urlparse

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8899


SESSION_COOKIE = "aw_coach_report_session"
MAX_REQUEST_BODY = 64 * 1024


class _SecureReportHandler(SimpleHTTPRequestHandler):
    """Authenticate localhost report reads and add browser security headers."""

    def __init__(
        self,
        *args,
        session_token: str,
        consume_bootstrap: Callable[[str], bool],
        port: int,
        db_path: Optional[Path],
        **kwargs,
    ):
        self._session_token = session_token
        self._consume_bootstrap = consume_bootstrap
        self._port = port
        self._db_path = db_path
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args) -> None:
        logger.debug(format % args)

    def do_GET(self) -> None:
        if not self._authorize_request():
            return
        path = urlparse(self.path).path
        if path in {"/api/inbox", "/api/messages"}:
            self._serve_action_center(path)
            return
        super().do_GET()

    def do_POST(self) -> None:
        if not self._authorize_request() or not self._validate_origin():
            return
        if self._db_path is None:
            self.send_error(404)
            return
        payload = self._read_json_body()
        if payload is None:
            return
        path = urlparse(self.path).path
        try:
            from aw_coach.storage import Storage

            if path == "/api/inbox/respond":
                item_id = self._positive_int(payload.get("id"), "id")
                action = self._inbox_action(payload.get("action"))
                with Storage(self._db_path) as storage:
                    result = storage.resolve_inbox_item(item_id, action)
                if result == "not_found":
                    self._send_json({"error": "Inbox item not found"}, status=404)
                    return
                if result == "conflict":
                    self._send_json(
                        {"error": "Inbox item is already resolved"}, status=409
                    )
                    return
                self._send_json({"ok": True, "id": item_id, "status": action})
                return
            if path == "/api/inbox/bulk-respond":
                ids = self._positive_ids(payload.get("ids"))
                action = self._inbox_action(payload.get("action"))
                with Storage(self._db_path) as storage:
                    outcomes = storage.resolve_inbox_items(ids, action)
                self._send_json(
                    {"ok": True, "status": action, "outcomes": outcomes}
                )
                return
            if path == "/api/messages/read":
                mark_all = payload.get("all") is True
                message_ids: Optional[list[int]] = (
                    None if mark_all else self._positive_ids(payload.get("ids"))
                )
                with Storage(self._db_path) as storage:
                    updated = storage.mark_messages_read(
                        message_ids, all_messages=mark_all
                    )
                self._send_json({"ok": True, "updated": updated})
                return
            self.send_error(404)
        except (TypeError, ValueError) as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception:
            logger.exception("Report action center update failed")
            self._send_json({"error": "Action center update failed"}, status=500)

    def do_HEAD(self) -> None:
        if self._authorize_request():
            super().do_HEAD()

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; connect-src 'self'; "
            "style-src 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        super().end_headers()

    def _serve_action_center(self, path: str) -> None:
        if self._db_path is None:
            self.send_error(404)
            return
        try:
            from aw_coach.storage import Storage
            from aw_coach.time_utils import format_local_timestamp

            with Storage(self._db_path) as storage:
                if path == "/api/inbox":
                    items = storage.get_inbox_items(limit=50)
                    health = storage.get_inbox_health()
                    for item in items:
                        item["local_timestamp"] = format_local_timestamp(
                            item["timestamp"]
                        )
                        item["local_last_seen"] = format_local_timestamp(
                            item.get("last_seen_at") or item["timestamp"]
                        )
                    self._send_json(
                        {"items": items, "counts": health["counts"]}
                    )
                    return
                items = storage.get_messages(limit=50)
                health = storage.get_message_health()
                for item in items:
                    item["local_timestamp"] = format_local_timestamp(
                        item["timestamp"]
                    )
                self._send_json({"items": items, "counts": health["counts"]})
        except Exception:
            logger.exception("Report action center read failed")
            self._send_json({"error": "Action center unavailable"}, status=500)

    def _validate_origin(self) -> bool:
        host = self.headers.get("Host", "")
        origin = urlparse(self.headers.get("Origin", ""))
        if origin.scheme != "http" or origin.netloc.lower() != host.lower():
            self.send_error(403, "Cross-origin request rejected")
            return False
        return True

    def _read_json_body(self) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json({"error": "Invalid Content-Length"}, status=400)
            return None
        if length < 0 or length > MAX_REQUEST_BODY:
            status = 413 if length > MAX_REQUEST_BODY else 400
            self._send_json({"error": "Invalid request body size"}, status=status)
            return None
        content_type = self.headers.get("Content-Type", "")
        if length and not content_type.lower().startswith("application/json"):
            self._send_json(
                {"error": "Content-Type must be application/json"}, status=415
            )
            return None
        try:
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "Invalid JSON body"}, status=400)
            return None
        if not isinstance(payload, dict):
            self._send_json({"error": "JSON body must be an object"}, status=400)
            return None
        return payload

    @staticmethod
    def _positive_int(value, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
        return int(value)

    @classmethod
    def _positive_ids(cls, value) -> list[int]:
        if not isinstance(value, list) or not value or len(value) > 50:
            raise ValueError("ids must be a non-empty list of at most 50 items")
        return [cls._positive_int(item, "id") for item in value]

    @staticmethod
    def _inbox_action(value) -> str:
        action = str(value or "").strip().lower()
        action = {"accept": "accepted", "dismiss": "dismissed"}.get(
            action, action
        )
        if action not in {"accepted", "dismissed"}:
            raise ValueError("action must be accept or dismiss")
        return action

    def _send_json(self, body: dict, status: int = 200) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorize_request(self) -> bool:
        host = self.headers.get("Host", "")
        if host.lower() not in {f"127.0.0.1:{self._port}", f"localhost:{self._port}"}:
            self.send_error(421, "Invalid Host header")
            return False

        parsed = urlparse(self.path)
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get(SESSION_COOKIE)
            authenticated = bool(
                morsel and hmac.compare_digest(morsel.value, self._session_token)
            )
        except Exception:
            authenticated = False
        if authenticated:
            return True

        supplied = parse_qs(parsed.query).get("token", [])
        if supplied and self._consume_bootstrap(supplied[-1]):
            self.send_response(303)
            self.send_header("Location", parsed.path or "/")
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={self._session_token}; Path=/; "
                "HttpOnly; SameSite=Strict",
            )
            self.end_headers()
            return False

        self.send_error(401, "Authentication required")
        return False


class ReportServer:
    """Serve the reports/web directory over HTTP."""

    def __init__(
        self,
        web_dir: Path,
        port: int = DEFAULT_PORT,
        db_path: Optional[Path] = None,
    ):
        self.web_dir = web_dir.resolve()
        self.port = port
        self.db_path = Path(db_path).resolve() if db_path is not None else None
        self._httpd: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._bootstrap_token = secrets.token_urlsafe(32)
        self._session_token = secrets.token_urlsafe(32)
        self._bootstrap_consumed = False
        self._bootstrap_lock = threading.Lock()

    @property
    def dashboard_url(self) -> str:
        query = urlencode({"token": self._bootstrap_token})
        return f"http://127.0.0.1:{self.port}/index.html?{query}"

    def _consume_bootstrap_token(self, supplied: str) -> bool:
        """Atomically exchange the one-time bootstrap token."""
        with self._bootstrap_lock:
            if self._bootstrap_consumed:
                return False
            if not hmac.compare_digest(supplied, self._bootstrap_token):
                return False
            self._bootstrap_consumed = True
            return True

    def _rotate_auth_tokens(self) -> None:
        with self._bootstrap_lock:
            self._bootstrap_token = secrets.token_urlsafe(32)
            self._session_token = secrets.token_urlsafe(32)
            self._bootstrap_consumed = False

    def start(self) -> bool:
        if self._thread is not None:
            return True

        start_port = self.port
        for port in range(start_port, start_port + 20):
            try:
                def handler_class(*args, **kwargs):
                    return _SecureReportHandler(
                        *args,
                        directory=str(self.web_dir),
                        session_token=self._session_token,
                        consume_bootstrap=self._consume_bootstrap_token,
                        port=self.port,
                        db_path=self.db_path,
                        **kwargs,
                    )

                self._httpd = HTTPServer(("127.0.0.1", port), handler_class)
                self.port = self._httpd.server_port
                break
            except OSError:
                logger.warning(f"Port {port} already in use, trying {port + 1}")

        if self._httpd is None:
            raise OSError(
                f"No available localhost port in range {start_port}-{start_port + 19}"
            )

        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="aw-coach-webserver",
        )
        self._thread.start()
        logger.info(
            f"Report server started at http://127.0.0.1:{self.port}/ "
            f"(serving {self.web_dir})"
        )
        return True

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
            logger.info("Report server stopped")
