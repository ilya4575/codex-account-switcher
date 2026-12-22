# Codex Account Switcher — desktop window (pywebview / WebView2) that fronts the manager daemon.

# Language: Python 3.14, Windows 11
# Target: native-feeling app window with the same look as the in-Codex panel; lives next to the tray icon.
#         Closing the window hides it to tray; "Выход" (window or tray) shuts the daemon down.

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from .common import APP_DIR, DATA_DIR, LOG_DIR, log
from .tray import set_startup, startup_enabled

GUI_HTML_PATH = APP_DIR / "gui.html"


def _open_in_shell(path: Path, fallback_dir: Path | None = None) -> None:
    def _runner() -> None:
        target = path if path.exists() else (fallback_dir or path)
        try:
            os.startfile(str(target))
        except Exception as e:
            log(f"gui: open {target} failed: {e}")

    threading.Thread(target=_runner, daemon=True, name="gui-open").start()


class GuiApi:
    """Methods exposed to the window JS as `window.pywebview.api.<name>(...)`."""

    def __init__(self, manager: Any, window: "AppWindow") -> None:
        self._mgr = manager
        self._win = window

    # ----- state
    def get_state(self) -> dict[str, Any]:
        try:
            st = self._mgr.gui_state()
            st.setdefault("settings", {})["startup"] = startup_enabled()
            return {"ok": True, "state": st}
        except Exception as e:
            log(f"gui: get_state failed: {e}")
            return {"ok": False, "error": str(e)[:200]}

    # ----- accounts
    def switch(self, pid: str) -> dict[str, Any]:
        self._mgr.request_switch(str(pid or ""), "manual")
        return {"ok": True}

    def add_account(self) -> dict[str, Any]:
        self._mgr.start_login()
        return {"ok": True}

    def add_account_inapp(
        self,
        email: str = "",
        password: str = "",
        mode: str = "password",
        google_email: str = "",
        google_password: str = "",
        phone: str = "",
        sms_provider: str = "manual",
        sms_api_key: str = "",
    ) -> dict[str, Any]:
        mode = "google" if str(mode).lower() == "google" else "password"
        if mode == "password" and not (email and password):
            return {"ok": False, "message": "Введите email и пароль"}
        if mode == "google" and not (google_email and google_password):
            return {"ok": False, "message": "Введите Google email и пароль"}
        creds = {
            "email": email,
            "password": password,
            "mode": mode,
            "google_email": google_email,
            "google_password": google_password,
            "phone": phone or "auto",
            "sms_provider": sms_provider or "manual",
            "sms_api_key": sms_api_key,
        }
        self._mgr.start_login(creds)
        return {"ok": True}

    def open_login_url(self) -> dict[str, Any]:
        ok = self._mgr.open_login_browser()
        return {"ok": bool(ok), "message": "" if ok else "Окно входа уже закрыто"}

    def cancel_login(self) -> dict[str, Any]:
        self._mgr.cancel_login()
        return {"ok": True}

    def use_browser_login(self) -> dict[str, Any]:
        ok = self._mgr.use_browser_login()
        return {"ok": bool(ok), "message": "" if ok else "Окно входа уже закрыто"}

    def login_frame(self) -> dict[str, Any]:
        frame = self._mgr.login_frame()
        if not frame or not frame.get("seq"):
            return {"ok": True, "seq": 0}
        frame["ok"] = True
        return frame

    def login_input(self, item: Any) -> dict[str, Any]:
        if isinstance(item, str):
            try:
                import json

                item = json.loads(item)
            except Exception:
                return {"ok": False}
        ok = self._mgr.login_input(item)
        return {"ok": bool(ok)}

    # ----- updates
    def check_updates(self) -> dict[str, Any]:
        return self._mgr.check_update()

    def install_update(self, asset_url: str = "", latest: str = "", asset_name: str = "") -> dict[str, Any]:
        return self._mgr.install_update(str(asset_url or ""), str(latest or ""), str(asset_name or ""))

    # ----- controls
    def refresh_usage(self) -> dict[str, Any]:
        self._mgr.tray_refresh_usage()
        return {"ok": True}

    def open_codex(self) -> dict[str, Any]:
        threading.Thread(target=self._mgr.open_codex, daemon=True, name="gui-open-codex").start()
        return {"ok": True}

    def reset_pill(self) -> dict[str, Any]:
        if self._mgr.cdp is None:
            return {"ok": False, "message": "Окно Codex не подключено"}
        self._mgr.reset_pill_position()
        return {"ok": True}

    # ----- settings
    def set_paused(self, value: bool) -> dict[str, Any]:
        self._mgr.set_paused(bool(value))
        return {"ok": True}

    def set_auto(self, value: bool) -> dict[str, Any]:
        self._mgr.set_auto_switch(bool(value))
        return {"ok": True}

    def set_show_pill(self, value: bool) -> dict[str, Any]:
        self._mgr.set_show_pill(bool(value))
        return {"ok": True}

    def set_upstream_proxy(self, value: str) -> dict[str, Any]:
        ok, message = self._mgr.set_upstream_proxy(str(value or ""))
        if ok:
            message = "Маршрут: " + message
        return {"ok": bool(ok), "message": message}

    def set_startup(self, value: bool) -> dict[str, Any]:
        ok = set_startup(bool(value))
        return {"ok": bool(ok), "value": startup_enabled(), "message": "" if ok else "Не удалось изменить автозагрузку"}

    def set_cdp_port(self, port: Any) -> dict[str, Any]:
        try:
            requested = int(port or 0)
        except Exception:
            return {"ok": False, "message": "Некорректный порт"}
        if requested and not (1024 <= requested <= 65535):
            return {"ok": False, "message": "Порт должен быть от 1024 до 65535"}
        threading.Thread(
            target=self._mgr.apply_cdp_port, args=(requested,), daemon=True, name="gui-port"
        ).start()
        return {"ok": True, "message": "Применяю порт…" if requested else "Включаю авто-выбор порта…"}

    # ----- files
    def open_log(self) -> dict[str, Any]:
        _open_in_shell(LOG_DIR / "manager.log", LOG_DIR)
        return {"ok": True}

    def open_data(self) -> dict[str, Any]:
        _open_in_shell(DATA_DIR, DATA_DIR)
        return {"ok": True}

    # ----- lifecycle
    def quit_app(self) -> dict[str, Any]:
        # Destroy the webview from a worker so the JS bridge call returns cleanly first.
        threading.Thread(target=self._mgr.quit_app, daemon=True, name="gui-quit").start()
        return {"ok": True}


class AppWindow:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.window: Any = None
        self._allow_close = False
        self._api = GuiApi(manager, self)

    def run(self) -> None:
        import webview

        if not GUI_HTML_PATH.exists():
            raise RuntimeError(f"GUI page missing: {GUI_HTML_PATH}")
        html = GUI_HTML_PATH.read_text(encoding="utf-8")
        self.window = webview.create_window(
            "Codex Account Switcher",
            html=html,
            js_api=self._api,
            width=480,
            height=780,
            min_size=(420, 600),
            resizable=True,
            background_color="#EEF2F9",
        )
        try:
            self.window.events.closing += self._on_closing
        except Exception as e:
            log(f"gui: closing hook failed: {e}")
        self.manager.gui = self
        self.manager.on_show_window = self.show
        self.manager.on_quit_gui = self.destroy
        log("gui: window starting")
        try:
            webview.start(debug=False)
        finally:
            self.manager.on_show_window = None
            self.manager.on_quit_gui = None
            self.manager.gui = None
            self.window = None
            log("gui: window loop exited")

    def _on_closing(self) -> bool:
        """X hides the window to tray; only destroy() (exit) really closes it."""
        if self._allow_close:
            return True
        win = self.window
        if win is not None:
            try:
                win.hide()
            except Exception as e:
                log(f"gui: hide failed: {e}")
                return True
        log("gui: window hidden to tray")
        return False

    def show(self) -> None:
        win = self.window
        if win is None:
            return
        try:
            win.show()
        except Exception as e:
            log(f"gui: show failed: {e}")
            return
        try:
            win.restore()
        except Exception:
            pass

    def destroy(self) -> None:
        self._allow_close = True
        win = self.window
        if win is None:
            return
        try:
            win.destroy()
        except Exception as e:
            log(f"gui: destroy failed: {e}")


def run_gui(manager: Any) -> None:
    import webview  # noqa: F401  (fail early when pywebview is missing)

    app = AppWindow(manager)
    app.run()
