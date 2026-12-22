# Codex Account Switcher — Windows tray icon, context menu and autostart (ctypes only, no extra deps)

# Language: Python 3.14, Windows 11
# Target: hidden top-level message window in its own thread (Shell_NotifyIconW + TrackPopupMenu)

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import sys
import threading
import time
import winreg
from pathlib import Path

from .common import APP_DIR, DATA_DIR, LOG_DIR, ROOT, log

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_STOP = WM_APP + 2
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_INFO, NIIF_WARNING, NIIF_ERROR = 0x1, 0x2, 0x3
NIIF_RESPECT_QUIET_TIME = 0x80

MF_STRING = 0x0
MF_POPUP = 0x10
MF_SEPARATOR = 0x800
MF_CHECKED = 0x8
MF_DISABLED = 0x2
MF_GRAYED = 0x1

TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002

LR_LOADFROMFILE = 0x10
IMAGE_ICON = 1
IDI_APPLICATION = 32512
SM_CXSMICON = 49
SM_CYSMICON = 50

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "CodexAccountSwitcher"

ID_ACCOUNT_BASE = 1000
ID_REFRESH = 101
ID_AUTO = 102
ID_OPEN_CODEX = 103
ID_RESET_PILL = 104
ID_OPEN_LOG = 105
ID_OPEN_DATA = 106
ID_STARTUP = 107
ID_EXIT = 108
ID_SHOW_WINDOW = 109
ID_PILL = 110
ID_PAUSE = 111


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


# --------------------------------------------------------------------------- Win32 prototypes

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    ctypes.c_void_p,
]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wintypes.HANDLE

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
shell32.ExtractIconExW.argtypes = [
    wintypes.LPCWSTR,
    ctypes.c_int,
    ctypes.POINTER(wintypes.HICON),
    ctypes.POINTER(wintypes.HICON),
    wintypes.UINT,
]
shell32.ExtractIconExW.restype = wintypes.UINT

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HANDLE


# --------------------------------------------------------------------------- autostart (HKCU Run)

def startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{ROOT / "run_switcher.py"}"'


def startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, RUN_NAME)
            return bool(val)
    except OSError:
        return False


def set_startup(enabled: bool) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as e:
        log(f"tray: startup toggle failed: {e}")
        return False


# --------------------------------------------------------------------------- icon

def _load_icon() -> int:
    ico = APP_DIR / "assets" / "icon.ico"
    if ico.exists():
        cx = user32.GetSystemMetrics(SM_CXSMICON) or 16
        cy = user32.GetSystemMetrics(SM_CYSMICON) or 16
        h = user32.LoadImageW(None, str(ico), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
        if h:
            return int(h)
    if getattr(sys, "frozen", False):
        try:
            large = wintypes.HICON()
            small = wintypes.HICON()
            if shell32.ExtractIconExW(sys.executable, 0, ctypes.byref(large), ctypes.byref(small), 1) > 0:
                val = small.value or large.value
                if val:
                    return int(val)
        except Exception:
            pass
    h = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
    return int(h) if h else 0


def _append(hmenu, flags: int, item, text: str | None) -> None:
    if flags & MF_SEPARATOR:
        user32.AppendMenuW(hmenu, flags, 0, None)
    elif flags & MF_POPUP:
        user32.AppendMenuW(hmenu, flags, int(item), text)
    else:
        user32.AppendMenuW(hmenu, flags, int(item), text)


# --------------------------------------------------------------------------- tray

class Tray:
    """Hidden message window in its own thread: tray icon, menu, tooltip, left-click action."""

    def __init__(self, manager):
        self.manager = manager
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hwnd = 0
        self._hicon = 0
        self._wndproc = None
        self._taskbar_created = 0
        self._lock = threading.Lock()
        self._tip = ""
        self._added = False
        self._last_left = 0.0
        self._last_notify_text = ""
        self._last_notify_ts = 0.0

    # ----- lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, WM_STOP, 0, 0)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)

    # ----- tooltip
    def set_tooltip(self, text: str) -> None:
        text = (text or "Codex Account Switcher")[:127]
        with self._lock:
            if text == self._tip:
                return
            self._tip = text
            hwnd = self._hwnd
            added = self._added
        if hwnd and added:
            self._modify_tip(text)

    # ----- notifications (Windows toast/balloon from the tray icon)
    def notify(self, text: str, level: str = "info", title: str = "Codex Account Switcher") -> bool:
        """Show a Windows notification. Safe to call from any thread; no-op without a tray icon."""
        text = (text or "").strip()
        if not text:
            return False
        now = time.time()
        with self._lock:
            if text == self._last_notify_text and now - self._last_notify_ts < 4.0:
                return False
            self._last_notify_text = text
            self._last_notify_ts = now
            added = self._added
            hwnd = self._hwnd
        if not added or not hwnd:
            return False
        flags = NIIF_ERROR if level == "error" else (NIIF_WARNING if level == "warn" else NIIF_INFO)
        try:
            nid = self._nid(NIF_INFO)
            nid.szInfo = text[:255]
            nid.szInfoTitle = title[:63]
            nid.dwInfoFlags = flags | NIIF_RESPECT_QUIET_TIME
            ok = shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
            if not ok:
                log(f"tray: notify failed: {ctypes.get_last_error()}")
            return bool(ok)
        except Exception as e:
            log(f"tray: notify error: {e}")
            return False

    # ----- thread
    def _run(self) -> None:
        class_name = "CodexAccountSwitcherTray"
        try:
            hinst = kernel32.GetModuleHandleW(None)
            self._hicon = _load_icon()
            self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
            self._wndproc = WNDPROC(self._handle)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            atom = user32.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                log(f"tray: RegisterClassExW failed: {ctypes.get_last_error()}")
                return
            hwnd = user32.CreateWindowExW(0, class_name, "Codex Account Switcher", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                log(f"tray: CreateWindowExW failed: {ctypes.get_last_error()}")
                return
            self._hwnd = int(hwnd)
            self._add_icon()
            self._ready.set()
            msg = wintypes.MSG()
            while True:
                r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as e:
            log(f"tray: thread crashed: {e}")
        finally:
            self._ready.set()
            self._remove_icon()
            try:
                user32.UnregisterClassW(class_name, kernel32.GetModuleHandleW(None))
            except Exception:
                pass

    def _nid(self, flags: int, tip: str = "") -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        if flags & NIF_MESSAGE:
            nid.uCallbackMessage = WM_TRAY
        if flags & NIF_ICON:
            nid.hIcon = self._hicon
        if flags & NIF_TIP:
            nid.szTip = tip[:127]
        return nid

    def _add_icon(self) -> None:
        with self._lock:
            tip = self._tip or "Codex Account Switcher"
        nid = self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP, tip)
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        if ok:
            self._added = True
        else:
            log(f"tray: Shell_NotifyIcon(NIM_ADD) failed: {ctypes.get_last_error()}")

    def _remove_icon(self) -> None:
        if self._added and self._hwnd:
            nid = self._nid(0)
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self._added = False

    def _modify_tip(self, tip: str) -> None:
        nid = self._nid(NIF_TIP, tip)
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    # ----- window proc
    def _handle(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                ev = int(lparam) & 0xFFFF
                if ev == WM_RBUTTONUP:
                    self._show_menu()
                elif ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    # Debounce: a double-click delivers two button-up events; act once.
                    t = time.time()
                    if t - self._last_left >= 0.35:
                        self._last_left = t
                        self._dispatch(self.manager.show_window)
                return 0
            if msg == self._taskbar_created and msg:
                self._added = False
                self._add_icon()
                return 0
            if msg == WM_STOP:
                self._remove_icon()
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception as e:
            log(f"tray: wndproc error: {e}")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ----- actions
    def _dispatch(self, fn, *args) -> None:
        def _runner() -> None:
            try:
                fn(*args)
            except Exception as e:
                log(f"tray: action failed: {e}")

        threading.Thread(target=_runner, daemon=True).start()

    def _open_path(self, path: Path, folder: Path) -> None:
        def _runner() -> None:
            try:
                target = path if path.exists() else folder
                os.startfile(str(target))
            except Exception as e:
                log(f"tray: open {target} failed: {e}")

        threading.Thread(target=_runner, daemon=True).start()

    def _show_menu(self) -> None:
        mgr = self.manager
        try:
            state = mgr.build_state()
        except Exception as e:
            log(f"tray: build_state failed: {e}")
            state = {"profiles": [], "auto_switch": False, "busy": None}
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        actions: dict[int, str] = {}
        cmd = 0
        try:
            profiles = state.get("profiles") or []
            active = next((p for p in profiles if p.get("active")), None)
            _append(hmenu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, "Codex Account Switcher")
            if active:
                status = f"Активен: {active.get('email') or active.get('id')}"
                if active.get("exhausted"):
                    status += " — лимит исчерпан"
                elif active.get("has_usage"):
                    status += f" — осталось {active.get('score', 0)}%"
            else:
                status = "Аккаунт не выбран"
            _append(hmenu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, status)
            _append(hmenu, MF_SEPARATOR, 0, None)
            _append(hmenu, MF_STRING, ID_SHOW_WINDOW, "Открыть окно")
            _append(
                hmenu,
                MF_STRING | (MF_CHECKED if getattr(mgr, "paused", False) else 0),
                ID_PAUSE,
                "Пауза (не трогать Codex)",
            )

            if profiles:
                sub = user32.CreatePopupMenu()
                if sub:
                    for i, p in enumerate(profiles):
                        label = str(p.get("email") or p.get("id") or "аккаунт")
                        extra = []
                        plan_label = p.get("plan_label")
                        if plan_label and plan_label != "—":
                            extra.append(str(plan_label))
                        if p.get("has_usage"):
                            extra.append(f"{p.get('score', 0)}%")
                        if p.get("exhausted"):
                            extra.append("лимит")
                        if extra:
                            label += "  [" + " · ".join(extra) + "]"
                        mid = ID_ACCOUNT_BASE + i
                        flags = MF_STRING | (MF_CHECKED if p.get("active") else 0)
                        _append(sub, flags, mid, label)
                        actions[mid] = str(p.get("id") or "")
                    _append(hmenu, MF_POPUP, sub, f"Переключить аккаунт ({len(profiles)})")

            _append(hmenu, MF_STRING, ID_REFRESH, "Обновить лимиты")
            _append(
                hmenu,
                MF_STRING | (MF_CHECKED if state.get("auto_switch") else 0),
                ID_AUTO,
                "Авто-переключение при лимите",
            )
            try:
                show_pill = bool(mgr.store.get_setting("show_pill", True))
            except Exception:
                show_pill = True
            _append(hmenu, MF_STRING | (MF_CHECKED if show_pill else 0), ID_PILL, "Плашка в Codex")
            _append(hmenu, MF_SEPARATOR, 0, None)
            _append(hmenu, MF_STRING, ID_OPEN_CODEX, "Открыть Codex")
            _append(hmenu, MF_STRING, ID_RESET_PILL, "Вернуть плашку на место")
            _append(hmenu, MF_STRING, ID_OPEN_LOG, "Открыть журнал")
            _append(hmenu, MF_STRING, ID_OPEN_DATA, "Папка данных")
            _append(hmenu, MF_STRING | (MF_CHECKED if startup_enabled() else 0), ID_STARTUP, "Запускать с Windows")
            _append(hmenu, MF_SEPARATOR, 0, None)
            _append(hmenu, MF_STRING, ID_EXIT, "Выход")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            hwnd = self._hwnd
            user32.SetForegroundWindow(hwnd)
            cmd = int(
                user32.TrackPopupMenu(
                    hmenu,
                    TPM_RETURNCMD | TPM_RIGHTBUTTON,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
            )
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(hmenu)
        if cmd:
            self._run_command(cmd, actions)

    def _run_command(self, cmd: int, actions: dict[int, str]) -> None:
        mgr = self.manager
        pid = actions.get(cmd)
        if pid is not None:
            if pid:
                self._dispatch(mgr.request_switch, pid, "manual")
        elif cmd == ID_REFRESH:
            self._dispatch(mgr.tray_refresh_usage)
        elif cmd == ID_AUTO:
            self._dispatch(mgr.set_auto_switch, not mgr.store.auto_switch)
        elif cmd == ID_SHOW_WINDOW:
            self._dispatch(mgr.show_window)
        elif cmd == ID_PAUSE:
            self._dispatch(mgr.set_paused, not bool(getattr(mgr, "paused", False)))
        elif cmd == ID_PILL:
            try:
                cur = bool(mgr.store.get_setting("show_pill", True))
            except Exception:
                cur = True
            self._dispatch(mgr.set_show_pill, not cur)
        elif cmd == ID_OPEN_CODEX:
            self._dispatch(mgr.open_codex)
        elif cmd == ID_RESET_PILL:
            self._dispatch(mgr.reset_pill_position)
        elif cmd == ID_OPEN_LOG:
            self._open_path(LOG_DIR / "manager.log", LOG_DIR)
        elif cmd == ID_OPEN_DATA:
            self._open_path(DATA_DIR, DATA_DIR)
        elif cmd == ID_STARTUP:
            self._dispatch(set_startup, not startup_enabled())
        elif cmd == ID_EXIT:
            self._dispatch(mgr.stop)
