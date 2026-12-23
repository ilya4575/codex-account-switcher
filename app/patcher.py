# Codex Patcher — makes every Codex launch start with the switcher's CDP port.
# Also acts as the launcher invoked by patched shortcuts (--launch).

# Language: Python 3.14, Windows 11
# Target: Microsoft Store and website-installed Codex desktop builds.

from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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
      if ($tn -ne 'chatgpt.exe' -and $tn -ne 'codex.exe') {{ continue }}
      $p1 = Split-Path -Parent $t
      $p2 = Split-Path -Parent $p1
      $r1 = Join-Path $p1 'resources'
      $r2 = Join-Path $p2 'resources'
      $ok = (Test-Path -LiteralPath (Join-Path $r1 'app.asar')) -or (Test-Path -LiteralPath $r1) -or (Test-Path -LiteralPath (Join-Path $r2 'app.asar'))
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


def launch_codex(port: int | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Start Codex with the debug port on the active switcher port and route."""
    apps = find_codex_apps()
    if not apps:
        raise RuntimeError("Codex не найден (ни Store, ни установленная с сайта версия)")
    root = apps[0]
    exe = disc.find_exe(root)
    if exe is None:
        raise RuntimeError(f"Исполняемый файл Codex не найден в {root}")
    port = int(port or read_debug_port())
    upstream = read_upstream_proxy()
    args = [str(exe)] + build_launch_args(port, upstream)
    log(f"launcher: {'(dry-run) ' if dry_run else ''}{exe} {' '.join(args[1:])}")
    if dry_run:
        return {"ok": True, "exe": str(exe), "args": args, "port": port}
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        args,
        cwd=str(exe.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
        env=os.environ.copy(),
    )
    return {"ok": True, "exe": str(exe), "args": args, "port": port}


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
        if ($tn -eq 'chatgpt.exe' -or $tn -eq 'codex.exe') {{
          $p1 = Split-Path -Parent $t
          $p2 = Split-Path -Parent $p1
          $r1 = Join-Path $p1 'resources'
          $r2 = Join-Path $p2 'resources'
          if ((Test-Path -LiteralPath (Join-Path $r1 'app.asar')) -or (Test-Path -LiteralPath $r1) -or (Test-Path -LiteralPath (Join-Path $r2 'app.asar'))) {{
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
    # Squirrel / NSIS update trampoline living inside a known Codex install root.
    if name in ("update.exe", "codex.exe"):
        for r in roots_lower:
            if exe_s.startswith(r.rstrip("\\/") + os.sep):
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
    candidates = [
        home / "Desktop" / "CodexAccountSwitcher.exe",
        local / "CodexAccountSwitcher" / "CodexAccountSwitcher.exe",
        local / "Programs" / "CodexAccountSwitcher" / "CodexAccountSwitcher.exe",
        Path(sys.executable).resolve().parent / "CodexAccountSwitcher.exe",
    ]
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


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
                return cmd
            return ""
    except OSError as e:
        log(f"switcher autostart failed: {e}")
        return ""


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
    _save_saved_roots(apps, dry_run=dry_run)
    log(
        "patcher done: shortcuts_changed=%d created=%d run_changed=%d autostart=%s errors=%d"
        % (
            len(result["shortcuts_changed"]),
            len(result["shortcuts_created"]),
            len(result["run_changed"]),
            bool(result["switcher_autostart"]),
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
            launch_codex(dry_run=dry_run)
            return 0
        except Exception as e:
            log(f"launcher failed: {e}")
            if not no_ui:
                _message_box(
                    "Не удалось открыть Codex.\n" + str(e) + "\n\nЗапустите CodexPatcher.exe заново.",
                    "Codex Patcher",
                    error=True,
                )
            return 1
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
    summary = (
        f"готово\n\n"
        f"Найдено приложений Codex: {len(res['apps'])}\n"
        f"Ярлыков исправлено: {len(res['shortcuts_changed'])}, создано: {len(res['shortcuts_created'])}\n"
        f"Автозапуск исправлен: {len(res['run_changed'])}\n"
        f"Лаунчер: {res['launcher']}\n\n"
        "Если Codex уже открыт — закройте его и откройте заново."
    )
    log("patcher finished: готово")
    if not no_ui:
        _message_box(summary, "Codex Patcher", error=False)
    else:
        print("готово")
    return 0


if __name__ == "__main__":
    sys.exit(main())
