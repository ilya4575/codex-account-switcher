# Codex Account Switcher — Codex desktop discovery, process control and CDP client

# Language: Python 3.14, Windows 11
# Target: OpenAI.Codex Store package, launched with --remote-debugging-port for UI injection

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import glob
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import psutil
import requests

from .netfix import ensure_proxy, proxy_env as _bypass_proxy_env
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

from . import codex_discovery as _disc
from .common import APP_NAME, DEBUG_PORT, log

WINDOWS_APPS = Path(r"C:\Program Files\WindowsApps")
LOCAL_CODEX_BIN = Path(os.path.expandvars(r"%LOCALAPPDATA%\OpenAI\Codex\bin"))


def _version_key(name: str) -> tuple:
    m = re.search(r"OpenAI\.Codex_([0-9][0-9A-Za-z.\-]*)_", name)
    if not m:
        return (0,)
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", m.group(1)))


# --------------------------------------------------------------------------- app package discovery

_APP_CACHE = {"path": None, "at": 0.0}


def _valid_package_dir(p: Path | None) -> Path | None:
    if p is None:
        return None
    try:
        if _disc.find_exe(Path(p)) is not None:
            return Path(p)
    except Exception:
        pass
    return None


def _cache_app(p: Path) -> Path:
    _APP_CACHE["path"] = p
    _APP_CACHE["at"] = time.time()
    return p


def find_app(refresh: bool = False) -> Path | None:
    """Return the installed Codex desktop app root. Supports Store and website builds.

    Microsoft Store package layout: <root>\\app\\ChatGPT.exe
    Website/standalone layout:      <root>\\ChatGPT.exe or <root>\\Codex.exe (plus resources)
    Directly listing C:\\Program Files\\WindowsApps is denied for normal users, so Store
    packages come from the running process, the AppModel registry, or PowerShell.
    """
    # 1) Running desktop process (works for every install flavor, including standalone).
    for proc in app_processes():
        p = _disc.root_from_exe(proc.get("exe") or "")
        if p:
            return _cache_app(p)
    # 2) Cached location (valid while that package version is installed)
    cached = _valid_package_dir(_APP_CACHE.get("path"))
    if cached and not refresh:
        return cached
    # 3) Fast registry + known folders discovery (no PowerShell startup cost).
    try:
        apps = _disc.discover_apps()
        if apps:
            log(f"find_app: found {apps[0]} ({_disc.find_exe(apps[0])})")
            return _cache_app(apps[0])
    except Exception as e:
        log(f"find_app: fast discovery failed: {e}")
    # 4) Store package registration through PowerShell (Appx module), any OpenAI package.
    try:
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            "Get-AppxPackage | Where-Object { $_.Name -like '*Codex*' -or $_.Name -like '*ChatGPT*' } | Select-Object -ExpandProperty InstallLocation",
        ]
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        for line in out.splitlines():
            p = _valid_package_dir(Path(line.strip()))
            if p:
                log(f"find_app: Appx lookup found {p}")
                return _cache_app(p)
    except Exception as e:
        log(f"find_app: Appx lookup failed: {e}")
    return cached


def app_server_exe(app_dir: Path | None = None) -> Path | None:
    """Bundled codex.exe used for temporary app-server sessions (OAuth login, token refresh)."""
    if app_dir is None:
        app_dir = find_app()
    if app_dir:
        for bundled in (
            app_dir / "app" / "resources" / "codex.exe",  # Store package
            app_dir / "resources" / "codex.exe",  # website / standalone install
            app_dir / "resources" / "bin" / "codex.exe",
        ):
            if bundled.exists():
                return bundled
    try:
        bins = [p / "codex.exe" for p in LOCAL_CODEX_BIN.iterdir() if (p / "codex.exe").exists()]
        if bins:
            bins.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return bins[0]
    except Exception:
        pass
    return None


def codex_cli_version(exe: Path | None) -> str:
    if not exe:
        return "0.179.0-alpha.5.1"
    try:
        out = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        m = re.search(r"(\d+\.\d+\.\d+[^\s]*)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "0.179.0-alpha.5.1"


# --------------------------------------------------------------------------- processes


def _proc_info(p: psutil.Process) -> dict[str, Any] | None:
    try:
        return {
            "pid": p.pid,
            "ppid": p.ppid(),
            "name": p.name(),
            "exe": (p.exe() or ""),
            "cmdline": p.cmdline() or [],
            "create_time": p.create_time(),
        }
    except Exception:
        return None


def app_processes() -> list[dict[str, Any]]:
    out = []
    for p in psutil.process_iter():
        try:
            if (p.name() or "").lower() not in _disc.APP_EXE_NAMES_LOWER:
                continue
        except Exception:
            continue
        info = _proc_info(p)
        if not info:
            continue
        # Validate the actual install layout (Electron resources), not just the path prefix:
        # this accepts Store packages and website installs while excluding codex.exe CLI/server.
        if _disc.root_from_exe(info.get("exe")) is not None:
            out.append(info)
    return out


def app_server_processes() -> list[dict[str, Any]]:
    """Long-running app-server children spawned by the desktop app (not our temp sessions)."""
    out = []
    local_bin = str(LOCAL_CODEX_BIN).lower()
    for p in psutil.process_iter():
        try:
            if (p.name() or "").lower() != "codex.exe":
                continue
        except Exception:
            continue
        info = _proc_info(p)
        if not info:
            continue
        exe = info["exe"].lower()
        cmd = " ".join(info["cmdline"]).lower()
        if local_bin in exe and "app-server" in cmd:
            out.append(info)
    return out


def _taskkill(pid: int, force: bool = False) -> None:
    args = ["taskkill", "/PID", str(pid)]
    if force:
        args.append("/F")
    try:
        subprocess.run(args, capture_output=True, timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def stop_app(graceful_wait: float = 2.2) -> float:
    """Close the desktop app, waiting for clean exit so Electron flushes state. Returns seconds spent."""
    t0 = time.time()
    procs = app_processes()
    if not procs:
        _kill_orphan_app_servers()
        return time.time() - t0
    pids = {p["pid"] for p in procs}
    roots = [p for p in procs if p["ppid"] not in pids]
    # Ask main windows to close (WM_CLOSE) first so persisted state is flushed.
    for p in roots:
        _taskkill(p["pid"], force=False)
    deadline = time.time() + graceful_wait
    while time.time() < deadline:
        if not app_processes():
            break
        time.sleep(0.1)
    # Force anything still alive.
    for p in app_processes():
        try:
            psutil.Process(p["pid"]).kill()
        except Exception:
            pass
    deadline = time.time() + 1.5
    while time.time() < deadline and app_processes():
        time.sleep(0.08)
    _kill_orphan_app_servers()
    return time.time() - t0


def _kill_orphan_app_servers() -> None:
    for p in app_server_processes():
        try:
            psutil.Process(p["pid"]).kill()
        except Exception:
            pass


def focus_app_window(pids: set[int] | None = None) -> bool:
    """Bring the first visible titled top-level window of the Codex processes to the front."""
    if pids is None:
        pids = {p["pid"] for p in app_processes()}
    if not pids:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        try:
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in pids and user32.GetWindowTextLengthW(hwnd) > 0:
                    found.append(int(hwnd or 0))
        except Exception:
            pass
        return True

    user32.EnumWindows(_enum, 0)
    if not found:
        return False
    hwnd = found[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
    user32.SetForegroundWindow(hwnd)
    return True


def app_window_visible(pids: set[int] | None = None) -> bool:
    """True when one of the Codex processes owns a visible titled top-level window."""
    if pids is None:
        pids = {p["pid"] for p in app_processes()}
    if not pids:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    found = {"v": False}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        try:
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in pids and user32.GetWindowTextLengthW(hwnd) > 0:
                    found["v"] = True
                    return False
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_enum, 0)
    except Exception:
        return False
    return found["v"]


def launch_app(app_dir: Path | None = None, port: int = DEBUG_PORT) -> subprocess.Popen:
    app_dir = app_dir or find_app()
    exe = _disc.find_exe(app_dir)
    if not exe:
        raise RuntimeError("Codex app executable not found")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    env = os.environ.copy()
    from . import netfix

    route = netfix.resolve_route(force=True)
    base = [str(exe), f"--remote-debugging-port={port}", "--disable-quic"]
    if route["mode"] == "upstream":
        # VPN/proxy is up: Chromium talks to the proxy directly; no netfix hop.
        netfix.apply_env(env)
        args = base + [f"--proxy-server={route['proxy']}"]
    elif route["mode"] == "tun":
        # VPN TUN routes traffic itself: no proxy flags, no netfix.
        netfix.apply_env(env)
        args = base + ["--no-proxy-server"]
    else:
        try:
            proxy_url = ensure_proxy().url
        except Exception:
            proxy_url = ""
        if proxy_url:
            env.update(_bypass_proxy_env())
            args = base + [f"--proxy-server={proxy_url}"]
        else:
            args = base
    log(f"launch: {exe} route={route['mode']} ({route['label']})")
    return subprocess.Popen(
        args,
        cwd=str(exe.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
        env=env,
    )


# --------------------------------------------------------------------------- CDP


# Loopback CDP discovery must never go through the Windows/VPN system proxy:
# requests/urllib honor the registry proxy by default, which turns 127.0.0.1:<port>
# into a proxy request and makes a perfectly healthy Codex look "not answering".
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def cdp_targets(port: int = DEBUG_PORT, timeout: float = 1.2) -> list[dict[str, Any]] | None:
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/json", timeout=timeout) as r:
            if int(getattr(r, "status", 0) or 0) != 200:
                return None
            data = json.loads(r.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, list) else None
    except Exception:
        return None


def pick_page(targets: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not targets:
        return None
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        if "app://" in t.get("url", ""):
            return t
    return pages[0] if pages else None


def wait_for_page(port: int = DEBUG_PORT, timeout: float = 25.0) -> dict[str, Any] | None:
    end = time.time() + timeout
    while time.time() < end:
        t = pick_page(cdp_targets(port))
        if t:
            return t
        time.sleep(0.2)
    return None


class CDPError(RuntimeError):
    pass


class CDP:
    """Synchronous Chrome DevTools Protocol connection to the Codex renderer page."""

    def __init__(self, ws_url: str):
        self.ws = ws_connect(
            ws_url,
            proxy=None,
            max_size=128 * 1024 * 1024,
            open_timeout=5,
            ping_interval=15,
            ping_timeout=15,
            close_timeout=2,
        )
        self.n = 0
        self.events: list[dict[str, Any]] = []

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def _recv(self, timeout: float) -> dict[str, Any] | None:
        try:
            raw = self.ws.recv(timeout=timeout)
        except TimeoutError:
            return None
        return json.loads(raw)

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while True:
            remaining = end - time.time()
            if remaining <= 0:
                raise TimeoutError(method)
            msg = self._recv(remaining)
            if msg is None:
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CDPError(f"{method}: {json.dumps(msg['error'], ensure_ascii=False)[:500]}")
                return msg.get("result", {})
            self.events.append(msg)

    def drain(self, wait: float = 0.0) -> list[dict[str, Any]]:
        """Collect pending protocol events (binding calls, context changes)."""
        got: list[dict[str, Any]] = []
        first = True
        while True:
            try:
                msg = self._recv(wait if first else 0.0)
            except ConnectionClosed:
                raise
            first = False
            if msg is None:
                break
            self.events.append(msg)
        if self.events:
            got = self.events[:]
            self.events.clear()
        return got

    def evaluate(self, expr: str, await_promise: bool = False, timeout: float = 12.0) -> Any:
        r = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "awaitPromise": await_promise,
                "returnByValue": True,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in r:
            raise CDPError(f"JS exception: {json.dumps(r['exceptionDetails'], ensure_ascii=False)[:600]}")
        return r.get("result", {}).get("value")


def json_for_js(obj: Any) -> str:
    # U+2028/U+2029 are valid JSON but historically broke JS parsers; escape them anyway.
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return s.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
