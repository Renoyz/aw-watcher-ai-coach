"""Best-effort current-user filesystem privacy across supported platforms."""

from __future__ import annotations

import csv
import logging
import os
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PermissionStatus:
    ok: bool
    detail: str = "ok"


def ensure_private_path(path: Path, *, recursive: bool = False) -> PermissionStatus:
    path = Path(path)
    if not path.exists():
        return PermissionStatus(False, "path does not exist")
    if _is_windows():
        status = _ensure_windows_acl(path, recursive=recursive)
    else:
        try:
            path.chmod(0o700 if path.is_dir() else 0o600)
            status = PermissionStatus(True)
        except OSError as exc:
            status = PermissionStatus(False, str(exc))
    if not status.ok:
        logger.warning("Could not restrict permissions for %s: %s", path, status.detail)
    return status


def _is_windows() -> bool:
    return os.name == "nt"


def ensure_private_data_directory(path: Path) -> PermissionStatus:
    """Secure an existing data tree once, then keep its root protected."""
    path = Path(path)
    marker = path / ".private-acl-v1"
    recursive = _is_windows() and not marker.exists()
    status = ensure_private_path(path, recursive=recursive)
    if status.ok and recursive:
        try:
            marker.write_text("current-user ACL applied\n", encoding="utf-8")
            marker_status = ensure_private_path(marker)
            if not marker_status.ok:
                return marker_status
        except OSError as exc:
            return PermissionStatus(False, str(exc))
    return status


@lru_cache(maxsize=1)
def _current_windows_sid() -> str:
    result = subprocess.run(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        raise OSError((result.stderr or result.stdout or "whoami failed").strip())
    row = next(csv.reader([result.stdout.strip()]), [])
    if len(row) < 2 or not row[1].startswith("S-"):
        raise OSError("could not determine current Windows SID")
    return row[1]


def _ensure_windows_acl(path: Path, *, recursive: bool = False) -> PermissionStatus:
    try:
        sid = _current_windows_sid()
        directory = path.is_dir()
        suffix = "(OI)(CI)F" if directory else "F"
        command = [
            "icacls.exe",
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"*{sid}:{suffix}",
            f"*S-1-5-18:{suffix}",
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=60 if recursive else 15,
            check=False,
        )
        if result.returncode != 0:
            return PermissionStatus(
                False, (result.stderr or result.stdout or "icacls failed").strip()
            )
        if recursive and directory:
            reset = subprocess.run(
                ["icacls.exe", str(path / "*"), "/reset", "/T", "/C"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if reset.returncode != 0:
                return PermissionStatus(
                    False, (reset.stderr or reset.stdout or "icacls reset failed").strip()
                )
        return PermissionStatus(True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PermissionStatus(False, str(exc))


def format_permission_health(
    statuses: Iterable[Tuple[Path, PermissionStatus]],
) -> str:
    failures = [f"{path}: {status.detail}" for path, status in statuses if not status.ok]
    return "ok" if not failures else "warning " + "; ".join(failures)
