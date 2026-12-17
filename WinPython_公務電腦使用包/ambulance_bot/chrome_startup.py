from __future__ import annotations

import ctypes
import errno
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
from ctypes import wintypes
from functools import partial
from pathlib import Path, PureWindowsPath

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service as ChromeService

from .window_layout import worker_browser_in_background

from .profile_paths import (
    GENERATED_PROFILE_NAMES,
    GENERATED_PROFILE_PREFIXES,
    REPAIR_BACKUP_MARKER,
    cleanup_runtime_profiles_for_startup_failure,
    runtime_profile_root,
)


STARTUP_ERROR_MARKERS = (
    "chrome failed to start",
    "devtoolsactiveport",
    "from chrome not reachable",
    "chrome not reachable",
    "session not created",
    "no longer running",
)

_CHROME_START_LOCK = threading.Lock()


class ChromeStartTimeoutError(TimeoutError):
    pass


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class _DesktopProcess:
    """The process operations Selenium's Windows Service uses on ChromeDriver."""

    stdin = stdout = stderr = None

    def __init__(self, args: list[str], desktop: str):
        import _winapi

        create_process = ctypes.WinDLL("kernel32", use_last_error=True).CreateProcessW
        create_process.argtypes = (
            wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInformation),
        )
        create_process.restype = wintypes.BOOL
        startup = _StartupInfo(cb=ctypes.sizeof(_StartupInfo), lpDesktop=desktop)
        process = _ProcessInformation()
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        if not create_process(
            args[0], command_line, None, None, False, subprocess.CREATE_NO_WINDOW,
            None, None, ctypes.byref(startup), ctypes.byref(process),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        _winapi.CloseHandle(process.hThread)
        self._winapi = _winapi
        self._handle = process.hProcess
        self._exit_code: int | None = None
        self.args = args
        self.pid = process.dwProcessId

    def poll(self) -> int | None:
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def wait(self, timeout: float | None = None) -> int:
        if self._handle is not None:
            infinite = self._winapi.INFINITE
            millis = infinite if timeout is None else min(max(0, int(timeout * 1000)), infinite - 1)
            if self._winapi.WaitForSingleObject(self._handle, millis) == self._winapi.WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(self.args, timeout)
            self._exit_code = self._winapi.GetExitCodeProcess(self._handle)
            self._winapi.CloseHandle(self._handle)
            self._handle = None
        return self._exit_code

    def terminate(self) -> None:
        if self.poll() is None:
            try:
                self._winapi.TerminateProcess(self._handle, 1)
            except OSError:
                if self.poll() is None:
                    raise

    kill = terminate


class _BackgroundChromeService(ChromeService):
    def __init__(self) -> None:
        self._desktop = None
        self._close_desktop = None
        super().__init__()

    def _start_process(self, path: str) -> None:
        import uuid

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        create_desktop = user32.CreateDesktopW
        create_desktop.argtypes = (
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        )
        create_desktop.restype = wintypes.HANDLE
        self._close_desktop = user32.CloseDesktop
        self._close_desktop.argtypes = (wintypes.HANDLE,)
        self._close_desktop.restype = wintypes.BOOL
        name = "SinpoSmartWorker-" + uuid.uuid4().hex
        # DESKTOP_CREATEWINDOW is required by CreateDesktopW. The desktop stays inactive.
        self._desktop = create_desktop(name, None, None, 0, 0x0002, None)
        if not self._desktop:
            raise ctypes.WinError(ctypes.get_last_error())
        self.process = _DesktopProcess([path, *self.command_line_args()], name)

    def stop(self) -> None:
        try:
            super().stop()
        finally:
            if self._desktop:
                self._close_desktop(self._desktop)
                self._desktop = None


def _start_chrome(chrome_factory, options):
    if getattr(options, "_ambulance_background_desktop", False) is not True:
        return chrome_factory(options=options)
    service = _BackgroundChromeService()
    try:
        driver = chrome_factory(options=options, service=service)
    except BaseException:
        service.stop()
        raise
    driver._ambulance_background_desktop = True
    return driver


def add_worker_chrome_options(options: Options) -> Options:
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-popup-blocking")
    options._ambulance_background_desktop = (
        worker_browser_in_background() and not any(arg.startswith("--headless") for arg in options.arguments)
    )
    if options._ambulance_background_desktop:
        options.add_argument("--disable-backgrounding-occluded-windows")
        options.add_argument("--disable-background-timer-throttling")
        options.add_argument("--disable-renderer-backgrounding")
    return options


def create_chrome_driver_with_retry(
    options: Options,
    label: str = "Chrome",
    *,
    fresh_session: bool = False,
) -> webdriver.Chrome:
    attempts = max(int(os.getenv("SELENIUM_CHROME_START_ATTEMPTS", os.getenv("SELENIUM_LOCAL_SESSION_ATTEMPTS", "3"))), 1)
    delay_seconds = max(float(os.getenv("SELENIUM_CHROME_RETRY_DELAY_SECONDS", "2")), 0)
    last_error: Exception | None = None

    if fresh_session:
        _cleanup_fresh_worker_chrome_session(options, label)

    for attempt in range(1, attempts + 1):
        try:
            if attempts > 1:
                print(f"[chrome] starting {label} attempt {attempt}/{attempts}", flush=True)
            driver = create_webdriver_chrome_with_timeout(options)
            try:
                set_driver_command_timeout(driver)
                schedule_driver_auto_close(driver, label)
                return driver
            except Exception:
                _quit_late_driver(driver)
                raise
        except (ChromeStartTimeoutError, WebDriverException, OSError) as exc:
            last_error = exc
            if not _is_chrome_startup_error(exc):
                break
            print(f"[chrome] {label} start attempt {attempt} failed: {_short_error(exc)}", flush=True)
            try:
                cleanup_worker_chrome_residue(options, label)
            except OSError as cleanup_exc:
                print(f"[chrome] {label} residue cleanup skipped: {_short_error(cleanup_exc)}", flush=True)
            try:
                cleanup_runtime_profiles_for_startup_failure(_worker_user_data_paths(options))
            except OSError as cleanup_exc:
                print(f"[chrome] {label} profile cleanup skipped: {_short_error(cleanup_exc)}", flush=True)
            if attempt >= attempts:
                break
            time.sleep(delay_seconds)

    raise WebDriverException(f"{label} Chrome 啟動失敗，已重試 {attempts} 次：{_short_error(last_error)}") from last_error


def _cleanup_fresh_worker_chrome_session(options: Options, label: str) -> None:
    cleanup_label = f"{label} fresh session"
    try:
        killed = cleanup_worker_chrome_residue(options, cleanup_label)
    except OSError as exc:
        print(f"[chrome] {cleanup_label} residue cleanup skipped: {_short_error(exc)}", flush=True)
        return
    if killed:
        print(f"[chrome] {cleanup_label} cleared {killed} matching process(es)", flush=True)


def create_webdriver_chrome_with_timeout(
    options: Options,
    timeout_seconds: float | None = None,
    factory=None,
) -> webdriver.Chrome:
    timeout = _chrome_start_timeout_seconds() if timeout_seconds is None else max(float(timeout_seconds), 0.0)
    chrome_factory = factory or webdriver.Chrome
    if timeout <= 0:
        with _CHROME_START_LOCK:
            driver = _start_chrome(chrome_factory, options)
        set_driver_command_timeout(driver)
        return driver

    result_queue: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1)
    timed_out = threading.Event()

    def discard_unclaimed() -> None:
        # Either thread may observe timeout first. Only the queue consumer owns cleanup.
        try:
            kind, value = result_queue.get_nowait()
        except queue.Empty:
            return
        if kind == "driver":
            _quit_late_driver(value)

    def _start() -> None:
        with _CHROME_START_LOCK:
            if timed_out.is_set():
                return
            try:
                driver = _start_chrome(chrome_factory, options)
            except BaseException as exc:
                if not timed_out.is_set():
                    result_queue.put(("error", exc))
                return
            result_queue.put(("driver", driver))
            if timed_out.is_set():
                discard_unclaimed()

    thread = threading.Thread(target=_start, name="chrome-startup", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        timed_out.set()
        discard_unclaimed()
        raise ChromeStartTimeoutError(f"Chrome start timed out after {timeout:g} seconds")
    kind, value = result_queue.get_nowait()
    if kind == "error":
        raise value
    set_driver_command_timeout(value)
    return value


def _chrome_start_timeout_seconds() -> float:
    try:
        return max(float(os.getenv("SELENIUM_CHROME_START_TIMEOUT_SECONDS", "20")), 0.0)
    except ValueError:
        return 20.0


def set_driver_command_timeout(driver: object, timeout_seconds: float | None = None) -> None:
    """Bound ChromeDriver HTTP commands so a frozen renderer can return a terminal failure."""

    timeout = _driver_command_timeout_seconds() if timeout_seconds is None else max(float(timeout_seconds), 0.0)
    if timeout <= 0:
        return
    command_executor = getattr(driver, "command_executor", None)
    client_config = getattr(command_executor, "_client_config", None)
    if client_config is None:
        return
    try:
        client_config.timeout = timeout
    except (AttributeError, TypeError, ValueError):
        return


def _driver_command_timeout_seconds() -> float:
    try:
        return max(float(os.getenv("SELENIUM_COMMAND_TIMEOUT_SECONDS", "60")), 0.0)
    except ValueError:
        return 60.0


def _quit_late_driver(driver) -> None:
    quit_driver = getattr(driver, "quit", None)
    if not callable(quit_driver):
        return
    try:
        quit_driver()
    except Exception:
        pass


class _DriverCloseState:
    """Only the owning driver and its current timer share this lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.timer = None
        self.closed = False

    def arm(self, driver, label, seconds, delay):
        timer = threading.Timer(delay, partial(self.on_timeout, driver, label, seconds))
        timer.daemon = True
        self.timer = timer
        try:
            timer.start()
        except Exception:
            self.timer = None
            raise
        return timer

    def on_timeout(self, driver, label, seconds):
        with self.lock:
            if self.closed:
                return
            self.timer = None
            if bool(getattr(driver, "_ambulance_operation_active", False)):
                self.arm(driver, label, seconds, min(max(seconds / 10, 1), 60))
                return
            try:
                driver.quit()
                self.closed = True
                print(f"[chrome] auto closed {label} after {seconds:g} seconds", flush=True)
            except Exception as exc:
                print(f"[chrome] auto close skipped {label}: {_short_error(exc)}", flush=True)


def quit_managed_driver(driver) -> None:
    state = getattr(driver, "_ambulance_close_state", None)
    if not isinstance(state, _DriverCloseState):
        driver.quit()
        return
    with state.lock:
        if state.closed:
            return
        # A failed quit must leave the delayed fallback intact.
        driver.quit()
        state.closed = True
        if state.timer is not None:
            state.timer.cancel()
            state.timer = None


def schedule_driver_auto_close(driver: webdriver.Chrome, label: str = "Chrome") -> threading.Timer | None:
    quit_driver = getattr(driver, "quit", None)
    if not callable(quit_driver):
        return None
    seconds = _browser_auto_close_seconds()
    if seconds <= 0:
        return None

    state = getattr(driver, "_ambulance_close_state", None)
    if not isinstance(state, _DriverCloseState):
        state = _DriverCloseState()
        try:
            driver._ambulance_close_state = state
        except (AttributeError, TypeError):
            pass  # Some third-party driver proxies do not allow extra attributes.

    with state.lock:
        if state.closed:
            return None
        return state.timer or state.arm(driver, label, seconds, seconds)


def mark_driver_operation_active(driver: object, active: bool = True) -> None:
    if driver is None:
        return
    try:
        setattr(driver, "_ambulance_operation_active", bool(active))
    except Exception:
        pass


def _browser_auto_close_seconds() -> float:
    try:
        return max(float(os.getenv("WORKER_BROWSER_AUTO_CLOSE_SECONDS", "600")), 0.0)
    except ValueError:
        return 600.0


def cleanup_worker_chrome_residue(
    options: Options,
    label: str = "Chrome",
    include_generated_profiles: bool = False,
    profile_root: str | Path | None = None,
) -> int:
    if os.getenv("SELENIUM_CLEANUP_CHROME_ON_STARTUP_RETRY", "true").strip().lower() in {"0", "false", "no", "off"}:
        return 0

    user_data_dirs = _worker_user_data_dirs(options)
    debugger_ports = _worker_debugger_ports(options)
    processes = _list_chrome_processes()
    target_ids = set(_target_worker_process_ids(processes, user_data_dirs, debugger_ports))
    if include_generated_profiles:
        target_ids.update(_target_generated_profile_process_ids(processes, profile_root))
    parent_by_id = {_process_id(process): _parent_process_id(process) for process in processes}
    killed = 0
    for process_id in sorted(target_ids, key=lambda value: _process_depth(value, parent_by_id), reverse=True):
        if _terminate_process(process_id):
            killed += 1
    if killed:
        print(f"[chrome] cleaned worker Chrome residue before retry: {label} ({killed} processes)", flush=True)
    return killed


def _is_chrome_startup_error(exc: Exception) -> bool:
    if isinstance(exc, ChromeStartTimeoutError):
        return True
    if _is_invalid_argument_oserror(exc):
        return True
    message = str(exc).lower()
    return any(marker in message for marker in STARTUP_ERROR_MARKERS)


def _is_invalid_argument_oserror(exc: Exception) -> bool:
    if not isinstance(exc, OSError):
        return False
    message = str(exc).lower()
    return getattr(exc, "errno", None) in {22, errno.ENOSPC} or "invalid argument" in message or "no space left" in message


def _short_error(exc: Exception | None) -> str:
    if exc is None:
        return "unknown error"
    text = str(exc).strip() or exc.__class__.__name__
    return text.splitlines()[0][:240]


def _worker_user_data_dirs(options: Options) -> list[str]:
    return [_normalize_match_text(value) for value in _worker_user_data_paths(options)]


def _worker_user_data_paths(options: Options) -> list[str]:
    values: list[str] = []
    args = _chrome_option_arguments(options)
    for index, arg in enumerate(args):
        text = str(arg)
        if text.startswith("--user-data-dir="):
            values.append(text.split("=", 1)[1])
        elif text == "--user-data-dir" and index + 1 < len(args):
            values.append(str(args[index + 1]))
    return [value for value in values if str(value).strip()]


def _worker_debugger_ports(options: Options) -> set[str]:
    ports: set[str] = set()
    args = _chrome_option_arguments(options)
    for index, arg in enumerate(args):
        text = str(arg)
        if text.startswith("--remote-debugging-port="):
            ports.add(text.split("=", 1)[1].strip())
        elif text == "--remote-debugging-port" and index + 1 < len(args):
            ports.add(str(args[index + 1]).strip())
    return {port for port in ports if port}


def _chrome_option_arguments(options: Options) -> list[str]:
    for attr in ("arguments", "_arguments"):
        value = getattr(options, attr, None)
        if isinstance(value, list):
            return [str(item) for item in value]
    return []


def _target_worker_process_ids(processes: list[dict[str, object]], user_data_dirs: list[str], debugger_ports: set[str]) -> list[int]:
    target_ids: set[int] = set()
    cleanup_chromedriver = os.getenv("SELENIUM_CLEANUP_CHROMEDRIVER_ON_STARTUP_RETRY", "true").strip().lower() not in {"0", "false", "no", "off"}
    for process in processes:
        process_id = _process_id(process)
        if process_id <= 0:
            continue
        name = str(process.get("Name") or "").lower()
        command_line = str(process.get("CommandLine") or "")
        if name == "chrome.exe" and _chrome_process_matches(command_line, user_data_dirs, debugger_ports):
            target_ids.add(process_id)

    if cleanup_chromedriver:
        _add_owning_chromedriver_ancestors(target_ids, processes)

    changed = True
    while changed:
        changed = False
        for process in processes:
            process_id = _process_id(process)
            parent_id = _parent_process_id(process)
            name = str(process.get("Name") or "").lower()
            if process_id > 0 and parent_id in target_ids and name in {"chrome.exe", "chromedriver.exe"} and process_id not in target_ids:
                target_ids.add(process_id)
                changed = True

    parent_by_id = {_process_id(process): _parent_process_id(process) for process in processes}
    return sorted(target_ids, key=lambda process_id: _process_depth(process_id, parent_by_id), reverse=True)


def _target_generated_profile_process_ids(processes: list[dict[str, object]], profile_root: str | Path | None = None) -> list[int]:
    root = Path(profile_root) if profile_root is not None else runtime_profile_root()
    root_text = _normalize_match_text(str(root)).rstrip("\\")
    target_ids: set[int] = set()
    cleanup_chromedriver = os.getenv("SELENIUM_CLEANUP_CHROMEDRIVER_ON_STARTUP_RETRY", "true").strip().lower() not in {"0", "false", "no", "off"}
    for process in processes:
        process_id = _process_id(process)
        if process_id <= 0:
            continue
        name = str(process.get("Name") or "").lower()
        command_line = str(process.get("CommandLine") or "")
        if name == "chrome.exe" and _chrome_uses_generated_profile(command_line, root_text):
            target_ids.add(process_id)

    if cleanup_chromedriver:
        _add_owning_chromedriver_ancestors(target_ids, processes)

    changed = True
    while changed:
        changed = False
        for process in processes:
            process_id = _process_id(process)
            parent_id = _parent_process_id(process)
            name = str(process.get("Name") or "").lower()
            if process_id > 0 and parent_id in target_ids and name in {"chrome.exe", "chromedriver.exe"} and process_id not in target_ids:
                target_ids.add(process_id)
                changed = True

    parent_by_id = {_process_id(process): _parent_process_id(process) for process in processes}
    return sorted(target_ids, key=lambda process_id: _process_depth(process_id, parent_by_id), reverse=True)


def _add_owning_chromedriver_ancestors(target_ids: set[int], processes: list[dict[str, object]]) -> None:
    process_by_id = {_process_id(process): process for process in processes}
    pending = list(target_ids)
    while pending:
        process = process_by_id.get(pending.pop())
        if not process:
            continue
        parent_id = _parent_process_id(process)
        parent = process_by_id.get(parent_id)
        if not parent:
            continue
        if str(parent.get("Name") or "").lower() != "chromedriver.exe" or parent_id in target_ids:
            continue
        target_ids.add(parent_id)
        pending.append(parent_id)


def _chrome_process_matches(command_line: str, user_data_dirs: list[str], debugger_ports: set[str]) -> bool:
    normalized = _normalize_match_text(command_line)
    if any(path and path in normalized for path in user_data_dirs):
        return True
    for port in debugger_ports:
        if f"--remote-debugging-port={port}" in normalized or f"--remote-debugging-port {port}" in normalized:
            return True
    return False


def _chrome_uses_generated_profile(command_line: str, root_text: str) -> bool:
    for user_data_dir in _command_line_user_data_dirs(command_line):
        profile_text = _normalize_match_text(user_data_dir).rstrip("\\")
        if root_text and not (profile_text == root_text or profile_text.startswith(root_text + "\\")):
            continue
        if _is_generated_profile_name(_path_name(user_data_dir)):
            return True
    return False


def _command_line_user_data_dirs(command_line: str) -> list[str]:
    values: list[str] = []
    patterns = (
        r'--user-data-dir=(?:"([^"]+)"|([^\s]+))',
        r'--user-data-dir\s+(?:"([^"]+)"|([^\s]+))',
    )
    for pattern in patterns:
        for match in re.finditer(pattern, command_line, flags=re.IGNORECASE):
            value = next((group for group in match.groups() if group), "")
            if value:
                values.append(value)
    return values


def _is_generated_profile_name(profile_name: str) -> bool:
    source_name = profile_name.split(REPAIR_BACKUP_MARKER, 1)[0]
    return source_name in GENERATED_PROFILE_NAMES or source_name.startswith(GENERATED_PROFILE_PREFIXES)


def _path_name(value: str) -> str:
    text = str(value or "").strip().strip('"')
    return PureWindowsPath(text).name or Path(text).name


def _list_chrome_processes() -> list[dict[str, object]]:
    command = (
        "$ErrorActionPreference='Stop'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(chrome|chromedriver)\\.exe$' } | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=creationflags,
        )
    except Exception:
        return []
    if result.returncode != 0 or not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _terminate_process(process_id: int) -> bool:
    try:
        os.kill(int(process_id), signal.SIGTERM)
        return True
    except OSError:
        return False


def _process_id(process: dict[str, object]) -> int:
    try:
        return int(process.get("ProcessId") or 0)
    except (TypeError, ValueError):
        return 0


def _parent_process_id(process: dict[str, object]) -> int:
    try:
        return int(process.get("ParentProcessId") or 0)
    except (TypeError, ValueError):
        return 0


def _process_depth(process_id: int, parent_by_id: dict[int, int]) -> int:
    depth = 0
    seen: set[int] = set()
    current = process_id
    while current not in seen:
        seen.add(current)
        parent = parent_by_id.get(current, 0)
        if parent not in parent_by_id:
            return depth
        depth += 1
        current = parent
    return depth


def _normalize_match_text(value: str) -> str:
    return os.path.expandvars(str(value)).strip().strip('"').replace("/", "\\").lower()
