# Codex Patcher — makes every Codex launch start with the switcher's CDP port.
# Also acts as the launcher invoked by patched shortcuts (--launch).

# Language: Python 3.14, Windows 11
# Target: Microsoft Store and website-installed Codex desktop builds.

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import winreg
from pathlib import Path
from typing import Any

from . import codex_discovery as disc

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "CodexAccountSwitcher"
PATCHER_NAME = "CodexPatcher.exe"
LAUNCH_ARG = "--launch"
DEFAULT_DEBUG_PORT = 9333


def _local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))


def patcher_root() -> Path:
    """Stable location for the launcher copy and patcher log."""
    override = os.environ.get("CODEX_PATCHER_HOME")
    if override:
        return Path(override)
    return _local_appdata() / "CodexAccountSwitcher"


def switcher_state_root() -> Path:
    override = os.environ.get("CODEX_SWITCHER_HOME")
    if override:
        return Path(override)
    return _local_appdata() / "CodexAccountSwitcher"


def log_path() -> Path:
    return patcher_root() / "logs" / "patcher.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def _read_profiles_state() -> dict[str, Any]:
    path = switcher_state_root() / "data" / "profiles.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_debug_port() -> int:
    raw = _read_profiles_state().get("debug_port", 0)
    try:
        port = int(raw or 0)
    except Exception:
        port = 0
    if 1024 <= port <= 65535:
        return port
    return DEFAULT_DEBUG_PORT


def read_upstream_proxy() -> str:
    raw = str(_read_profiles_state().get("upstream_proxy", "") or "").strip()
    if not raw or raw.lower() in ("off", "none", "direct", "auto"):
        return ""
    low = raw.lower()
    if low.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://")):
        return raw
    return ""


# --------------------------------------------------------------------------- local state / CDP probes


def _local_opener() -> urllib.request.OpenerDirector:
    # Loopback CDP probes must bypass the Windows/VPN system proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def cdp_alive(port: int, timeout: float = 0.6) -> bool:
    try:
        with _local_opener().open(f"http://127.0.0.1:{int(port)}/json", timeout=timeout) as r:
            return int(getattr(r, "status", 0) or 0) == 200
    except Exception:
        return False


def port_is_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _runtime_file() -> Path:
    return switcher_state_root() / "data" / "runtime.json"


def _read_switcher_runtime() -> dict[str, Any]:
    """Live state published by the running switcher (in-memory port + actual egress route)."""
    try:
        data = json.loads(_runtime_file().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        pid = int(data.get("pid") or 0)
        port = int(data.get("port") or 0)
        if pid <= 0 or not (1024 <= port <= 65535):
            return {}
        try:
            import psutil

            if (psutil.Process(pid).name() or "").lower() != "codexaccountswitcher.exe":
                return {}
        except Exception:
            return {}
        return data
    except Exception:
        return {}


def write_debug_port(port: int) -> bool:
    """Persist an auto-picked port so manager and future launches agree."""
    path = switcher_state_root() / "data" / "profiles.json"
    try:
        if not path.exists():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
            return False
        if int(data.get("debug_port") or 0) == int(port):
            return True
        data["debug_port"] = int(port)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        log(f"launcher: saved debug port {port}")
        return True
    except Exception as e:
        log(f"launcher: could not save debug port {port}: {e}")
        return False


def _app_processes() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        import psutil
    except Exception:
        return out
    for p in psutil.process_iter(["pid", "ppid", "name", "exe", "cmdline", "create_time"]):
        try:
            info = p.info
            if (info.get("name") or "").lower() not in disc.APP_EXE_NAMES_LOWER:
                continue
            exe = str(info.get("exe") or "")
            if disc.root_from_exe(exe) is None:
                continue
            out.append(
                {
                    "pid": int(info.get("pid") or 0),
                    "ppid": int(info.get("ppid") or 0),
                    "exe": exe,
                    "cmdline": list(info.get("cmdline") or []),
                    "create_time": float(info.get("create_time") or 0.0),
                }
            )
        except Exception:
            continue
    return out


def debug_port_from_cmdline(cmdline: Any) -> int:
    if isinstance(cmdline, (list, tuple)):
        s = " ".join(str(x) for x in cmdline)
    else:
        s = str(cmdline or "")
    m = re.search(r"--remote-debugging-port=(\d+)", s)
    if not m:
        return 0
    try:
        p = int(m.group(1))
    except ValueError:
        return 0
    return p if 1024 <= p <= 65535 else 0


def _kill_orphan_app_servers() -> None:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    bin_prefix = str(Path(local) / "OpenAI" / "Codex" / "bin").lower()
    try:
        import psutil
    except Exception:
        return
    for p in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
        try:
            info = p.info
            if (info.get("name") or "").lower() != "codex.exe":
                continue
            exe = str(info.get("exe") or "").lower()
            cmd = " ".join(info.get("cmdline") or []).lower()
            if bin_prefix in exe and "app-server" in cmd:
                try:
                    psutil.Process(int(info.get("pid") or 0)).kill()
                except Exception:
                    pass
        except Exception:
            continue


def stop_codex_processes(graceful_wait: float = 1.5) -> None:
    """Close a bare (no-CDP) Codex so the relaunch with debug flags can own the instance."""
    procs = _app_processes()
    if not procs:
        _kill_orphan_app_servers()
        return
    pids = {p["pid"] for p in procs}
    roots = [p for p in procs if p["ppid"] not in pids and p["pid"]]
    for p in roots:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(p["pid"])],
                capture_output=True,
                timeout=6,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    deadline = time.time() + max(0.2, float(graceful_wait))
    while time.time() < deadline and _app_processes():
        time.sleep(0.1)
    for p in _app_processes():
        try:
            import psutil

            psutil.Process(p["pid"]).kill()
        except Exception:
            pass
    deadline = time.time() + 1.5
    while time.time() < deadline and _app_processes():
        time.sleep(0.08)
    _kill_orphan_app_servers()


def _focus_codex_window(procs: list[dict[str, Any]]) -> bool:
    pids = {int(p.get("pid") or 0) for p in procs if p.get("pid")}
    if not pids:
        return False
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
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
        user32.ShowWindow(found[0], 9)
        user32.SetForegroundWindow(found[0])
        return True
    except Exception:
        return False


def running_app_roots() -> list[Path]:
    out: list[Path] = []
    try:
        import psutil  # bundled into the patcher exe
    except Exception:
        return out
    try:
        for p in psutil.process_iter(["name", "exe"]):
            try:
                name = (p.info.get("name") or "").lower()
                if name not in disc.APP_EXE_NAMES_LOWER:
                    continue
                root = disc.root_from_exe(p.info.get("exe"))
                if root is not None:
                    out.append(root)
            except Exception:
                continue
    except Exception:
        pass
    return out


def find_codex_apps(include_shortcuts: bool = False) -> list[Path]:
    """All detected Codex desktop roots: running, saved, registry/known paths, shortcuts."""
    out: list[Path] = []
    seen: set[str] = set()

    def add(root: Path | None) -> None:
        if root is None:
            return
        try:
            key = str(root.resolve()).lower()
        except OSError:
            key = str(root).lower()
        if key in seen:
            return
        if disc.find_exe(root) is not None:
            seen.add(key)
            out.append(root)

    for root in running_app_roots():
        add(root)
    for root in _load_saved_roots():
        add(root)
    try:
        for root in disc.discover_apps():
            add(root)
    except Exception as e:
        log(f"discover_apps failed: {e}")
    if include_shortcuts or not out:
        for target in discover_shortcut_targets():
            add(disc.root_from_exe(target))
    return out


def _roots_file() -> Path:
    return patcher_root() / "codex_roots.json"


def _load_saved_roots() -> list[Path]:
    try:
        data = json.loads(_roots_file().read_text(encoding="utf-8"))
        raw = data.get("roots") if isinstance(data, dict) else []
        return [Path(x) for x in raw if isinstance(x, str) and x]
    except Exception:
        return []


def _save_saved_roots(roots: list[Path], dry_run: bool = False) -> None:
    if dry_run:
        return
    try:
        p = _roots_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"roots": [str(r) for r in roots], "saved_at": time.time()}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    except Exception as e:
        log(f"could not save Codex roots: {e}")


def discover_shortcut_targets(
    search_dirs: list[Path] | None = None, timeout: float = 25.0
) -> list[str]:
    """Scan Start Menu/Desktop/taskbar .lnk files for targets that look like Codex Electron apps."""
    dirs = search_dirs if search_dirs is not None else _shortcut_search_dirs()
    existing = [d for d in dirs if d.exists()]
    if not existing:
        return []
    dir_array = ", ".join(_ps_quote(str(d)) for d in existing)
    script = f"""
$ErrorActionPreference = 'SilentlyContinue'
try {{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 }} catch {{}}
$sh = New-Object -ComObject WScript.Shell
$dirs = @({dir_array})
foreach ($d in $dirs) {{
  if (-not (Test-Path -LiteralPath $d)) {{ continue }}
  $files = @()
  try {{ $files = Get-ChildItem -LiteralPath $d -Recurse -Filter *.lnk -File -ErrorAction SilentlyContinue }} catch {{}}
  foreach ($f in $files) {{
    try {{
      $s = $sh.CreateShortcut($f.FullName)
      $t = [Environment]::ExpandEnvironmentVariables([string]$s.TargetPath).Trim()
      if (-not $t) {{ continue }}
      $tn = [System.IO.Path]::GetFileName($t).ToLower()
      if ($tn -eq 'update.exe') {{
        # Squirrel shortcut: Update.exe --processStart "Codex.exe". Resolve the real app exe.
        $base = Split-Path -Parent $t
        $arg = [string]$s.Arguments
        $names = @('Codex.exe', 'ChatGPT.exe')
        if ($arg -match '--processStart(?:=|\\s+)"?([^"\\s]+)"?') {{
          $pn = [System.IO.Path]::GetFileName($Matches[1])
          if ($pn) {{ $names = @($pn) + $names }}
        }}
        $subdirs = @()
        try {{ $subdirs = @(Get-ChildItem -LiteralPath $base -Directory -Filter 'app-*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending) }} catch {{}}
        $resolved = ''
        foreach ($n in $names) {{
          if ($resolved) {{ break }}
          $direct = Join-Path $base $n
          if (Test-Path -LiteralPath $direct) {{ $resolved = $direct; break }}
          foreach ($sd in $subdirs) {{
            foreach ($rel in @($n, "app\\$n")) {{
              $cand = Join-Path $sd.FullName $rel
              if (Test-Path -LiteralPath $cand) {{ $resolved = $cand; break }}
            }}
            if ($resolved) {{ break }}
          }}
        }}
        if (-not $resolved) {{ continue }}
        $t = $resolved
        $tn = [System.IO.Path]::GetFileName($t).ToLower()
      }}
      if ($tn -ne 'chatgpt.exe' -and $tn -ne 'codex.exe') {{ continue }}
      $p1 = Split-Path -Parent $t
      $r1 = Join-Path $p1 'resources'
      $ok = (Test-Path -LiteralPath (Join-Path $r1 'app.asar')) -or (Test-Path -LiteralPath (Join-Path $r1 'app.asar.unpacked')) -or (Test-Path -LiteralPath (Join-Path $r1 'app'))
      if (-not $ok) {{
        $p2 = Split-Path -Parent $p1
        $r2 = Join-Path $p2 'resources'
        $ok = (Test-Path -LiteralPath (Join-Path $r2 'app.asar')) -or (Test-Path -LiteralPath (Join-Path $r2 'app.asar.unpacked')) -or (Test-Path -LiteralPath (Join-Path $r2 'app'))
      }}
      if ($ok) {{ Write-Output $t }}
    }} catch {{}}
  }}
}}
"""
    tmp = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="codex-scan-", suffix=".ps1")
        os.close(fd)
        tmp = Path(tmp_name)
        tmp.write_text(script, encoding="utf-8-sig")
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(tmp)],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = proc.stdout.decode("utf-8", errors="replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
        return [line.strip() for line in out.splitlines() if line.strip().lower().endswith((".exe",))]
    except Exception as e:
        log(f"shortcut target scan failed: {e}")
        return []
    finally:
        try:
            if tmp is not None:
                tmp.unlink()
        except OSError:
            pass


def _exe_from_command(cmd: str) -> Path | None:
    s = os.path.expandvars(str(cmd or "").strip())
    if not s:
        return None
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            return Path(s[1:end])
    low = s.lower()
    idx = low.find(".exe")
    if idx != -1:
        return Path(s[: idx + 4].strip('"'))
    first = s.split(" ", 1)[0].strip('"')
    return Path(first) if first else None


def build_launch_args(port: int, upstream_proxy: str = "") -> list[str]:
    args = [f"--remote-debugging-port={int(port)}", "--disable-quic"]
    if upstream_proxy:
        args.append(f"--proxy-server={upstream_proxy}")
    return args


def build_launcher_route_args(port: int, runtime: dict[str, Any] | None = None, saved_upstream: str = "") -> list[str]:
    """Mirror the manager's launch_app route flags when live runtime state is available."""
    runtime = runtime if isinstance(runtime, dict) else {}
    mode = str(runtime.get("route_mode") or "")
    proxy = str(runtime.get("proxy") or "")
    if mode == "tun":
        return [f"--remote-debugging-port={int(port)}", "--disable-quic", "--no-proxy-server"]
    if mode in ("upstream", "direct") and proxy:
        return [f"--remote-debugging-port={int(port)}", "--disable-quic", f"--proxy-server={proxy}"]
    return build_launch_args(port, saved_upstream)


def _launcher_env(runtime: dict[str, Any] | None, saved_upstream: str = "") -> dict[str, str]:
    env = os.environ.copy()
    runtime = runtime if isinstance(runtime, dict) else {}
    mode = str(runtime.get("route_mode") or "")
    proxy = str(runtime.get("proxy") or "") or saved_upstream
    if mode == "upstream" and not proxy:
        proxy = saved_upstream
    if mode == "tun":
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            env.pop(k, None)
        return env
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    if proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[k] = proxy
    return env


def switcher_running() -> bool:
    try:
        import psutil
    except Exception:
        return False
    try:
        for p in psutil.process_iter(["name"]):
            try:
                if (p.info.get("name") or "").lower() == "codexaccountswitcher.exe":
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def start_switcher(dry_run: bool = False) -> bool:
    """Start CodexAccountSwitcher.exe detached (hidden window/tray), once."""
    if switcher_running():
        return True
    exe = find_switcher_exe()
    if exe is None:
        log("switcher: CodexAccountSwitcher.exe not found (place it on Desktop or next to the patcher)")
        return False
    log(f"switcher: starting {exe}")
    if dry_run:
        return True
    env = os.environ.copy()
    # The launcher starts Codex itself right after; suppress the manager's own startup launch.
    env["CODEX_SWITCHER_LAUNCHER_OWNS_START"] = "1"
    try:
        subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
            env=env,
        )
        return True
    except Exception as e:
        log(f"switcher: start failed: {e}")
        return False


def ensure_switcher_running(dry_run: bool = False) -> bool:
    if switcher_running():
        return True
    return start_switcher(dry_run=dry_run)


def launch_codex(port: int | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Start Codex with the debug port on the active switcher port and route.

    If a bare Codex is already open (no CDP), Electron's single-instance lock would swallow our
    flags, so that instance is closed and relaunched cleanly. The switcher itself is started
    when it is not running, so a patched shortcut works on the very first launch.
    """
    apps = find_codex_apps()
    if not apps:
        raise RuntimeError("Codex не найден (ни Store, ни установленная с сайта версия)")
    root = apps[0]
    exe = disc.find_exe(root)
    if exe is None:
        raise RuntimeError(f"Исполняемый файл Codex не найден в {root}")
    runtime = _read_switcher_runtime()
    if not dry_run and not runtime.get("port"):
        # First launch after patching: start the switcher first so it publishes the real
        # route (netfix proxy / upstream / tun) and port before Codex starts.
        was_running = switcher_running()
        if ensure_switcher_running(dry_run=False):
            # One-file PyInstaller cold start can take several seconds; an already-running
            # switcher should publish much faster.
            deadline = time.time() + (1.5 if was_running else 12.0)
            while time.time() < deadline:
                runtime = _read_switcher_runtime()
                if runtime.get("port"):
                    break
                time.sleep(0.1)
            if runtime.get("port"):
                log(f"launcher: switcher started first; runtime port={runtime.get('port')} mode={runtime.get('route_mode')}")
            else:
                log("launcher: switcher runtime not published yet; using saved port/route")
    procs = _app_processes()
    running_ports: list[int] = []
    for p in procs:
        rp = debug_port_from_cmdline(p.get("cmdline"))
        if rp and rp not in running_ports:
            running_ports.append(rp)
    log(f"launcher: start exe={exe} procs={len(procs)} cdp_ports={running_ports} runtime_port={runtime.get('port')}")

    # An existing Codex already serving CDP is the managed instance: reuse it.
    for rp in running_ports:
        if cdp_alive(rp):
            sw = ensure_switcher_running(dry_run=dry_run)
            if not dry_run:
                _focus_codex_window(procs)
            log(f"launcher: Codex already running with CDP on port {rp}; switcher={sw}")
            return {"ok": True, "exe": str(exe), "args": [], "port": rp, "already_running": True, "switcher": sw, "cdp": True}

    # Flags were passed and Codex is still starting: give CDP a short window before restarting.
    if procs and running_ports and not dry_run:
        deadline = time.time() + 7.0
        while time.time() < deadline:
            for rp in running_ports:
                if cdp_alive(rp, timeout=0.4):
                    sw = ensure_switcher_running(dry_run=dry_run)
                    _focus_codex_window(procs)
                    log(f"launcher: Codex came up with CDP on port {rp}; switcher={sw}")
                    return {"ok": True, "exe": str(exe), "args": [], "port": rp, "already_running": True, "switcher": sw, "cdp": True}
            procs = _app_processes()
            if not procs:
                break
            time.sleep(0.25)

    # Bare or stuck instance: close it first so the new process owns --remote-debugging-port.
    if procs:
        log(f"launcher: Codex running without CDP (pids={[p['pid'] for p in procs]}); restarting with debug flags")
        if not dry_run:
            stop_codex_processes()

    saved_upstream = read_upstream_proxy()
    if port is not None and int(port) > 0:
        chosen = int(port)
    elif runtime.get("port"):
        chosen = int(runtime["port"])
    else:
        chosen = read_debug_port()
    if not dry_run and not port_is_free(chosen) and not cdp_alive(chosen, timeout=0.3):
        new_port = pick_free_port()
        log(f"launcher: port {chosen} is busy; picking free port {new_port}")
        write_debug_port(new_port)
        chosen = new_port
    route_args = build_launcher_route_args(chosen, runtime, saved_upstream)
    args = [str(exe)] + route_args
    log(f"launcher: {'(dry-run) ' if dry_run else ''}{exe} {' '.join(route_args)}")
    if dry_run:
        return {"ok": True, "exe": str(exe), "args": args, "port": chosen}

    env = _launcher_env(runtime, saved_upstream)
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    p = subprocess.Popen(
        args,
        cwd=str(exe.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
        env=env,
    )
    log(f"launcher: launched pid={p.pid} port={chosen}")
    sw = ensure_switcher_running(dry_run=False)
    cdp_ok = False
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if cdp_alive(chosen, timeout=0.4):
            cdp_ok = True
            break
        if not _app_processes():
            cdp_ok = cdp_alive(chosen, timeout=0.4)
            break
        time.sleep(0.25)
    if not cdp_ok:
        cdp_ok = cdp_alive(chosen, timeout=0.4)
    log(f"launcher: launched Codex cdp={'ok' if cdp_ok else 'NO'} port={chosen} switcher={sw}")
    return {
        "ok": bool(cdp_ok),
        "exe": str(exe),
        "args": args,
        "port": chosen,
        "pid": p.pid,
        "switcher": sw,
        "cdp": cdp_ok,
    }


# --------------------------------------------------------------------------- shortcuts


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _shortcut_search_dirs() -> list[Path]:
    userprofile = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    appdata = Path(os.environ.get("APPDATA") or (userprofile / "AppData" / "Roaming"))
    public = Path(os.environ.get("PUBLIC") or r"C:\Users\Public")
    programdata = Path(os.environ.get("PROGRAMDATA") or r"C:\ProgramData")
    dirs = [
        userprofile / "Desktop",
        public / "Desktop",
        appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        programdata / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        appdata / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar",
        appdata / "Microsoft" / "Internet Explorer" / "Quick Launch",
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def patch_shortcuts(
    exe_paths: list[str],
    launcher: str,
    *,
    search_dirs: list[Path] | None = None,
    desktop: Path | None = None,
    create_desktop_shortcut: bool = True,
    dry_run: bool = False,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Redirect Codex .lnk files to the launcher (--launch). Returns changed/created/errors."""
    result: dict[str, Any] = {"changed": [], "created": [], "errors": [], "skipped": [], "targets": []}
    exe_list = [str(Path(e)) for e in exe_paths if e]
    if not exe_list:
        return result
    if dry_run:
        # Report likely shortcuts without touching disk.
        try:
            dirs = search_dirs if search_dirs is not None else _shortcut_search_dirs()
            # Detection only: list .lnk files whose name hints Codex/ChatGPT.
            for d in dirs:
                if not d.exists():
                    continue
                for f in d.rglob("*.lnk"):
                    if any(tok in f.name.lower() for tok in ("codex", "chatgpt")):
                        result["skipped"].append(str(f))
        except Exception:
            pass
        result["changed"] = list(result["skipped"])
        log(f"shortcuts dry-run candidates: {len(result['changed'])}")
        return result

    dirs = search_dirs if search_dirs is not None else _shortcut_search_dirs()
    existing_dirs = [d for d in dirs if d.exists()]
    exe_array = ", ".join(_ps_quote(e.lower()) for e in exe_list)
    dir_array = ", ".join(_ps_quote(str(d)) for d in existing_dirs)
    first_exe = exe_list[0]
    if desktop is None:
        desktop = Path(os.environ.get("USERPROFILE") or str(Path.home())) / "Desktop"
    create_flag = 1 if create_desktop_shortcut else 0
    script = f"""
$ErrorActionPreference = 'Stop'
try {{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 }} catch {{}}
$sh = New-Object -ComObject WScript.Shell
$exeList = @({exe_array})
$exeSet = @{{}}
foreach ($e in $exeList) {{ $exeSet[$e.ToLower()] = $true }}
$launcher = {_ps_quote(launcher)}
$launcherLower = $launcher.ToLower()
$dirs = @({dir_array})
$desktop = {_ps_quote(str(desktop))}
$desktopLower = $desktop.ToLower()
$firstExe = {_ps_quote(first_exe)}
$createDesktop = {create_flag}
$desktopChanged = 0
foreach ($d in $dirs) {{
  if (-not (Test-Path -LiteralPath $d)) {{ continue }}
  $files = @()
  try {{ $files = Get-ChildItem -LiteralPath $d -Recurse -Filter *.lnk -File -ErrorAction SilentlyContinue }} catch {{}}
  foreach ($f in $files) {{
    try {{
      $s = $sh.CreateShortcut($f.FullName)
      $t = [Environment]::ExpandEnvironmentVariables([string]$s.TargetPath).Trim()
      if (-not $t) {{ continue }}
      $tl = $t.ToLower()
      $matched = $exeSet.ContainsKey($tl)
      if (-not $matched) {{
        $tn = [System.IO.Path]::GetFileName($tl)
        if ($tn -eq 'codexpatcher.exe' -and ([string]$s.Arguments) -match '--launch') {{
          # Already launched through a patcher copy (possibly an older location): redirect to current launcher.
          $matched = $true
        }}
        if (-not $matched -and $tn -eq 'update.exe') {{
          # Squirrel shortcut (Update.exe --processStart ...) living next to app-* Codex builds.
          $base = Split-Path -Parent $t
          try {{
            $subs = @(Get-ChildItem -LiteralPath $base -Directory -Filter 'app-*' -ErrorAction SilentlyContinue)
            foreach ($sd in $subs) {{
              foreach ($rel in @('Codex.exe', 'ChatGPT.exe', 'app\\Codex.exe', 'app\\ChatGPT.exe')) {{
                if (Test-Path -LiteralPath (Join-Path $sd.FullName $rel)) {{ $matched = $true; break }}
              }}
              if ($matched) {{ break }}
            }}
          }} catch {{}}
        }}
        if (-not $matched -and ($tn -eq 'chatgpt.exe' -or $tn -eq 'codex.exe')) {{
          $p1 = Split-Path -Parent $t
          $p2 = Split-Path -Parent $p1
          $r1 = Join-Path $p1 'resources'
          $r2 = Join-Path $p2 'resources'
          if ((Test-Path -LiteralPath (Join-Path $r1 'app.asar')) -or (Test-Path -LiteralPath (Join-Path $r1 'app.asar.unpacked')) -or (Test-Path -LiteralPath $r1) -or (Test-Path -LiteralPath (Join-Path $r2 'app.asar'))) {{
            $matched = $true
          }}
        }}
      }}
      if (-not $matched) {{ continue }}
      $fl = $f.FullName.ToLower()
      if ($tl -eq $launcherLower -and ([string]$s.Arguments) -match '--launch') {{
        if ($fl.StartsWith($desktopLower)) {{ $desktopChanged += 1 }}
        continue
      }}
      $ic = [string]$s.IconLocation
      if (-not $ic -or $ic -match '^,\\d+$') {{ $s.IconLocation = "$firstExe,0" }}
      $s.TargetPath = $launcher
      $s.Arguments = '--launch'
      $s.WorkingDirectory = Split-Path -Parent $launcher
      $s.Save()
      Write-Output ("PATCHED|" + $f.FullName + "|" + $t)
      if ($fl.StartsWith($desktopLower)) {{ $desktopChanged += 1 }}
    }} catch {{
      Write-Output ("ERROR|" + $f.FullName + "|" + $_.Exception.Message)
    }}
  }}
}}
if ($createDesktop -eq 1 -and $desktopChanged -eq 0 -and (Test-Path -LiteralPath $desktop)) {{
  $cand = Join-Path $desktop 'Codex.lnk'
  if (Test-Path -LiteralPath $cand) {{
    try {{
      $cs = $sh.CreateShortcut($cand)
      $ct = ([string]$cs.TargetPath).ToLower()
      if (-not ($exeSet.ContainsKey($ct) -or ($ct -eq $launcherLower -and ([string]$cs.Arguments) -match '--launch'))) {{
        $cand = Join-Path $desktop 'Codex (Switcher).lnk'
      }}
    }} catch {{ $cand = Join-Path $desktop 'Codex (Switcher).lnk' }}
  }}
  try {{
    $cs = $sh.CreateShortcut($cand)
    if (-not (Test-Path -LiteralPath $cand) -or -not ([string]$cs.TargetPath)) {{
      $cs.TargetPath = $launcher
      $cs.Arguments = '--launch'
      $cs.WorkingDirectory = Split-Path -Parent $launcher
      $cs.IconLocation = "$firstExe,0"
      $cs.Description = 'Codex (Codex Account Switcher)'
      $cs.Save()
      Write-Output ("CREATED|" + $cand + "|" + $firstExe)
    }}
  }} catch {{
    Write-Output ("ERROR|" + $cand + "|" + $_.Exception.Message)
  }}
}}
"""
    tmp = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="codex-patcher-", suffix=".ps1")
        os.close(fd)
        tmp = Path(tmp_name)
        tmp.write_text(script, encoding="utf-8-sig")
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(tmp)],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = proc.stdout.decode("utf-8", errors="replace") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
        err = proc.stderr.decode("utf-8", errors="replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
        for raw in out.splitlines():
            line = raw.strip()
            if not line:
                continue
            parts = line.split("|", 2)
            kind = parts[0]
            path = parts[1] if len(parts) > 1 else ""
            extra = parts[2] if len(parts) > 2 else ""
            if kind == "PATCHED":
                result["changed"].append(path)
                if extra and extra not in result["targets"]:
                    result["targets"].append(extra)
                log(f"shortcut patched: {path} (was {extra})")
            elif kind == "CREATED":
                result["created"].append(path)
                log(f"shortcut created: {path}")
            elif kind == "ERROR":
                result["errors"].append(f"{path}: {extra}")
                log(f"shortcut error: {path}: {extra}")
        if err.strip():
            result["errors"].append(err.strip()[:400])
            log(f"shortcut ps stderr: {err.strip()[:400]}")
        if proc.returncode not in (0, None):
            log(f"shortcut script exit={proc.returncode}")
    except Exception as e:
        result["errors"].append(str(e))
        log(f"shortcut patch failed: {e}")
    finally:
        try:
            if tmp is not None:
                tmp.unlink()
        except OSError:
            pass
    return result


# --------------------------------------------------------------------------- autostart registry


def _matches_codex_command(cmd: str, exe_set: set[str], roots_lower: list[str]) -> bool:
    exe = _exe_from_command(cmd)
    if exe is None:
        return False
    try:
        exe_s = str(exe.resolve()).lower()
    except OSError:
        exe_s = str(exe).lower()
    if exe_s in exe_set:
        return True
    name = exe.name.lower()
    if name in disc.APP_EXE_NAMES_LOWER:
        return disc.root_from_exe(exe) is not None
    # Squirrel / NSIS update trampoline living inside (or directly above) a known Codex install root.
    if name in ("update.exe", "codex.exe"):
        for r in roots_lower:
            rr = r.rstrip("\\/")
            if exe_s.startswith(rr + os.sep):
                return True
            # Squirrel: <root>\app-1.2.3\Codex.exe + <root>\Update.exe
            if name == "update.exe" and os.path.basename(rr).startswith("app-"):
                if os.path.dirname(rr).rstrip("\\/") == os.path.dirname(exe_s).rstrip("\\/"):
                    return True
    return False


def patch_run_entries(roots: list[Path], launcher: str, dry_run: bool = False) -> list[str]:
    exe_set: set[str] = set()
    for r in roots:
        exe = disc.find_exe(r)
        if exe is not None:
            try:
                exe_set.add(str(exe.resolve()).lower())
            except OSError:
                exe_set.add(str(exe).lower())
    roots_lower = []
    for r in roots:
        try:
            roots_lower.append(str(r.resolve()).lower())
        except OSError:
            roots_lower.append(str(r).lower())
    changed: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            count = winreg.QueryInfoKey(k)[1]
            for i in range(count):
                try:
                    name, val, typ = winreg.EnumValue(k, i)
                except OSError:
                    continue
                if name == RUN_NAME or not isinstance(val, str) or typ not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    continue
                if not _matches_codex_command(val, exe_set, roots_lower):
                    continue
                new_val = f'"{launcher}" {LAUNCH_ARG}'
                if val == new_val:
                    continue
                log(f"run entry {'(dry-run) ' if dry_run else ''}{name}: {val!r} -> {new_val!r}")
                if not dry_run:
                    try:
                        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, new_val)
                    except OSError as e:
                        log(f"run entry {name} update failed: {e}")
                        continue
                changed.append(name)
    except OSError:
        pass
    return changed


def _user_search_dirs() -> list[Path]:
    """Desktop/Documents/Downloads (including redirected/OneDrive folders) for exe lookup."""
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    out: list[Path] = []

    def add(raw: Any) -> None:
        if not raw:
            return
        try:
            p = Path(os.path.expandvars(str(raw).strip().strip('"')))
        except Exception:
            return
        if p not in out:
            out.append(p)

    # Shell folder registry reflects relocated Desktop/Documents/Downloads paths.
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            0,
            winreg.KEY_READ,
        ) as k:
            for name in ("Desktop", "Personal", "{374DE290-123F-4565-9164-39C4925E467B}"):
                try:
                    val, _ = winreg.QueryValueEx(k, name)
                    add(val)
                except OSError:
                    pass
    except OSError:
        pass
    for p in (
        home / "Desktop",
        home / "Downloads",
        home / "Documents",
        home / "OneDrive" / "Desktop",
        home / "OneDrive" / "Downloads",
        home / "OneDrive" / "Documents",
    ):
        add(p)
    for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        raw = os.environ.get(key)
        if raw:
            for leaf in ("Desktop", "Downloads", "Documents"):
                add(Path(raw) / leaf)
    public = os.environ.get("PUBLIC") or r"C:\Users\Public"
    add(Path(public) / "Desktop")
    return out


def _search_file_in_dirs(dirs: list[Path], filename: str, max_depth: int = 2) -> Path | None:
    """Find a file in user folders (direct or a couple of levels deep), bounded for speed."""
    target = filename.lower()
    for root in dirs:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        if entry.name.lower() == target:
                            return Path(entry.path)
                    elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                        if entry.name.startswith(".") or entry.name.lower() in ("appdata", "node_modules", "__pycache__"):
                            continue
                        stack.append((Path(entry.path), depth + 1))
                except OSError:
                    continue
    return None


def find_switcher_exe() -> Path | None:
    # Keep an existing valid autostart path if there is one.
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, RUN_NAME)
        exe = _exe_from_command(str(val or ""))
        if exe is not None and exe.is_file():
            return exe
    except OSError:
        pass
    # A running switcher knows its own location, wherever it was moved.
    try:
        import psutil

        for p in psutil.process_iter(["name", "exe"]):
            try:
                if (p.info.get("name") or "").lower() != "codexaccountswitcher.exe":
                    continue
                exe = Path(p.info.get("exe") or "")
                if exe.is_file():
                    return exe
            except Exception:
                continue
    except Exception:
        pass
    local = _local_appdata()
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    try:
        own = Path(sys.executable).resolve()
        own_parent = own.parent
    except OSError:
        own_parent = Path(sys.executable).parent
    direct_candidates = [
        patcher_root() / "CodexAccountSwitcher.exe",
        own_parent / "CodexAccountSwitcher.exe",
        Path.cwd() / "CodexAccountSwitcher.exe",
        home / "Desktop" / "CodexAccountSwitcher.exe",
        local / "CodexAccountSwitcher" / "CodexAccountSwitcher.exe",
        local / "Programs" / "CodexAccountSwitcher" / "CodexAccountSwitcher.exe",
    ]
    for c in direct_candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    found = _search_file_in_dirs(_user_search_dirs(), "CodexAccountSwitcher.exe", max_depth=2)
    return found


def ensure_switcher_autostart(dry_run: bool = False) -> str:
    exe = find_switcher_exe()
    if exe is None:
        return ""
    cmd = f'"{exe}"'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            try:
                cur, _ = winreg.QueryValueEx(k, RUN_NAME)
            except OSError:
                cur = ""
            if str(cur or "") != cmd:
                log(f"switcher autostart {'(dry-run) ' if dry_run else ''}-> {cmd}")
                if not dry_run:
                    winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)
    except OSError as e:
        log(f"switcher autostart failed: {e}")
        return ""
    return cmd


# --------------------------------------------------------------------------- install self / main


def install_self_copy(dry_run: bool = False) -> Path:
    dst = patcher_root() / PATCHER_NAME
    src = Path(sys.executable).resolve()
    if dst.exists():
        try:
            if dst.resolve() == src:
                return dst
        except OSError:
            pass
    if not getattr(sys, "frozen", False):
        # Running from source: nothing to copy; tests pass an explicit launcher path.
        return dst
    if dry_run:
        log(f"install self (dry-run): {src} -> {dst}")
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + f".tmp-{os.getpid()}")
    try:
        shutil.copy2(src, tmp)
        try:
            os.replace(tmp, dst)
        except OSError as e:
            # The stable launcher may be running right now; keep using it.
            if dst.is_file():
                log(f"installed launcher is busy ({e}); keeping existing {dst}")
                return dst
            raise
        log(f"installed launcher: {dst}")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return dst


def run_patcher(dry_run: bool = False, launcher_override: str | None = None) -> dict[str, Any]:
    """Find Codex installs, install the launcher copy and patch shortcuts/autostart."""
    installed = install_self_copy(dry_run=dry_run)
    launcher = str(Path(launcher_override) if launcher_override else installed)
    apps = find_codex_apps(include_shortcuts=True)
    exes: list[str] = []
    for root in apps:
        exe = disc.find_exe(root)
        if exe is not None:
            exes.append(str(exe))
    result: dict[str, Any] = {
        "ok": bool(apps),
        "apps": [str(a) for a in apps],
        "exes": exes,
        "launcher": launcher,
        "shortcuts_changed": [],
        "shortcuts_created": [],
        "shortcut_errors": [],
        "run_changed": [],
        "switcher": "",
        "switcher_autostart": "",
    }
    log(f"patcher start: apps={apps} launcher={launcher} dry_run={dry_run}")
    if not apps:
        log("patcher: Codex app not found (Store package or standalone install)")
        return result
    # Also redirect shortcuts that point at the updater trampoline inside a detected install.
    shortcut_targets = list(exes)
    for root in apps:
        for rel in ("Update.exe", "app/Codex.exe", "app/ChatGPT.exe", "ChatGPT.exe", "Codex.exe"):
            cand = root / rel
            try:
                if cand.is_file() and str(cand) not in shortcut_targets:
                    shortcut_targets.append(str(cand))
            except OSError:
                pass
    sc = patch_shortcuts(shortcut_targets, launcher, dry_run=dry_run)
    preferred_root: Path | None = None
    for target in sc.get("targets", []):
        root = disc.root_from_exe(target)
        if root is not None:
            if preferred_root is None:
                preferred_root = root
            if str(root) not in result["apps"]:
                result["apps"].append(str(root))
                apps.append(root)
                if target not in exes:
                    exes.append(target)
    if preferred_root is not None:
        # Launcher should prefer the install the user's own shortcuts pointed at.
        try:
            pref_key = str(preferred_root.resolve()).lower()
        except OSError:
            pref_key = str(preferred_root).lower()
        apps.sort(
            key=lambda r: 0
            if (str(r.resolve()).lower() if r.exists() else str(r).lower()) == pref_key
            else 1
        )
        result["apps"] = [str(a) for a in apps]
    result["shortcuts_changed"] = sc.get("changed", [])
    result["shortcuts_created"] = sc.get("created", [])
    result["shortcut_errors"] = sc.get("errors", [])
    result["run_changed"] = patch_run_entries(apps, launcher, dry_run=dry_run)
    result["switcher_autostart"] = ensure_switcher_autostart(dry_run=dry_run)
    switcher_exe = find_switcher_exe()
    result["switcher"] = str(switcher_exe) if switcher_exe else ""
    _save_saved_roots(apps, dry_run=dry_run)
    log(
        "patcher done: shortcuts_changed=%d created=%d run_changed=%d autostart=%s switcher=%s errors=%d"
        % (
            len(result["shortcuts_changed"]),
            len(result["shortcuts_created"]),
            len(result["run_changed"]),
            bool(result["switcher_autostart"]),
            result["switcher"] or "missing",
            len(result["shortcut_errors"]),
        )
    )
    return result


def _message_box(text: str, title: str, error: bool = False) -> None:
    try:
        flags = 0x10 if error else 0x40
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title), flags | 0x40000)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if LAUNCH_ARG in args:
        dry_run = "--dry-run" in args
        no_ui = "--no-ui" in args
        try:
            res = launch_codex(dry_run=dry_run)
        except Exception as e:
            log(f"launcher failed: {e}")
            if not no_ui:
                _message_box(
                    "Не удалось открыть Codex.\n" + str(e) + "\n\nЗапустите CodexPatcher.exe заново.",
                    "Codex Patcher",
                    error=True,
                )
            return 1
        if isinstance(res, dict) and not dry_run:
            if not res.get("switcher"):
                msg = (
                    "Codex запущен, но CodexAccountSwitcher.exe не найден — панель аккаунтов не появится.\n\n"
                    "Положите CodexAccountSwitcher.exe в одну папку с CodexPatcher.exe (или на Рабочий стол) "
                    "и запустите CodexPatcher.exe ещё раз."
                )
                log("launcher finished: switcher exe missing")
                if not no_ui:
                    _message_box(msg, "Codex Patcher", error=True)
                else:
                    print("CodexAccountSwitcher.exe не найден")
                return 1
            if not res.get("cdp"):
                msg = (
                    f"Codex запущен, но порт отладки {res.get('port', '')} не ответил — панель аккаунтов может не появиться.\n\n"
                    "Закройте Codex и откройте его снова через этот ярлык. Если не поможет — запустите CodexPatcher.exe."
                )
                log("launcher finished: CDP did not answer")
                if not no_ui:
                    _message_box(msg, "Codex Patcher", error=True)
                else:
                    print("порт отладки не ответил")
                return 1
        return 0
    dry_run = "--dry-run" in args
    no_ui = "--no-ui" in args
    try:
        res = run_patcher(dry_run=dry_run)
    except Exception as e:
        log("patcher crashed: " + str(e))
        if not no_ui:
            _message_box("Ошибка патчера:\n" + str(e), "Codex Patcher", error=True)
        else:
            print("ошибка: " + str(e))
        return 1
    if not res["ok"]:
        log("patcher finished: Codex not found")
        if not no_ui:
            _message_box(
                "Codex не найден.\nУстановите приложение Codex (из Microsoft Store или с сайта) и запустите патчер ещё раз.",
                "Codex Patcher",
                error=True,
            )
        else:
            print("Codex не найден")
        return 1
    body = (
        f"Найдено приложений Codex: {len(res['apps'])}\n"
        f"Ярлыков исправлено: {len(res['shortcuts_changed'])}, создано: {len(res['shortcuts_created'])}\n"
        f"Автозапуск исправлен: {len(res['run_changed'])}\n"
        f"Лаунчер: {res['launcher']}"
    )
    problems: list[str] = []
    if not res.get("switcher"):
        problems.append(
            "CodexAccountSwitcher.exe не найден.\n"
            "Положите CodexAccountSwitcher.exe в одну папку с CodexPatcher.exe (или на Рабочий стол) "
            "и запустите CodexPatcher.exe ещё раз."
        )
    elif not res.get("switcher_autostart"):
        problems.append(
            "Не удалось прописать CodexAccountSwitcher.exe в автозагрузку.\n"
            "Запустите CodexPatcher.exe ещё раз; если не поможет — добавьте CodexAccountSwitcher.exe в автозагрузку вручную."
        )
    if problems:
        text = "Почти готово\n\n" + body + "\n\n" + "\n\n".join(problems)
        log("patcher finished: not ready (" + " | ".join(problems)[:300] + ")")
        if not no_ui:
            _message_box(text, "Codex Patcher", error=True)
        else:
            print("не готово")
            for p in problems:
                print(p)
        return 1
    summary = (
        "готово\n\n"
        + body
        + f"\nСвитчер: {res['switcher']}\n\n"
        + "Если Codex уже открыт — закройте его и откройте заново."
    )
    log("patcher finished: готово")
    if not no_ui:
        _message_box(summary, "Codex Patcher", error=False)
    else:
        print("готово")
    return 0


if __name__ == "__main__":
    sys.exit(main())
