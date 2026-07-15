"""Tests for notification and scheduler modules."""

from unittest.mock import patch

from aw_coach.notify import send_notification


class TestNotify:
    @patch("aw_coach.notify._dbus_notify", return_value=None)
    @patch("aw_coach.notify.subprocess.run")
    @patch("aw_coach.notify.platform.system", return_value="Linux")
    def test_linux_notification(self, mock_system, mock_run, mock_dbus):
        mock_run.return_value.returncode = 0
        result = send_notification("Test Title", "Test Body")
        assert result is True
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        assert args[0] == "notify-send"
        assert "Test Title" in args
        assert "Test Body" in args

    @patch("aw_coach.notify.subprocess.run")
    @patch("aw_coach.notify.platform.system", return_value="Darwin")
    def test_macos_notification(self, mock_system, mock_run):
        mock_run.return_value.returncode = 0
        result = send_notification('Title "quoted"', 'Body\nmalicious " text')
        assert result is True
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        assert args[0] == "osascript"
        assert 'Title "quoted"' not in args[2]
        assert 'Body\nmalicious " text' not in args[2]
        assert args[-2:] == ['Title "quoted"', 'Body\nmalicious " text']

    @patch("aw_coach.notify.subprocess.run")
    @patch("aw_coach.notify.platform.system", return_value="Windows")
    def test_windows_notification_passes_text_as_arguments(self, mock_system, mock_run):
        mock_run.return_value.returncode = 0
        title = 'Title\"); throw "injected"'
        body = "Body\n$(Get-Process)"

        assert send_notification(title, body) is True
        args = mock_run.call_args[0][0]
        script = args[4]
        assert title not in script
        assert body not in script
        assert title not in args
        assert body not in args
        env = mock_run.call_args.kwargs["env"]
        assert env["AW_COACH_NOTIFICATION_TITLE"] == title
        assert env["AW_COACH_NOTIFICATION_BODY"] == body

    @patch("aw_coach.notify._dbus_notify", return_value=None)
    @patch("aw_coach.notify.subprocess.run")
    @patch("aw_coach.notify.platform.system", return_value="Linux")
    def test_nonzero_exit_is_failure(self, mock_system, mock_run, mock_dbus):
        mock_run.return_value.returncode = 1
        assert send_notification("Title", "Body") is False

    @patch("aw_coach.notify._dbus_notify", return_value=None)
    @patch("aw_coach.notify.platform.system", return_value="Linux")
    @patch("aw_coach.notify.subprocess.run", side_effect=FileNotFoundError)
    def test_notification_graceful_failure(self, mock_run, mock_system, mock_dbus):
        result = send_notification("Title", "Body")
        assert result is False
