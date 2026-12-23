# Codex Account Switcher — Codex desktop install discovery (stdlib only)

# Language: Python 3.14, Windows 11
# Target: both Microsoft Store (OpenAI.Codex MSIX) and website-installed Codex builds.
# Used by app/codex_app.py and the standalone patcher/launcher, so keep this module
# free of third-party imports.

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

try:
    import winreg
except Exception:  # pragma: no cover - non-Windows import safety
    winreg = None  # type: ignore[assignment]

APP_EXE_NAMES = ("ChatGPT.exe", "Codex.exe")
APP_EXE_NAMES_LOWER = tuple(n.lower() for n in APP_EXE_NAMES)

_SKIP_DIR_NAMES = {
    ".git",
    ".vite",
    "__pycache__",
    "bin",
    "cache",
    "caches",
    "code cache",
    "crashpad",
    "data",
    "downloads",
    "gpucache",
    "locales",
    "logs",
    "node_modules",
    "packages",
    "resources",
    "runtimes",
    "temp",
    "tmp",
    "updater",
    "web",
}


def _is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _has_electron_resources(exe: Path) -> bool:
    res = exe.parent / "resources"
    try:
        if (res / "app.asar").exists() or (res / "app.asar.unpacked").exists() or (res / "app").is_dir():
            return True
    except OSError:
        return False
    return False


def find_exe(root: Path | None) -> Path | None:
    """Return the Electron executable under an app root, or None if root is not a Codex app.

    Supported layouts:
      <pkg>\\app\\ChatGPT.exe           (Microsoft Store package / electron out dir)
      <pkg>\\app\\Codex.exe
      <install>\\ChatGPT.exe             (standalone / Squirrel / NSIS install dir)
      <install>\\Codex.exe
    """
    if root is None:
        return None
    root = Path(root)
    candidates = [
        root / "app" / "ChatGPT.exe",
        root / "app" / "Codex.exe",
        root / "ChatGPT.exe",
        root / "Codex.exe",
    ]
    for exe in candidates:
        try:
            if exe.is_file() and _has_electron_resources(exe):
                return exe
        except OSError:
            continue
    return None


def root_from_exe(exe: str | os.PathLike[str] | None) -> Path | None:
    """Given a running/registered executable path, return its canonical Codex app root."""
    if not exe:
        return None
    try:
        p = Path(exe)
        if p.name.lower() not in APP_EXE_NAMES_LOWER:
            return None
        parent = p.parent
        candidates: list[Path] = []
        if parent.name.lower() == "app":
            candidates.append(parent.parent)
        candidates.append(parent)
        for cand in candidates:
            found = find_exe(cand)
            if found is not None:
                try:
                    if found.resolve() == p.resolve():
                        return cand
                except OSError:
                    if found == p:
                        return cand
    except Exception:
        return None
    return None


def _exe_from_command_line(cmd: str | None) -> Path | None:
    """Extract the executable path from a registry command string."""
    if not cmd:
        return None
    s = os.path.expandvars(str(cmd).strip())
    if not s:
        return None
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            return Path(s[1:end])
    # Unquoted command: cut at known switch markers or .exe boundary.
    m = re.match(r"(.+?\.exe)(?:\s|$)", s, re.IGNORECASE)
    if m:
        return Path(m.group(1).strip('"'))
    first = s.split(" ", 1)[0].strip('"')
    return Path(first) if first else None


def _candidate_from_path_string(raw: str | None, *, is_icon: bool = False) -> list[Path]:
    out: list[Path] = []
    if not raw:
        return out
    s = os.path.expandvars(str(raw).strip())
    if not s:
        return out
    if is_icon:
        # "C:\path\app.exe,0" or "C:\path\icon.ico"
        s = s.split(",", 1)[0].strip().strip('"')
    exe = _exe_from_command_line(s) if (" " in s or s.lower().endswith(".exe") or ".exe " in s.lower()) else Path(s.strip('"'))
    if exe is None:
        return out
    try:
        out.append(exe.parent)
        if exe.parent.name.lower() == "app":
            out.append(exe.parent.parent)
        if exe.suffix.lower() in (".exe", ".ico") and exe.parent.parent != exe.parent:
            # e.g. Squirrel Update.exe in <root> or NSIS unins000.exe in <root>.
            if exe.name.lower() not in APP_EXE_NAMES_LOWER:
                out.append(exe.parent)
    except Exception:
        pass
    return out


def _reg_value(key, name: str) -> str:
    if winreg is None:
        return ""
    try:
        val, _ = winreg.QueryValueEx(key, name)
        return str(val or "")
    except OSError:
        return ""


def _reg_default(key) -> str:
    if winreg is None:
        return ""
    try:
        val, _ = winreg.QueryValue(key, None)
        return str(val or "")
    except OSError:
        return ""


def appx_roots_from_registry() -> list[Path]:
    """Fast AppX package lookup without PowerShell (works for Store and sideloaded MSIX)."""
    out: list[Path] = []
    if winreg is None:
        return out
    paths = [
        (winreg.HKEY_CLASSES_ROOT, r"Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"),
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"),
    ]
    for hive, sub in paths:
        try:
            with winreg.OpenKey(hive, sub, 0, winreg.KEY_READ) as root:
                count = winreg.QueryInfoKey(root)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(root, i)
                        low = name.lower()
                        if not low.startswith("openai.codex"):
                            continue
                        with winreg.OpenKey(root, name, 0, winreg.KEY_READ) as subkey:
                            folder = _reg_value(subkey, "PackageRootFolder")
                            if folder:
                                out.append(Path(folder))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def uninstall_roots_from_registry() -> list[Path]:
    """Install roots advertised by uninstall entries (website/NSIS/Squirrel installers)."""
    out: list[Path] = []
    if winreg is None:
        return out
    base = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    hives = [
        (winreg.HKEY_CURRENT_USER, 0),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY if hasattr(winreg, "KEY_WOW64_64KEY") else 0),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY if hasattr(winreg, "KEY_WOW64_32KEY") else 0),
    ]
    seen_keys: set[tuple[int, str]] = set()
    for hive, view in hives:
        try:
            with winreg.OpenKey(hive, base, 0, winreg.KEY_READ | view) as root:
                count = winreg.QueryInfoKey(root)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(root, i)
                        if (hive, name) in seen_keys:
                            continue
                        seen_keys.add((hive, name))
                        with winreg.OpenKey(root, name, 0, winreg.KEY_READ) as subkey:
                            display = (_reg_value(subkey, "DisplayName") + " " + name).lower()
                            if "codex" not in display and "chatgpt" not in display:
                                continue
                            install = _reg_value(subkey, "InstallLocation")
                            icon = _reg_value(subkey, "DisplayIcon")
                            uninstall = _reg_value(subkey, "UninstallString")
                            if install:
                                out.append(Path(os.path.expandvars(install.strip().strip('"'))))
                            out.extend(_candidate_from_path_string(icon, is_icon=True))
                            out.extend(_candidate_from_path_string(uninstall))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def app_paths_from_registry() -> list[Path]:
    out: list[Path] = []
    if winreg is None:
        return out
    base = r"Software\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for name in ("ChatGPT.exe", "Codex.exe", "Codex App.exe", "OpenAI Codex.exe"):
            try:
                with winreg.OpenKey(hive, base + "\\" + name, 0, winreg.KEY_READ) as k:
                    exe = _exe_from_command_line(_reg_default(k))
                    if exe:
                        out.extend(_candidate_from_path_string(str(exe)))
            except OSError:
                continue
    return out


def known_install_bases() -> list[tuple[Path, int]]:
    """(base directory, max depth) pairs that can contain a Codex desktop install."""
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    roaming = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    pf = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
    pf86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
    L, A = Path(local), Path(roaming)
    P, P86 = Path(pf), Path(pf86)
    return [
        # Website / per-user installs (NSIS, Squirrel, electron-builder) and Store-like layouts.
        (L / "Programs" / "Codex", 3),
        (L / "Programs" / "OpenAI", 3),
        (L / "Programs", 3),
        (L / "OpenAI" / "Codex", 3),
        (L / "OpenAI", 3),
        (L / "Codex", 3),
        (L / "ChatGPT", 3),
        (L / "openai-codex", 3),
        (L / "OpenAI Codex", 3),
        (A / "Codex", 2),
        (P / "OpenAI" / "Codex", 3),
        (P / "OpenAI", 3),
        (P / "Codex", 3),
        (P / "ChatGPT", 3),
        (P / "OpenAI Codex", 2),
        (P86 / "OpenAI", 3),
        (P86 / "Codex", 3),
        (P86 / "ChatGPT", 3),
        # Broad shallow fallbacks for unusual installer folders.
        (L, 2),
        (P, 2),
        (P86, 2),
    ]


def _walk_for_app(base: Path, max_depth: int, out: list[Path], seen: set[str]) -> None:
    try:
        key = str(base.resolve()).lower()
    except OSError:
        key = str(base).lower()
    if key in seen or not _is_dir(base):
        return
    seen.add(key)
    found = find_exe(base)
    if found is not None:
        out.append(base)
        return
    if max_depth <= 0:
        return
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name.lower()
            if name in _SKIP_DIR_NAMES or name.startswith("."):
                continue
            _walk_for_app(Path(entry.path), max_depth - 1, out, seen)
        except OSError:
            continue


def discover_apps(extra_bases: list[tuple[Path, int]] | None = None) -> list[Path]:
    """Return all valid Codex desktop app roots found via registry and known install paths."""
    raw: list[Path] = []
    raw.extend(appx_roots_from_registry())
    raw.extend(uninstall_roots_from_registry())
    raw.extend(app_paths_from_registry())

    found: list[Path] = []
    seen: set[str] = set()

    def add(root: Path) -> None:
        try:
            key = str(root.resolve()).lower()
        except OSError:
            key = str(root).lower()
        if key in seen:
            return
        if find_exe(root) is not None:
            seen.add(key)
            found.append(root)

    for r in raw:
        try:
            add(r)
            # Installers sometimes point one level below/above the actual app root.
            add(r.parent)
        except Exception:
            continue

    walk_seen: set[str] = set()
    for base, depth in known_install_bases() + list(extra_bases or []):
        _walk_for_app(base, depth, found, walk_seen)

    def _rank(root: Path) -> int:
        low = str(root).lower()
        exe = find_exe(root)
        exe_low = exe.name.lower() if exe is not None else ""
        score = 0
        if "openai.codex" in low:
            score -= 4
        if "codex" in low or exe_low == "codex.exe":
            score -= 2
        if "chatgpt" in low and "codex" not in low:
            score += 2
        return score

    found.sort(key=_rank)
    return found


def find_installed_app(extra_bases: list[tuple[Path, int]] | None = None) -> Path | None:
    apps = discover_apps(extra_bases=extra_bases)
    return apps[0] if apps else None


if __name__ == "__main__":  # manual inspection helper
    for app in discover_apps():
        exe = find_exe(app)
        print(f"{app} -> {exe}")
    sys.exit(0)
