"""Windows Task Scheduler registration, single-instance lock, and catch-up state helpers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

TASK_NAME = "LumiMonitoring"

# Common Windows Task Scheduler "Last Run Result" codes for diagnostics.
TASK_SCHEDULER_RESULT_CODES: dict[str, str] = {
    "0": "Success (0x0)",
    "1": "Incorrect or unknown function / Python script exited with error (0x1)",
    "2": "File not found - verify pythonw.exe or main.py path (0x2)",
    "267009": "Task is currently running (0x41301) - normal for --loop",
    "267011": "Task has not yet run (0x41303)",
    "267014": "Task terminated by user (0x41306)",
    "-2147024894": "System cannot find the file specified (0x80070002)",
    "-2147024629": "Directory name is invalid - check Start In path (0x8007010B)",
}


def resolve_pythonw(prefer_console: bool = False) -> Path:
    """Resolve pythonw.exe in the active interpreter directory (fallback to sys.executable)."""
    exe = Path(sys.executable).resolve()
    if prefer_console or not sys.platform.startswith("win"):
        return exe
    pythonw = exe.with_name("pythonw.exe")
    return pythonw if pythonw.exists() else exe


def build_task_xml(
    python_exe: Path,
    script_path: Path,
    working_dir: Path,
    interval_minutes: int = 15,
    extra_args: str = "--loop",
) -> str:
    """Generate Windows Task Scheduler XML matching Lumi monitoring requirements."""
    user_id = os.environ.get("USERDOMAIN", "")
    username = os.environ.get("USERNAME", "")
    principal_id = f"{user_id}\\{username}" if user_id and username else username

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Lumi legitimate synthetic monitoring (15-min cycle with backoff and circuit breaker).</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Repetition>
        <Interval>PT{max(1, interval_minutes)}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
      {f"<UserId>{escape(principal_id)}</UserId>" if principal_id else ""}
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      {f"<UserId>{escape(principal_id)}</UserId>" if principal_id else ""}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(python_exe))}</Command>
      <Arguments>{escape(f'"{script_path}" {extra_args}'.strip())}</Arguments>
      <WorkingDirectory>{escape(str(working_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, shell=False)


def register_task(
    script_path: Path,
    task_name: str = TASK_NAME,
    interval_minutes: int = 15,
    prefer_console: bool = False,
) -> tuple[bool, str]:
    """Register or update the Windows Scheduled Task via schtasks.exe."""
    if not sys.platform.startswith("win"):
        return False, "Windows Task Scheduler is only supported on Windows."

    xml_content = build_task_xml(
        python_exe=resolve_pythonw(prefer_console=prefer_console),
        script_path=script_path.resolve(),
        working_dir=script_path.resolve().parent,
        interval_minutes=interval_minutes,
    )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".xml", encoding="utf-16", delete=False) as tmp:
            tmp.write(xml_content)
            tmp_path = Path(tmp.name)
        proc = _schtasks("/Create", "/TN", task_name, "/XML", str(tmp_path), "/F")
        return proc.returncode == 0, (proc.stdout or proc.stderr).strip()
    finally:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def unregister_task(task_name: str = TASK_NAME) -> tuple[bool, str]:
    """End any running task instance and remove the Windows Scheduled Task."""
    if not sys.platform.startswith("win"):
        return False, "Windows Task Scheduler is only supported on Windows."
    _schtasks("/End", "/TN", task_name)
    proc = _schtasks("/Delete", "/TN", task_name, "/F")
    return proc.returncode == 0, (proc.stdout or proc.stderr).strip()


def start_task(task_name: str = TASK_NAME) -> tuple[bool, str]:
    """Trigger the registered Windows Scheduled Task immediately."""
    if not sys.platform.startswith("win"):
        return False, "Windows Task Scheduler is only supported on Windows."
    proc = _schtasks("/Run", "/TN", task_name)
    return proc.returncode == 0, (proc.stdout or proc.stderr).strip()


def stop_running_loop(lock_file: Path, task_name: str = TASK_NAME) -> tuple[bool, str]:
    """Stop any running background --loop process and end the scheduled task."""
    messages: list[str] = []
    if sys.platform.startswith("win"):
        end_proc = _schtasks("/End", "/TN", task_name)
        if end_proc.returncode == 0:
            messages.append(f"Ended scheduled task '{task_name}'.")

    if not lock_file.exists():
        return True, " ".join(messages) or "No active monitor.lock file found."

    try:
        pid = int(lock_file.read_text(encoding="utf-8").strip())
    except Exception:
        lock_file.unlink(missing_ok=True)
        return True, "Removed stale monitor.lock."

    if _pid_alive(pid):
        if sys.platform.startswith("win"):
            kill_proc = subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, shell=False)
            messages.append((kill_proc.stdout or kill_proc.stderr).strip())
        else:
            import signal

            os.kill(pid, signal.SIGTERM)
            messages.append(f"Sent SIGTERM to PID {pid}.")
    else:
        messages.append(f"Process {pid} already exited.")

    lock_file.unlink(missing_ok=True)
    return True, " ".join(m for m in messages if m)


def query_task(task_name: str = TASK_NAME) -> tuple[bool, str]:
    """Query scheduled task status and annotate Last Result code if present."""
    if not sys.platform.startswith("win"):
        return False, "Windows Task Scheduler is only supported on Windows."
    proc = _schtasks("/Query", "/TN", task_name, "/V", "/FO", "LIST")
    output = (proc.stdout or proc.stderr).strip()
    if proc.returncode == 0:
        for line in output.splitlines():
            if line.lower().startswith("last result:"):
                code = line.split(":", 1)[1].strip()
                output += f"\nDecoded Last Result: {TASK_SCHEDULER_RESULT_CODES.get(code, 'Unmapped code')}"
                break
    return proc.returncode == 0, output


def load_schedule_state(state_file: Path) -> dict[str, Any]:
    """Load persisted scheduler timestamps from monitor_state.json."""
    if not state_file.exists():
        return {"last_cycle_at": 0.0, "endpoint_last_run": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        data.setdefault("last_cycle_at", 0.0)
        data.setdefault("endpoint_last_run", {})
        return data
    except Exception:
        return {"last_cycle_at": 0.0, "endpoint_last_run": {}}


def save_schedule_state(state_file: Path, state: dict[str, Any]) -> None:
    """Persist scheduler timestamps while preserving circuit breaker state."""
    existing: dict[str, Any] = {}
    if state_file.exists():
        try:
            existing = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    existing["last_cycle_at"] = state.get("last_cycle_at", 0.0)
    existing["endpoint_last_run"] = state.get("endpoint_last_run", {})
    state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def is_endpoint_due(
    endpoint_name: str,
    min_interval_seconds: int,
    state: dict[str, Any],
    now: float | None = None,
) -> bool:
    """Enforce per-endpoint minimum interval (e.g., 1h max for conditional endpoints)."""
    ts = now if now is not None else time.time()
    last_run = float(state.get("endpoint_last_run", {}).get(endpoint_name, 0.0))
    return (ts - last_run) >= min_interval_seconds


def needs_catch_up(state: dict[str, Any], interval_seconds: int, now: float | None = None) -> bool:
    """Return True if a scheduled interval was missed while offline/logged off."""
    ts = now if now is not None else time.time()
    last_cycle = float(state.get("last_cycle_at", 0.0))
    return last_cycle <= 0.0 or (ts - last_cycle) >= interval_seconds


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok and exit_code.value == STILL_ACTIVE)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_instance_lock(lock_file: Path) -> bool:
    """Ensure only one --loop process runs at a time."""
    if lock_file.exists():
        try:
            existing_pid = int(lock_file.read_text(encoding="utf-8").strip())
            if existing_pid != os.getpid() and _pid_alive(existing_pid):
                return False
        except Exception:
            pass
    lock_file.write_text(str(os.getpid()), encoding="utf-8")
    return True


def release_instance_lock(lock_file: Path) -> None:
    """Remove the PID lock file on clean shutdown."""
    try:
        if lock_file.exists() and lock_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            lock_file.unlink(missing_ok=True)
    except Exception:
        pass
