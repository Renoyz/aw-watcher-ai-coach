from __future__ import annotations

import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

TASK_NAME = "aw-coach"
TASK_DESCRIPTION = "ActivityWatch AI Coach background daemon"


class ServiceError(RuntimeError):
    """Base error for service installer operations."""


class ServiceUnsupportedError(ServiceError):
    """Raised when service operations are not available on the current platform."""


Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ServiceStatus:
    installed: bool
    state: str = "NotInstalled"
    daemon_pids: tuple[int, ...] = ()


class ServiceManager:
    def __init__(
        self,
        project_root: Path,
        data_dir: Path,
        runner: Optional[Runner] = None,
        unit_dir: Optional[Path] = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.data_dir = Path(data_dir)
        self.runner = runner or subprocess.run
        self.unit_dir = Path(unit_dir) if unit_dir else Path.home() / ".config/systemd/user"

    def install(self) -> None:
        if platform.system() == "Linux":
            self._install_linux()
            return
        self._require_windows()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        result = self._run_powershell(self._install_script(), check=False)
        if result.returncode == 0:
            return
        if self._is_access_denied(result):
            self._run_powershell(self._install_runkey_script())
            return
        self._raise_service_error(result)

    def uninstall(self) -> None:
        if platform.system() == "Linux":
            self._uninstall_linux()
            return
        self._require_windows()
        self._run_powershell(self._uninstall_script())

    def start(self) -> None:
        if platform.system() == "Linux":
            if shutil.which("systemctl") is None:
                raise ServiceUnsupportedError(
                    "Linux service management requires systemctl."
                )
            self._run_systemctl("start", f"{TASK_NAME}.service")
            return
        self._require_windows()
        self._run_powershell(self._start_script())

    def stop(self) -> None:
        if platform.system() == "Linux":
            if shutil.which("systemctl") is None:
                raise ServiceUnsupportedError(
                    "Linux service management requires systemctl."
                )
            self._run_systemctl("stop", f"{TASK_NAME}.service")
            return
        self._require_windows()
        self._run_powershell(self._stop_script())

    def status(self) -> ServiceStatus:
        if platform.system() == "Linux":
            return self._linux_status()
        self._require_windows()
        result = self._run_powershell(self._status_script(), check=True)
        output = (result.stdout or "").strip()
        state = "NotInstalled"
        daemon_pids: list[int] = []
        valid_states = {
            "Ready",
            "Running",
            "Disabled",
            "Queued",
            "Unknown",
            "RunKey",
            "NotInstalled",
        }
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue
            match = re.fullmatch(r"PID:(\d+)", line)
            if match:
                daemon_pids.append(int(match.group(1)))
            elif line in valid_states:
                state = line
        return ServiceStatus(
            installed=state != "NotInstalled",
            state=state,
            daemon_pids=tuple(daemon_pids),
        )

    def _require_windows(self) -> None:
        if platform.system() != "Windows":
            raise ServiceUnsupportedError(
                "Service management is available on Windows Task Scheduler and "
                "Linux systemd user sessions."
            )

    @property
    def unit_path(self) -> Path:
        return self.unit_dir / f"{TASK_NAME}.service"

    def _install_linux(self) -> None:
        if shutil.which("systemctl") is None:
            raise ServiceUnsupportedError("Linux service management requires systemctl.")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        self.unit_path.write_text(self._linux_unit(), encoding="utf-8")
        self._run_systemctl("daemon-reload")
        # Remove legacy default.target symlinks before enabling the current
        # graphical-session target.  A restart is required because an already
        # running process never receives environment variables imported later
        # by the desktop session.
        self._run_systemctl("disable", f"{TASK_NAME}.service", check=False)
        self._run_systemctl("enable", f"{TASK_NAME}.service")
        self._run_systemctl("restart", f"{TASK_NAME}.service")

    def _uninstall_linux(self) -> None:
        if shutil.which("systemctl") is None:
            raise ServiceUnsupportedError("Linux service management requires systemctl.")
        self._run_systemctl(
            "disable", "--now", f"{TASK_NAME}.service", check=False
        )
        self.unit_path.unlink(missing_ok=True)
        self._run_systemctl("daemon-reload")

    def _linux_status(self) -> ServiceStatus:
        if shutil.which("systemctl") is None:
            raise ServiceUnsupportedError("Linux service management requires systemctl.")
        result = self._run_systemctl(
            "show",
            f"{TASK_NAME}.service",
            "--property=LoadState",
            "--property=ActiveState",
            "--property=MainPID",
            check=False,
        )
        values = {}
        for line in (result.stdout or "").splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key] = value
        installed = values.get("LoadState") not in {None, "not-found"}
        active = values.get("ActiveState", "unknown")
        state = {
            "active": "Running",
            "inactive": "Ready",
            "failed": "Failed",
            "activating": "Queued",
            "deactivating": "Queued",
        }.get(active, "Unknown" if installed else "NotInstalled")
        raw_pid = values.get("MainPID", "0")
        daemon_pids = (
            (int(raw_pid),) if raw_pid.isdigit() and int(raw_pid) > 0 else ()
        )
        return ServiceStatus(installed=installed, state=state, daemon_pids=daemon_pids)

    def _linux_unit(self) -> str:
        python = _quote_systemd(str(Path(sys.executable)))
        source_path = self._source_pythonpath()
        environment = (
            f'Environment="PYTHONPATH={_escape_systemd_environment(str(source_path))}"\n'
            if source_path
            else ""
        )
        stdout_target = self.data_dir / "aw-coach-daemon.log"
        stderr_target = self.data_dir / "aw-coach-daemon.err.log"
        return (
            "[Unit]\n"
            f"Description={TASK_DESCRIPTION}\n"
            "PartOf=graphical-session.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"{environment}"
            f"ExecStart={python} -m aw_coach.daemon\n"
            "Restart=on-failure\n"
            "RestartSec=5\n"
            f"StandardOutput=append:{stdout_target}\n"
            f"StandardError=append:{stderr_target}\n"
            "NoNewPrivileges=true\n"
            "PrivateTmp=true\n\n"
            "[Install]\n"
            "WantedBy=graphical-session.target\n"
        )

    def _run_systemctl(
        self, *arguments: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = self.runner(
            ["systemctl", "--user", *arguments], capture_output=True, text=True
        )
        if check and result.returncode != 0:
            self._raise_service_error(result)
        return result

    def _python_executable(self) -> Path:
        pythonw = shutil.which("pythonw.exe")
        if pythonw is None:
            return Path(self._default_python_executable())
        return Path(pythonw)

    def _default_python_executable(self) -> str:
        return str(Path(sys.executable))

    def _source_pythonpath(self) -> Optional[Path]:
        candidate = self.project_root / "src"
        if (candidate / "aw_coach").exists():
            return candidate
        return None

    def _install_script(self) -> str:
        argument = self._quote_ps_double(self._powershell_launch_arguments())
        return (
            "$action = New-ScheduledTaskAction -Execute 'powershell.exe' "
            f"-Argument {argument}; "
            "$trigger = New-ScheduledTaskTrigger -AtLogOn; "
            "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -RestartCount 3 "
            "-RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable:$true; "
            "$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME "
            "-LogonType Interactive -RunLevel Limited; "
            f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Description "
            f"'{TASK_DESCRIPTION}' -Action $action -Trigger $trigger "
            "-Settings $settings -Principal $principal -Force"
        )

    def _install_runkey_script(self) -> str:
        run_key_path = self._quote_ps(self._run_key_path())
        run_key_name = self._quote_ps(self._run_key_name())
        run_key_value = self._quote_ps(self._run_key_value())
        return (
            f"New-Item -Path {run_key_path} -Force | Out-Null; "
            f"New-ItemProperty -Path {run_key_path} -Name {run_key_name} "
            f"-Value {run_key_value} -PropertyType String -Force"
        )

    def _start_script(self) -> str:
        run_key_path = self._quote_ps(self._run_key_path())
        run_key_name = self._quote_ps(self._run_key_name())
        # Start-Process -ArgumentList mangles the nested quoting of the daemon
        # command, so launch the raw Run-key command line verbatim via WMI,
        # which is exactly how Explorer starts it at logon.
        return (
            "$task = Get-ScheduledTask -TaskName 'aw-coach' -ErrorAction SilentlyContinue; "
            "if ($task) { "
            "Start-ScheduledTask -TaskName 'aw-coach' "
            "} else { "
            f"$cmd = (Get-ItemProperty -Path {run_key_path} -Name {run_key_name} "
            f"-ErrorAction SilentlyContinue).{run_key_name}; "
            "if ($cmd) { "
            "Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            "-Arguments @{ CommandLine = $cmd } | Out-Null "
            "}}"
        )

    def _stop_script(self) -> str:
        return (
            "$currentPid = $PID; "
            "Stop-ScheduledTask -TaskName 'aw-coach' -ErrorAction SilentlyContinue; "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.ProcessId -ne $currentPid "
            "-and $_.Name -in @('python.exe', 'pythonw.exe') "
            "-and $_.CommandLine -like '*-m aw_coach.daemon*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId "
            "-Force -ErrorAction SilentlyContinue }"
        )

    def _status_script(self) -> str:
        run_key_path = self._quote_ps(self._run_key_path())
        run_key_name = self._quote_ps(self._run_key_name())
        return (
            "$task = Get-ScheduledTask -TaskName 'aw-coach' -ErrorAction SilentlyContinue; "
            "if ($task) { $state = $task.State } "
            f"elseif (Get-ItemProperty -Path {run_key_path} -Name {run_key_name} "
            "-ErrorAction SilentlyContinue) { $state = 'RunKey' } "
            "else { $state = 'NotInstalled' }; "
            "Write-Output $state; "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -in @('python.exe', 'pythonw.exe') "
            "-and $_.CommandLine -like '*-m aw_coach.daemon*' } | "
            'ForEach-Object { "PID:$($_.ProcessId)" }'
        )

    def _uninstall_script(self) -> str:
        run_key_path = self._quote_ps(self._run_key_path())
        run_key_name = self._quote_ps(self._run_key_name())
        return (
            "$task = Get-ScheduledTask -TaskName 'aw-coach' -ErrorAction SilentlyContinue; "
            "if ($task) { Unregister-ScheduledTask -TaskName 'aw-coach' -Confirm:$false }; "
            f"Remove-ItemProperty -Path {run_key_path} -Name {run_key_name} "
            "-ErrorAction SilentlyContinue"
        )

    def _daemon_command(self) -> str:
        python_executable = self._quote_ps(self._python_executable())
        log_file = self._quote_ps(self.data_dir / "aw-coach-daemon.log")
        err_file = self._quote_ps(self.data_dir / "aw-coach-daemon.err.log")
        pythonpath = self._source_pythonpath()
        commands = []
        if pythonpath:
            commands.append(f"$env:PYTHONPATH = {self._quote_ps(pythonpath)}")
        # PowerShell stream redirection (`*>`/`2>`) spawns pipes that the
        # launcher closes when it exits, killing the GUI-subsystem pythonw on
        # its first write. Start-Process redirects via inherited file handles
        # instead, so the detached daemon keeps running and logging.
        commands.append(
            f"Start-Process -FilePath {python_executable} "
            "-ArgumentList '-m aw_coach.daemon' "
            f"-RedirectStandardOutput {log_file} "
            f"-RedirectStandardError {err_file} "
            "-WindowStyle Hidden"
        )
        return "; ".join(commands)

    def _powershell_launch_arguments(self) -> str:
        # The daemon command contains only single-quoted PowerShell strings,
        # so plain double quotes safely group it as one argv element for
        # powershell.exe. Do NOT use _quote_ps_double here: nothing will
        # unescape the backticks, and `` `$ `` would break $env:PYTHONPATH
        # when Explorer/Task Scheduler runs this command line directly.
        return (
            '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "'
            + self._daemon_command()
            + '"'
        )

    def _powershell_launch_command(self) -> str:
        return "powershell.exe " + self._powershell_launch_arguments()

    def _run_key_path(self) -> str:
        return "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run"

    def _run_key_name(self) -> str:
        return "aw-coach"

    def _run_key_value(self) -> str:
        return self._powershell_launch_command()

    def _run_powershell(self, script: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        command = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ]
        result = self.runner(command, capture_output=True, text=True)
        if check and result.returncode != 0:
            self._raise_service_error(result)
        return result

    def _raise_service_error(self, result: subprocess.CompletedProcess[str]) -> None:
        msg = result.stderr or result.stdout or "PowerShell command failed"
        raise ServiceError(msg.strip())

    def _is_access_denied(self, result: subprocess.CompletedProcess[str]) -> bool:
        output = f"{result.stderr or ''}\n{result.stdout or ''}".lower()
        return "access is denied" in output or "0x80070005" in output

    def _quote_ps(self, value: Union[Path, str]) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    def _quote_ps_double(self, value: str) -> str:
        escaped = str(value).replace("`", "``").replace('"', '`"').replace("$", "`$")
        return f'"{escaped}"'


def _quote_systemd(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _escape_systemd_environment(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
