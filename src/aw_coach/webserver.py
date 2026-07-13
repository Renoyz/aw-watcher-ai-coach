"""Tiny HTTP server to serve reports dashboard via localhost.

Avoids Snap Firefox / Chromium restrictions on file:// URLs inside
hidden directories like ~/.local.
"""

from __future__ import annotations

import hmac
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


class _SecureReportHandler(SimpleHTTPRequestHandler):
    """Authenticate localhost report reads and add browser security headers."""

    def __init__(
        self,
        *args,
        session_token: str,
        consume_bootstrap: Callable[[str], bool],
        port: int,
        **kwargs,
    ):
        self._session_token = session_token
        self._consume_bootstrap = consume_bootstrap
        self._port = port
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args) -> None:
        logger.debug(format % args)

    def do_GET(self) -> None:
        if self._authorize_request():
            super().do_GET()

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
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        super().end_headers()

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

    def __init__(self, web_dir: Path, port: int = DEFAULT_PORT):
        self.web_dir = web_dir.resolve()
        self.port = port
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
