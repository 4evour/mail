#!/usr/bin/env python3
"""Probe the GPU start guard on a Windows runner.

Usage: python probe738.py OUT flectar-mail.exe

The runners have no GPU, so SLINT_WGPU_CPU lets GPU mode draw through WARP on
DX12. The renderer is chosen by the saved preference, as a user's is, never by
FLECTAR_RENDERER. Each phase prints what it saw and a verdict; nothing here
fails the job.

  normal    GPU start: the guard file is there until the first frame, then gone
  killed    the process is ended while the guard file is there; the next
            launch must open in CPU mode and say why
  hang      the main thread is suspended while the window is created; the app
            must restart in CPU mode after 30 seconds
  hang-frame  the same during the first frame
  returns   the window is closed to the background and brought back by a
            second launch, three times: each return is guarded as the start
            is, and draws with the device the window had (FLECTAR_PROBE_KEEP
            is a switch that only the build under test has)
  unreleased  a normal start and close whose kept device is left to the exit
            of the process (FLECTAR_PROBE_RELEASE=0, a switch of the build
            under test): shows what the release at the end of the event loop
            is for
  quit-hidden  closed to the background, the event loop is ended in order
            (WM_QUIT to its thread): the app must exit with 0
"""
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

METRIC = "FLECTAR_STARTUP_METRIC "
RENDERER = "FLECTAR_RENDERER "
DATA = Path(os.environ.get("APPDATA", ".")) / "flectar-mail"
PREFERENCE = DATA / "renderer.json"
GUARD = DATA / "renderer.guard"
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
FALLBACK = "of no use any more"
GW_OWNER = 4
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
user32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None


def declare():
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.SuspendThread.argtypes = [wintypes.HANDLE]
    kernel32.SuspendThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    filetime = ctypes.POINTER(wintypes.FILETIME)
    kernel32.GetThreadTimes.argtypes = [wintypes.HANDLE, filetime, filetime, filetime, filetime]
    kernel32.GetThreadTimes.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL


class ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def main_thread(pid):
    """A handle to the thread of `pid` that was created first: the one that
    runs the event loop."""
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    threads = []
    try:
        entry = ThreadEntry(dwSize=ctypes.sizeof(ThreadEntry))
        more = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                threads.append(entry.th32ThreadID)
            more = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    first = None
    for thread in threads:
        # THREAD_SUSPEND_RESUME | THREAD_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenThread(0x0002 | 0x0800, False, thread)
        if not handle:
            continue
        created, a, b, c = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetThreadTimes(handle, created, a, b, c):
            kernel32.CloseHandle(handle)
            continue
        stamp = (created.dwHighDateTime << 32) | created.dwLowDateTime
        if first is None or stamp < first[0]:
            if first is not None:
                kernel32.CloseHandle(first[1])
            first = (stamp, handle, thread)
        else:
            kernel32.CloseHandle(handle)
    if first is None:
        raise OSError(f"no thread of {pid} could be opened")
    return first[1], first[2], len(threads)


def app_windows(pid):
    """The windows of `pid` that the taskbar lists."""
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    windows = []

    def collect(hwnd, _):
        process = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process))
        if (
            process.value == pid
            and user32.IsWindowVisible(hwnd)
            and not user32.GetWindow(hwnd, GW_OWNER)
            and not user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW
        ):
            windows.append(hwnd)
        return True

    user32.EnumWindows(enum_proc(collect), 0)
    return windows


def process_handle(pid):
    # SYNCHRONIZE | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION
    return kernel32.OpenProcess(0x00100000 | 0x0001 | 0x1000, False, pid)


def wait_exit(handle, seconds):
    """The exit code of the process behind `handle`, or None if it still runs."""
    if kernel32.WaitForSingleObject(handle, int(seconds * 1000)) != 0:
        return None
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    return code.value


class Counters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def memory(pid):
    """Private bytes and working set of `pid` in MiB, or None."""
    kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
    handle = kernel32.OpenProcess(0x1000 | 0x0010, False, pid)
    if not handle:
        return None
    try:
        counters = Counters(cb=ctypes.sizeof(Counters))
        if not kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
    finally:
        kernel32.CloseHandle(handle)
    return {"private": round(counters.PrivateUsage / 1048576, 1),
            "working_set": round(counters.WorkingSetSize / 1048576, 1)}


class Launch:
    """One start of the app, with its error output as (seconds, line)."""

    def __init__(self, exe, log, **extra):
        environment = dict(os.environ, FLECTAR_STARTUP_METRICS="1", SLINT_WGPU_CPU="1",
                           FLECTAR_PROBE_POLL_LOG="1", **extra)
        environment.pop("FLECTAR_RENDERER", None)
        environment.pop("FLECTAR_GPU_FALLBACK", None)
        self.exe, self.environment = exe, environment
        self.log = log
        self.lines = []
        self.lock = threading.Lock()
        self.guard = []
        self.watching = True
        self.started = time.monotonic()
        threading.Thread(target=self.watch_guard, daemon=True).start()
        self.process = subprocess.Popen(
            [exe],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=environment,
        )
        self.pid = self.process.pid
        threading.Thread(target=self.read, daemon=True).start()

    def now(self):
        return round(time.monotonic() - self.started, 3)

    def again(self):
        """A second launch, which asks the running app to show its window."""
        subprocess.Popen(
            [self.exe],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.environment,
        )

    def read(self):
        for line in iter(self.process.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            with self.lock:
                self.lines.append((self.now(), text))

    def watch_guard(self):
        """When the guard file came and went."""
        there = GUARD.exists()
        self.guard.append((0.0, there))
        while self.watching:
            now = GUARD.exists()
            if now != there:
                there = now
                self.guard.append((self.now(), there))
            time.sleep(0.002)

    def output(self):
        with self.lock:
            return list(self.lines)

    def events(self, prefix):
        found = []
        for at, line in self.output():
            if line.startswith(prefix):
                try:
                    found.append((at, json.loads(line[len(prefix):])))
                except ValueError:
                    pass
        return found

    def wait_event(self, prefix, name, seconds, pid=None):
        deadline = time.monotonic() + seconds
        while True:
            for at, payload in self.events(prefix):
                if payload.get("event") == name and (pid is None or payload.get("pid") == pid):
                    return at, payload
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.005)

    def wait_line(self, text, seconds):
        deadline = time.monotonic() + seconds
        while True:
            for at, line in self.output():
                if text in line:
                    return at
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)

    def wait_guard(self, there, seconds):
        deadline = time.monotonic() + seconds
        while GUARD.exists() != there:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.002)
        return self.now()

    def save(self):
        self.watching = False
        with open(self.log, "w", encoding="utf-8") as file:
            for at, there in self.guard:
                file.write(f"# guard file {'there' if there else 'gone'} at {at}\n")
            for at, line in self.output():
                file.write(f"{at:9.3f} {line}\n")


def preference():
    try:
        return json.loads(PREFERENCE.read_text())["renderer"]
    except (OSError, ValueError, KeyError):
        return None


def choose_gpu():
    DATA.mkdir(parents=True, exist_ok=True)
    PREFERENCE.write_text('{"renderer":"gpu"}\n')
    if GUARD.exists():
        GUARD.unlink()


def close_and_wait(pid, handle, seconds=40):
    windows = app_windows(pid)
    for hwnd in windows:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    code = wait_exit(handle, seconds)
    if code is None:
        kernel32.TerminateProcess(handle, 9)
        wait_exit(handle, 10)
        return len(windows), "killed after it did not exit"
    return len(windows), code


def wait_window(pid, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if app_windows(pid):
            return True
        time.sleep(0.2)
    return False


def requested(launch, seconds=60, pid=None):
    found = launch.wait_event(RENDERER, "requested", seconds, pid)
    return found[1] if found else None


def probe_lines(launch):
    return [line for _, line in launch.output() if line.startswith("PROBE")]


def normal(exe, out, name="normal", **extra):
    choose_gpu()
    launch = Launch(exe, out / f"{name}.log", **extra)
    handle = process_handle(launch.pid)
    result = {"phase": name, "extra": extra, "requested": requested(launch)}
    ready = launch.wait_event(RENDERER, "gpu_ready", 180)
    result["gpu_ready"] = ready and {"at": ready[0], "backend": ready[1].get("backend")}
    result["guard_gone_at"] = launch.wait_guard(False, 30)
    # The profile's database is there from here on.
    core = launch.wait_event(METRIC, "core_ready_frame", 180)
    result["core_ready_at"] = core and core[0]
    time.sleep(3)
    result["guard_file"] = launch.guard[:]
    result["window"] = bool(app_windows(launch.pid))
    result["closed_windows"], result["exit"] = close_and_wait(launch.pid, handle)
    time.sleep(1)
    result["probe_lines"] = probe_lines(launch)
    result["preference_after"] = preference()
    result["guard_after"] = GUARD.exists()
    launch.save()
    came = [at for at, there in result["guard_file"] if there]
    started = (
        ready
        and came
        and result["guard_gone_at"] is not None
        and result["window"]
        and result["preference_after"] == "gpu"
        and not result["guard_after"]
    )
    if extra.get("FLECTAR_PROBE_RELEASE") == "0":
        # Nothing to pass: the exit code is what this phase is for.
        code = result["exit"]
        result["verdict"] = f"EXIT {code:#x}" if isinstance(code, int) else f"EXIT {code}"
    else:
        result["verdict"] = "PASS" if started and result["exit"] == 0 else "FAIL"
    return result


def killed(exe, out):
    choose_gpu()
    launch = Launch(exe, out / "killed-1.log")
    result = {"phase": "killed"}
    result["guard_at"] = launch.wait_guard(True, 120)
    launch.process.kill()
    launch.process.wait(30)
    result["killed_at"] = launch.now()
    result["guard_after_kill"] = GUARD.exists()
    result["preference_after_kill"] = preference()
    time.sleep(1)
    launch.save()

    again = Launch(exe, out / "killed-2.log")
    handle = process_handle(again.pid)
    result["requested"] = requested(again)
    result["window"] = wait_window(again.pid, 180)
    ready = again.wait_event(METRIC, "core_ready_frame", 180)
    result["ready_at"] = ready and ready[0]
    result["software"] = again.wait_line("Presenting software frames", 5) is not None
    result["preference_after"] = preference()
    result["guard_after"] = GUARD.exists()
    time.sleep(2)
    result["closed_windows"], result["exit"] = close_and_wait(again.pid, handle)
    again.save()
    asked = result["requested"] or {}
    result["verdict"] = (
        "PASS"
        if result["guard_after_kill"]
        and result["preference_after_kill"] == "gpu"
        and asked.get("requested") == "cpu"
        and asked.get("last_gpu_start_unfinished") is True
        and result["window"]
        and result["preference_after"] == "cpu"
        and not result["guard_after"]
        and result["exit"] == 0
        else "FAIL"
    )
    return result


def hang(exe, out, name, trigger):
    """Suspend the main thread when `trigger(launch)` returns, and see the
    watchdog replace the process."""
    choose_gpu()
    launch = Launch(exe, out / f"{name}.log")
    handle = process_handle(launch.pid)
    result = {"phase": name}
    result["trigger_at"] = trigger(launch)
    if result["trigger_at"] is None:
        result["verdict"] = "FAIL (the trigger never came)"
        launch.process.kill()
        launch.save()
        return result
    thread, thread_id, threads = main_thread(launch.pid)
    suspended = kernel32.SuspendThread(thread)
    result["suspended_at"] = launch.now()
    result["suspend_result"] = suspended
    result["threads"] = threads
    result["guard_at_suspend"] = GUARD.exists()
    result["window_at_suspend"] = bool(app_windows(launch.pid))
    timeout = launch.wait_event(RENDERER, "gpu_start_timeout", 60)
    result["timeout_at"] = timeout and timeout[0]
    if timeout is None:
        # Suspended outside a call that is watched: nothing to conclude.
        kernel32.ResumeThread(thread)
        kernel32.CloseHandle(thread)
        time.sleep(5)
        result["closed_windows"], result["exit"] = close_and_wait(launch.pid, handle)
        result["verdict"] = "INCONCLUSIVE (no timeout within 60 s)"
        launch.save()
        return result
    kernel32.CloseHandle(thread)
    result["old_exit"] = wait_exit(handle, 30)
    result["old_exit_at"] = launch.now()
    fallback = None
    deadline = time.monotonic() + 120
    while fallback is None and time.monotonic() < deadline:
        for _, payload in launch.events(RENDERER):
            if payload.get("event") == "requested" and payload.get("pid") != launch.pid:
                fallback = payload
        time.sleep(0.05)
    result["fallback"] = fallback
    if fallback is None:
        result["verdict"] = "FAIL (no process took over)"
        launch.save()
        return result
    new_pid = fallback["pid"]
    new_handle = process_handle(new_pid)
    result["fallback_window"] = wait_window(new_pid, 180)
    result["fallback_window_at"] = launch.now()
    result["restart_line"] = launch.wait_line("restarting once in CPU", 1) is not None
    time.sleep(3)
    result["preference_after"] = preference()
    result["guard_after"] = GUARD.exists()
    result["closed_windows"], result["exit"] = close_and_wait(new_pid, new_handle)
    launch.save()
    waited = result["timeout_at"] - result["suspended_at"]
    result["waited"] = round(waited, 3)
    result["verdict"] = (
        "PASS"
        if 28 <= waited <= 40
        and result["old_exit"] == 1
        and fallback.get("requested") == "cpu"
        and fallback.get("last_gpu_start_unfinished") is True
        and result["fallback_window"]
        and result["preference_after"] == "cpu"
        and not result["guard_after"]
        and result["exit"] == 0
        else "FAIL"
    )
    return result


def keep_running_on_close(keep=True):
    """Closing the window keeps the app in the background, or ends it."""
    connection = sqlite3.connect(DATA / "flectar-mail.db")
    try:
        row = connection.execute("SELECT value FROM app_settings WHERE key = 'settings'").fetchone()
        settings = json.loads(row[0]) if row else {}
        # The fields the app requires; the rest have defaults.
        settings.setdefault("theme", "system")
        settings.setdefault("undoSendSeconds", 10)
        settings.update(showTrayIcon=True, keepRunningOnClose=keep, startInBackground=False)
        connection.execute(
            "INSERT INTO app_settings (key, value) VALUES ('settings', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(settings),),
        )
        connection.commit()
        return sorted(settings)
    finally:
        connection.close()


def returns(exe, out, name, **extra):
    choose_gpu()
    result = {"phase": name, "extra": extra}
    result["settings"] = keep_running_on_close()
    launch = Launch(exe, out / f"{name}.log", **extra)
    handle = process_handle(launch.pid)
    ready = launch.wait_event(RENDERER, "gpu_ready", 180)
    result["start"] = ready and {"at": ready[0]}
    launch.wait_event(METRIC, "core_ready_frame", 180)
    result["window"] = wait_window(launch.pid, 60)
    time.sleep(5)
    result["memory_shown"] = memory(launch.pid)
    rounds = []
    for _ in range(3):
        seen = len([1 for _, payload in launch.events(RENDERER) if payload.get("event") == "gpu_ready"])
        one = {}
        for hwnd in app_windows(launch.pid):
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        deadline = time.monotonic() + 20
        while app_windows(launch.pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        one["hidden"] = not app_windows(launch.pid)
        one["alive_hidden"] = wait_exit(handle, 0) is None
        # The app trims its memory a while after it is hidden.
        time.sleep(12)
        one["memory_hidden"] = memory(launch.pid)
        one["guard_hidden"] = GUARD.exists()
        asked = launch.now()
        launch.again()
        one["window_after"] = None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if app_windows(launch.pid):
                one["window_after"] = round(launch.now() - asked, 3)
                break
            time.sleep(0.02)
        deadline = time.monotonic() + 90
        one["frame_after"] = None
        while time.monotonic() < deadline:
            ready = [(at, payload) for at, payload in launch.events(RENDERER)
                     if payload.get("event") == "gpu_ready"]
            if len(ready) > seen:
                one["frame_after"] = round(ready[-1][0] - asked, 3)
                one["pid"] = ready[-1][1].get("pid")
                break
            time.sleep(0.02)
        one["guard_gone_after"] = launch.wait_guard(False, 30) is not None
        one["alive"] = wait_exit(handle, 0) is None
        rounds.append(one)
        time.sleep(4)
    result["rounds"] = rounds
    result["guard_file"] = launch.guard[:]
    result["preference_after"] = preference()
    # A kept device that had to give way to a new one says so.
    result["fallbacks"] = len([1 for _, line in launch.output() if FALLBACK in line])
    result["probe_lines"] = probe_lines(launch)
    launch.save()
    result["verdict"] = (
        "PASS"
        if result["start"]
        and len(rounds) == 3
        and all(
            one["hidden"] and one["alive_hidden"] and not one["guard_hidden"]
            and one["window_after"] is not None and one["frame_after"] is not None
            and one["guard_gone_after"] and one["alive"]
            for one in rounds
        )
        and result["fallbacks"] == 0
        and result["preference_after"] == "gpu"
        else "FAIL"
    )
    return result


def quit_hidden(exe, out, name, **extra):
    """Closed to the background, the app's event loop is ended in order."""
    choose_gpu()
    result = {"phase": name, "extra": extra}
    result["settings"] = keep_running_on_close()
    launch = Launch(exe, out / f"{name}.log", **extra)
    handle = process_handle(launch.pid)
    result["gpu_ready"] = bool(launch.wait_event(RENDERER, "gpu_ready", 180))
    launch.wait_event(METRIC, "core_ready_frame", 180)
    result["window"] = wait_window(launch.pid, 60)
    time.sleep(5)
    for hwnd in app_windows(launch.pid):
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    deadline = time.monotonic() + 20
    while app_windows(launch.pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    result["hidden"] = not app_windows(launch.pid)
    result["alive_hidden"] = wait_exit(handle, 0) is None
    time.sleep(4)
    thread, thread_id, _ = main_thread(launch.pid)
    kernel32.CloseHandle(thread)
    result["posted"] = bool(user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0))
    code = wait_exit(handle, 40)
    if code is None:
        kernel32.TerminateProcess(handle, 9)
        wait_exit(handle, 10)
        code = "killed after it did not exit"
    result["exit"] = code
    time.sleep(1)
    result["probe_lines"] = probe_lines(launch)
    launch.save()
    if extra.get("FLECTAR_PROBE_RELEASE") == "0":
        result["verdict"] = f"EXIT {code:#x}" if isinstance(code, int) else f"EXIT {code}"
    else:
        result["verdict"] = (
            "PASS"
            if result["gpu_ready"] and result["hidden"] and result["alive_hidden"] and code == 0
            else "FAIL"
        )
    return result


def at_event_loop(launch):
    found = launch.wait_event(METRIC, "event_loop_entered", 180)
    return found and found[0]


def at_first_frame(launch):
    found = launch.wait_event(RENDERER, "gpu_ready", 180)
    return found and found[0]


def main(out, exe):
    if os.name != "nt":
        sys.exit("probe738.py suspends a native Windows thread; run it on Windows")
    declare()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    phases = [
        lambda: normal(exe, out),
        lambda: killed(exe, out),
        lambda: hang(exe, out, "hang", at_event_loop),
        lambda: hang(exe, out, "hang-2", at_event_loop),
        lambda: hang(exe, out, "hang-frame", at_first_frame),
        lambda: normal(exe, out),
        lambda: normal(exe, out, "unreleased", FLECTAR_PROBE_RELEASE="0"),
        lambda: normal(exe, out, "normal-again"),
        lambda: returns(exe, out, "returns"),
        lambda: returns(exe, out, "returns-none", FLECTAR_PROBE_KEEP="none"),
        lambda: returns(exe, out, "returns-again"),
        lambda: quit_hidden(exe, out, "quit-hidden"),
        lambda: quit_hidden(exe, out, "quit-hidden-unreleased", FLECTAR_PROBE_RELEASE="0"),
        lambda: quit_hidden(exe, out, "quit-hidden-none", FLECTAR_PROBE_KEEP="none"),
        # No release at the end of the event loop, with each way to poll after a hide.
        lambda: returns(exe, out, "returns-unreleased", FLECTAR_PROBE_RELEASE="0"),
        lambda: returns(exe, out, "returns-nopoll", FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="0"),
        lambda: returns(exe, out, "returns-wait", FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="wait"),
        lambda: returns(exe, out, "returns-none-2", FLECTAR_PROBE_KEEP="none"),
        lambda: normal(exe, out, "unreleased-nopoll", FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="0"),
        lambda: normal(exe, out, "unreleased-wait", FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="wait"),
        lambda: quit_hidden(exe, out, "quit-hidden-unreleased-nopoll",
                            FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="0"),
        lambda: quit_hidden(exe, out, "quit-hidden-unreleased-wait",
                            FLECTAR_PROBE_RELEASE="0", FLECTAR_PROBE_POLL="wait"),
    ]
    for phase in phases:
        try:
            result = phase()
        except Exception as error:  # noqa: BLE001 - report and go on
            result = {"verdict": f"ERROR {type(error).__name__}: {error}"}
        results.append(result)
        print(json.dumps(result, default=str), flush=True)
        # Nothing of this phase may be left for the next.
        subprocess.run(["taskkill", "/F", "/IM", Path(exe).name], capture_output=True)
        time.sleep(2)
    (out / "results.json").write_text(json.dumps(results, indent=1, default=str))
    print("VERDICTS " + ", ".join(str(result.get("verdict")) for result in results))


if __name__ == "__main__":
    main(*sys.argv[1:3])
