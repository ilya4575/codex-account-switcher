# Codex Account Switcher — in-app account login (no external browser).

# Language: Python 3.9+, file: app/inapp_login.py, target: Windows 11
# Spawns an isolated, borderless Chromium/Edge app-window (own profile, no tabs,
# no address bar) pointed at the OAuth authUrl, routes it through the netfix
# proxy, and drives it over CDP: autofills email/password/Google, and answers
# phone/OTP prompts from an SMS-activation provider. The app-server loopback
# (127.0.0.1:1455) still captures the tokens, so the rest of the pipeline is
# unchanged. The panel closes itself when the flow returns to localhost.

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import netfix
from .common import TMP_DIR, ensure_dirs, log, pick_free_port
from .codex_app import CDP, cdp_targets, pick_page
from .sms import SmsError, SmsProvider

AUTOFILL_JS_PATH = Path(__file__).resolve().parent / "login_autofill.js"

# Recent desktop Chrome UA: Google refuses real embedded webviews, so we present
# a normal Chrome and run a full Chromium rather than a WebView2 control.
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_BROWSER_CANDIDATES = [
    shutil.which("msedge.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    shutil.which("chrome.exe"),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def _find_browser() -> Optional[str]:
    for c in _BROWSER_CANDIDATES:
        if c and Path(c).exists():
            return c
    return None


class InAppLogin:
    """Owns one borderless login panel and the automation loop for it."""

    def __init__(
        self,
        credentials: dict[str, Any],
        sms: Optional[SmsProvider] = None,
        on_event: Optional[Callable[[str, Any], None]] = None,
    ):
        self.creds = credentials or {}
        self.sms = sms
        self.on_event = on_event or (lambda *a, **k: None)
        self.proc: Optional[subprocess.Popen] = None
        self.cdp: Optional[CDP] = None
        self.port: Optional[int] = None
        self.profile: Optional[Path] = None
        self.thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.done_event = threading.Event()
        self.reply_q: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self.input_q: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._activation: Optional[tuple[str, str]] = None  # (id, phone)
        self._code: Optional[str] = None
        self.frame_lock = threading.Lock()
        self._frame: Optional[dict[str, Any]] = None
        self.frame_seq = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self, auth_url: str) -> None:
        self.thread = threading.Thread(target=self._run, args=(auth_url,), daemon=True, name="inapp-login")
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        self.done_event.set()
        if self.cdp is not None:
            try:
                self.cdp.close()
            except Exception:
                pass
            self.cdp = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=2.0)

    # ------------------------------------------------------------------ GUI bridge
    def has_frame(self) -> bool:
        with self.frame_lock:
            return self._frame is not None

    def get_frame(self) -> dict[str, Any]:
        with self.frame_lock:
            f = self._frame
            if f is None:
                return {"seq": 0}
            return dict(f)

    def queue_input(self, item: dict[str, Any]) -> None:
        if isinstance(item, dict):
            self.input_q.put(item)

    def _dispatch_input(self, item: dict[str, Any]) -> None:
        if self.cdp is None:
            return
        t = item.get("t")
        if t == "text":
            text = str(item.get("text") or "")
            if text:
                self.cdp.call("Input.insertText", {"text": text}, timeout=5)
            return
        if t == "mouse":
            ev = str(item.get("ev") or "mouseMoved")
            params: dict[str, Any] = {
                "type": ev,
                "x": float(item.get("x") or 0),
                "y": float(item.get("y") or 0),
            }
            if ev == "mouseWheel":
                params["deltaX"] = 0
                params["deltaY"] = float(item.get("dy") or 0)
            else:
                params["button"] = str(item.get("button") or "none")
                params["buttons"] = int(item.get("buttons") or 0)
                params["clickCount"] = int(item.get("clicks") or 1)
            self.cdp.call("Input.dispatchMouseEvent", params, timeout=5)
            return
        if t == "key":
            ev = str(item.get("ev") or "rawKeyDown")
            vk = int(item.get("vk") or 0)
            params = {
                "type": ev,
                "key": str(item.get("key") or ""),
                "code": str(item.get("code") or ""),
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": int(item.get("mods") or 0),
            }
            self.cdp.call("Input.dispatchKeyEvent", params, timeout=5)

    def _cleanup(self) -> None:
        try:
            if self.cdp is not None:
                self.cdp.close()
        except Exception:
            pass
        self.cdp = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        if self.profile is not None:
            for _ in range(4):
                try:
                    shutil.rmtree(self.profile, ignore_errors=True)
                    if not self.profile.exists():
                        break
                except Exception:
                    pass
                time.sleep(0.15)

    # ------------------------------------------------------------------ main
    def _run(self, auth_url: str) -> None:
        try:
            self._launch(auth_url)
            self._loop()
        except Exception as e:
            log(f"inapp-login: {e}")
            self.on_event("error", str(e))
        finally:
            self._cleanup()

    def _launch(self, auth_url: str) -> None:
        browser = _find_browser()
        if not browser:
            raise RuntimeError("Chromium/Edge не найден — вход в приложении недоступен")
        ensure_dirs()
        self.profile = TMP_DIR / f"login-app-{int(time.time() * 1000)}-{os.getpid()}"
        self.profile.mkdir(parents=True, exist_ok=True)
        self.port = pick_free_port()
        try:
            proxy = netfix.browser_proxy_url(force=True)
        except Exception:
            proxy = ""
        args = [
            browser,
            "--headless=new",
            f"--app={auth_url}",
            f"--remote-debugging-port={self.port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.profile}",
            f"--user-agent={DESKTOP_UA}",
            "--disable-blink-features=AutomationControlled",
            "--disable-quic",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter",
            "--disable-gpu",
            "--hide-scrollbars",
            "--window-size=520,780",
        ]
        if proxy:
            args.append(f"--proxy-server={proxy}")
        env = os.environ.copy()
        netfix.apply_env(env)
        self.proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            env=env,
        )
        target = None
        for _ in range(100):
            if self.stop_event.is_set():
                raise RuntimeError("отменено")
            if self.proc.poll() is not None:
                raise RuntimeError("окно входа закрылось до подключения")
            target = pick_page(cdp_targets(self.port, timeout=0.5))
            if target:
                break
            time.sleep(0.1)
        if not target:
            raise RuntimeError("CDP окна входа не поднялся")
        self.cdp = CDP(target["webSocketDebuggerUrl"])
        self.cdp.call("Runtime.enable", timeout=6)
        self.cdp.call("Page.enable", timeout=6)
        try:
            self.cdp.call(
                "Page.startScreencast",
                {"format": "jpeg", "quality": 62, "maxWidth": 520, "maxHeight": 780, "everyNthFrame": 1},
                timeout=6,
            )
        except Exception as e:
            log(f"inapp-login: startScreencast failed: {e}")
        try:
            self.cdp.call("Runtime.addBinding", {"name": "__ddLoginSend"}, timeout=6)
        except Exception as e:
            log(f"inapp-login: addBinding failed: {e}")
        boot = "window.__ddCreds=" + json.dumps(
            {
                "email": self.creds.get("email") or "",
                "password": self.creds.get("password") or "",
                "mode": self.creds.get("mode") or "password",
                "google_email": self.creds.get("google_email") or "",
                "google_password": self.creds.get("google_password") or "",
            },
            ensure_ascii=False,
        ) + ";\n" + AUTOFILL_JS_PATH.read_text(encoding="utf-8")
        try:
            self.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": boot}, timeout=6)
        except Exception as e:
            log(f"inapp-login: addScript failed: {e}")
        start_url = str((target or {}).get("url") or "")
        if not start_url or start_url in ("about:blank", "chrome://newtab/", "edge://newtab/"):
            try:
                self.cdp.call("Page.navigate", {"url": auth_url}, timeout=6)
            except Exception as e:
                log(f"inapp-login: navigate failed: {e}")
        else:
            try:
                self.cdp.evaluate(boot, timeout=10)
            except Exception:
                pass
        self.on_event("opened", None)
        log(f"inapp-login: panel up on port {self.port}")

    def _loop(self) -> None:
        assert self.cdp is not None
        while not self.stop_event.is_set() and not self.done_event.is_set():
            try:
                events = self.cdp.drain(0.3)
            except Exception:
                break
            for ev in events:
                m = ev.get("method")
                if m == "Runtime.bindingCalled":
                    p = ev.get("params") or {}
                    if p.get("name") == "__ddLoginSend":
                        try:
                            self._handle(json.loads(p.get("payload") or "{}"))
                        except Exception as e:
                            log(f"inapp-login: handle error: {e}")
                elif m == "Page.screencastFrame":
                    p = ev.get("params") or {}
                    data = p.get("data") or ""
                    meta = p.get("metadata") or {}
                    if data:
                        with self.frame_lock:
                            self.frame_seq += 1
                            self._frame = {
                                "seq": self.frame_seq,
                                "data": data,
                                "w": int(meta.get("deviceWidth") or 0),
                                "h": int(meta.get("deviceHeight") or 0),
                                "ts": time.time(),
                            }
                    sid = p.get("sessionId")
                    if sid is not None and self.cdp is not None:
                        try:
                            self.cdp.call("Page.screencastFrameAck", {"sessionId": sid}, timeout=3)
                        except Exception:
                            pass
                elif m == "Page.frameNavigated":
                    frame = (ev.get("params") or {}).get("frame") or {}
                    url = str(frame.get("url") or "")
                    if ("127.0.0.1" in url or "localhost" in url) and "1455" in url:
                        self.on_event("completed", url)
                        self.done_event.set()
                        break
            # flush user input queued by the GUI bridge (same single ws, loop thread only)
            while not self.input_q.empty():
                try:
                    item = self.input_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._dispatch_input(item)
                except Exception as e:
                    log(f"inapp-login: input failed: {e}")
            # flush replies produced by worker threads (single-threaded ws use)
            while not self.reply_q.empty():
                try:
                    typ, val = self.reply_q.get_nowait()
                except queue.Empty:
                    break
                self._reply(typ, val)
            if self.proc is not None and self.proc.poll() is not None:
                break

    # ------------------------------------------------------------------ events
    def _handle(self, msg: dict[str, Any]) -> None:
        t = msg.get("type")
        if t == "need_phone":
            threading.Thread(target=self._fulfill_phone, daemon=True).start()
        elif t == "need_code":
            threading.Thread(target=self._fulfill_code, daemon=True).start()
        elif t == "captcha":
            self.on_event("captcha", None)
            log("inapp-login: captcha/anti-bot detected — manual step needed")
        elif t == "google_blocked":
            self.on_event("google_blocked", None)
            log("inapp-login: Google rejected the session — use password login")
        elif t in ("installed", "filled_email", "filled_password", "clicked_google",
                   "filled_google_email", "filled_google_password", "filled_phone", "filled_code"):
            self.on_event(t, None)
        else:
            self.on_event(t, msg)

    def _reply(self, typ: str, val: str) -> None:
        if self.cdp is None:
            return
        try:
            expr = "window.__ddLoginReply(" + json.dumps({"type": typ, "value": val}) + ")"
            self.cdp.evaluate(expr, timeout=6)
        except Exception as e:
            log(f"inapp-login: reply {typ} failed: {e}")

    def _fulfill_phone(self) -> None:
        if self.sms is None:
            self.reply_q.put(("manual", ""))
            self.on_event("phone_manual", None)
            return
        try:
            aid, phone = self.sms.get_number()
            self._activation = (aid, phone)
            self.reply_q.put(("phone", phone))
            self.on_event("phone_ready", phone)
            log(f"inapp-login: phone acquired {phone}")
        except SmsError as e:
            self.on_event("sms_error", str(e))
            log(f"inapp-login: sms buy failed: {e}")
            self.reply_q.put(("manual", ""))

    def _fulfill_code(self) -> None:
        if self.sms is None or self._activation is None:
            self.reply_q.put(("manual", ""))
            self.on_event("code_manual", None)
            return
        aid, _phone = self._activation
        try:
            code = self.sms.wait_code(aid)
            self._code = code
            self.reply_q.put(("code", code))
            self.on_event("code_ready", code)
            log("inapp-login: sms code received")
        except SmsError as e:
            self.on_event("sms_error", str(e))
            log(f"inapp-login: sms code failed: {e}")
            self.reply_q.put(("manual", ""))
        finally:
            try:
                self.sms.finish(aid)
            except Exception:
                pass
