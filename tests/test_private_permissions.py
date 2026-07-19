from __future__ import annotations

import os
from pathlib import Path

import pytest

from aw_coach.private_permissions import PermissionStatus, ensure_private_path


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are unavailable on Windows")
def test_posix_private_permissions_use_expected_modes(tmp_path, monkeypatch) -> None:
    directory = tmp_path / "data"
    directory.mkdir()
    target = directory / "secret.toml"
    target.write_text("secret", encoding="utf-8")
    monkeypatch.setattr("aw_coach.private_permissions._is_windows", lambda: False)

    assert ensure_private_path(directory).ok
    assert ensure_private_path(target).ok
    assert directory.stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o600


def test_windows_acl_failure_is_reported_without_raising(tmp_path, monkeypatch) -> None:
    target = tmp_path / "secret.toml"
    target.write_text("secret", encoding="utf-8")
    monkeypatch.setattr("aw_coach.private_permissions._is_windows", lambda: True)
    monkeypatch.setattr(
        "aw_coach.private_permissions._ensure_windows_acl",
        lambda _path, recursive=False: PermissionStatus(False, "access denied"),
    )

    status = ensure_private_path(target)

    assert status == PermissionStatus(False, "access denied")


def test_permission_status_line_includes_warning_path() -> None:
    from aw_coach.private_permissions import format_permission_health

    statuses = [(Path("secret.toml"), PermissionStatus(False, "access denied"))]

    assert format_permission_health(statuses) == "warning secret.toml: access denied"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL integration test")
def test_windows_private_directory_keeps_current_user_access(tmp_path) -> None:
    from aw_coach.private_permissions import ensure_private_data_directory

    target = tmp_path / "private"
    target.mkdir()
    file_path = target / "state.db"
    file_path.write_bytes(b"state")

    assert ensure_private_data_directory(target).ok
    assert file_path.read_bytes() == b"state"
    file_path.write_bytes(b"updated")
