# Codex Account Switcher — upstream ChatGPT usage, OAuth login and token refresh

# Language: Python 3.14, Windows 11
# Target: bundled codex.exe app-server over stdio + chatgpt.com/backend-api/wham/usage

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import webbrowser
import winreg
from pathlib import Path
from typing import Any, Callable

import requests

from .common import (
    AUTH_PATH,
    TMP_DIR,
    atomic_write_text,
    auth_identity,
    ensure_dirs,
    iso_now,
    is_chatgpt_auth,
    log,
    now,
    read_auth_file,
)
from .codex_app import app_server_exe, codex_cli_version
from . import netfix

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEFAULT_ISSUER = "https://auth.openai.com"
CLIENT_VERSION = "0.179.0"

_CLI_VERSION: str | None = None


def cli_version() -> str:
    """Probe the bundled codex.exe once, lazily.

    Doing this at import time used to block daemon startup for up to ~20 s
    (PowerShell package lookup + `codex.exe --version`).
    """
    global _CLI_VERSION
    if _CLI_VERSION is None:
        _CLI_VERSION = codex_cli_version(app_server_exe())
    return _CLI_VERSION

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class UpstreamError(RuntimeError):
    pass


class TokenExpired(UpstreamError):
    pass


class Unauthorized(UpstreamError):
    pass


class NetworkError(UpstreamError):
    """chatgpt.com could not be reached (timeout, DNS, dead proxy)."""


class AccessBlocked(UpstreamError):
    """Cloudflare / HTML 403 page: chatgpt.com refuses direct access from this network."""


class RegionBlocked(UpstreamError):
    """OpenAI rejects the egress country (unsupported_country_region_territory)."""


def _is_region_block_text(text: str) -> bool:
    low = (text or "").lower()
    return "unsupported_country_region_territory" in low or ("request_forbidden" in low and "country" in low)


# --------------------------------------------------------------------------- network


def system_proxy() -> dict[str, str] | None:
    """Read the Windows (WinINET) proxy. Needed because chatgpt.com may be unreachable directly."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(k, "ProxyServer")
            server = str(server or "").strip()
            if not server:
                return None
            if "=" in server:
                parts = {}
                for chunk in server.split(";"):
                    if "=" in chunk:
                        proto, addr = chunk.split("=", 1)
                        parts[proto.strip().lower()] = addr.strip()
                addr = parts.get("https") or parts.get("http") or next(iter(parts.values()), "")
            else:
                addr = server
            if not addr:
                return None
            if "://" not in addr:
                addr = "http://" + addr
            return {"http": addr, "https": addr}
    except Exception:
        return None
    return None


def _request_proxies() -> dict[str, str] | None:
    # VPN up: direct VPN proxy or no proxy (TUN), never netfix. No VPN: local DPI bypass.
    return netfix.requests_proxies()


def _proxies_arg(proxies: dict[str, str] | None) -> dict[str, str] | None:
    return proxies if proxies else None


# --------------------------------------------------------------------------- usage


def window_label(seconds: int) -> str:
    if seconds <= 0:
        return "лимит"
    if seconds == 18000:
        return "5 ч"
    if seconds == 604800:
        return "нед."
    if seconds == 2592000:
        return "30 дн."
    if seconds == 86400:
        return "сутки"
    if seconds % 86400 == 0:
        return f"{seconds // 86400} дн."
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч"
    return f"{max(1, seconds // 60)} мин"


def usage_to_limits(usage: dict[str, Any]) -> dict[str, Any]:
    rl = usage.get("rate_limit") if isinstance(usage.get("rate_limit"), dict) else {}
    windows: list[dict[str, Any]] = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if not isinstance(w, dict):
            continue
        try:
            secs = int(w.get("limit_window_seconds") or 0)
            used = float(w.get("used_percent") or 0)
        except Exception:
            continue
        if secs <= 0:
            continue
        used_pct = max(0, min(100, int(round(used))))
        remaining = max(0, 100 - used_pct) if used < 100 else 0
        windows.append(
            {
                "key": key,
                "seconds": secs,
                "label": window_label(secs),
                "used": used_pct,
                "remaining": int(remaining),
                "reset_at": w.get("reset_at"),
                "reset_after": w.get("reset_after_seconds"),
            }
        )
    limit_reached = bool(rl.get("limit_reached")) or usage.get("rate_limit_reached_type") is not None
    exhausted = limit_reached or any(w["remaining"] <= 0 for w in windows)
    if windows:
        score = min(w["remaining"] for w in windows)
    else:
        score = 0 if exhausted else 100
    if exhausted:
        score = 0
    return {
        "plan": str(usage.get("plan_type") or ""),
        "windows": windows,
        "limit_reached": bool(exhausted),
        "reached_type": usage.get("rate_limit_reached_type"),
        "score": int(score),
        "fetched_at": now(),
    }


def fetch_usage(
    auth: dict[str, Any],
    proxies: dict[str, str] | None = None,
    timeout: float = 20.0,
    attempts: int = 2,
) -> dict[str, Any]:
    tokens = auth.get("tokens") or {}
    access = tokens.get("access_token")
    account_id = tokens.get("account_id")
    ident = auth_identity(auth)
    if not access or not account_id:
        raise Unauthorized("в auth.json нет access_token/account_id")
    if ident.get("access_exp") and ident["access_exp"] < now() + 30:
        raise TokenExpired("access_token истёк")
    ver = cli_version()
    headers = {
        "Authorization": f"Bearer {access}",
        "chatgpt-account-id": str(account_id),
        "User-Agent": f"codex_cli_rs/{ver} (Windows 10.0.26300; x86_64) dumb (codex_cli_rs; {ver})",
        "originator": "codex_cli_rs",
        "Accept": "*/*",
    }
    proxies = _request_proxies() if proxies is None else proxies
    r = None
    last_exc: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            r = requests.get(USAGE_URL, headers=headers, proxies=_proxies_arg(proxies), timeout=timeout)
            break
        except requests.exceptions.RequestException as e:
            last_exc = e
            if i + 1 < max(1, attempts):
                time.sleep(0.8)
    if r is None:
        assert last_exc is not None
        raise NetworkError(f"сеть: {type(last_exc).__name__}: {str(last_exc)[:120]}") from last_exc
    if r.status_code != 200:
        body_head = (r.text or "")[:1500]
        if _is_region_block_text(body_head):
            raise RegionBlocked(
                "OpenAI не поддерживает регион выхода (unsupported_country_region_territory) — включите VPN/прокси"
            )
        if r.status_code == 401:
            raise Unauthorized("401 Unauthorized")
        if r.status_code == 403:
            ctype = (r.headers.get("content-type") or "").lower()
            low = body_head.lower()
            if "text/html" in ctype or "<html" in low or "cloudflare" in low:
                raise AccessBlocked("HTTP 403: chatgpt.com блокирует прямой доступ (Cloudflare) — нужен VPN/прокси")
            raise UpstreamError(f"HTTP 403: {body_head[:160].replace(chr(10), ' ')}")
        raise UpstreamError(f"HTTP {r.status_code}: {body_head[:100].replace(chr(10), ' ')}")
    try:
        data = r.json()
    except Exception as e:
        raise UpstreamError("ответ не JSON") from e
    if not isinstance(data, dict):
        raise UpstreamError("неожиданный ответ usage")
    return usage_to_limits(data)


# --------------------------------------------------------------------------- temp app-server


class AppServer:
    def __init__(self, home: Path, exe: Path | None = None):
        self.home = Path(home)
        self.exe = exe or app_server_exe()
        if not self.exe:
            raise UpstreamError("codex.exe не найден")
        self.q: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.notifications: list[dict[str, Any]] = []
        self.err: list[str] = []
        self.n = 0
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.home)
        env["RUST_LOG"] = "error"
        env.pop("CODEX_APP_SERVER_CHATGPT_BASE_URL", None)
        netfix.apply_env(env)
        self.p = subprocess.Popen(
            [str(self.exe), "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=_CREATE_NO_WINDOW,
        )
        self._t_out = threading.Thread(target=self._read_out, daemon=True)
        self._t_err = threading.Thread(target=self._read_err, daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _read_out(self) -> None:
        try:
            for line in self.p.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line)
                except Exception:
                    continue
                if isinstance(m, dict):
                    self.q.put(m)
        except Exception:
            pass

    def _read_err(self) -> None:
        try:
            for line in self.p.stderr:
                self.err.append(line.rstrip())
                if len(self.err) > 80:
                    del self.err[:40]
        except Exception:
            pass

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
        self.n += 1
        mid = self.n
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self.p.stdin.write(json.dumps(msg) + "\n")
            self.p.stdin.flush()
        except Exception as e:
            raise UpstreamError(f"app-server stdin: {e}") from e
        end = time.time() + timeout
        while time.time() < end:
            try:
                m = self.q.get(timeout=min(0.25, max(0.02, end - time.time())))
            except queue.Empty:
                if self.p.poll() is not None and self.q.empty():
                    break
                continue
            if m.get("id") == mid:
                return m
            self.notifications.append(m)
        raise UpstreamError(f"таймаут app-server {method}; stderr: {' | '.join(self.err[-3:])[:300]}")

    def initialize(self) -> None:
        r = self.send(
            "initialize",
            {"clientInfo": {"name": "codex-account-switcher", "version": "1.0"}, "capabilities": {"experimentalApi": True}},
            timeout=15,
        )
        if "error" in r:
            raise UpstreamError(f"initialize: {r['error']}")

    def wait_notification(
        self,
        method: str,
        timeout: float,
        cancel_event: threading.Event | None = None,
        on_tick: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        end = time.time() + timeout
        # Already queued while a previous send() waited?
        for i, m in enumerate(self.notifications):
            if m.get("method") == method:
                return self.notifications.pop(i)
        while time.time() < end:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if on_tick:
                try:
                    on_tick()
                except Exception:
                    pass
            try:
                m = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if m.get("method") == method:
                return m
            self.notifications.append(m)
        return None

    def close(self) -> None:
        try:
            if self.p.stdin:
                self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.terminate()
            self.p.wait(timeout=3)
        except Exception:
            try:
                self.p.kill()
            except Exception:
                pass


def _make_temp_home(prefix: str) -> Path:
    ensure_dirs()
    home = TMP_DIR / f"{prefix}-{int(time.time() * 1000)}-{os.getpid()}"
    if home.exists():
        shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True, exist_ok=True)
    return home


def _rmtree_retry(path: Path, attempts: int = 4) -> None:
    for _ in range(attempts):
        try:
            shutil.rmtree(path)
            if not path.exists():
                return
        except Exception:
            pass
        time.sleep(0.15)


# --------------------------------------------------------------------------- OAuth login (browser)


class ChatGptLogin:
    """Runs an isolated app-server that owns the OAuth loopback callback on 127.0.0.1:1455."""

    def __init__(self, opener: Callable[[str], Any] | None = None):
        self.home: Path | None = None
        self.server: AppServer | None = None
        self.login_id: str | None = None
        self.auth_url: str | None = None
        self.opener = opener or netfix.open_login_browser
        self._lock = threading.Lock()

    def start(self) -> str:
        # self._lock is a plain Lock (not reentrant). Never call close() while holding it:
        # that wedged the login thread (and the whole manager) on a failed login/start.
        with self._lock:
            if self.server is not None:
                raise UpstreamError("вход уже запущен")
        home = _make_temp_home("login")
        server: AppServer | None = None
        try:
            server = AppServer(home)
            server.initialize()
            r = server.send(
                "account/login/start",
                {
                    "type": "chatgpt",
                    "codexStreamlinedLogin": True,
                    "useHostedLoginSuccessPage": True,
                    "appBrand": "codex",
                },
                timeout=20,
            )
            if "error" in r:
                raise UpstreamError(f"login/start: {json.dumps(r['error'], ensure_ascii=False)[:300]}")
            res = r.get("result") or {}
            login_id = res.get("loginId")
            auth_url = res.get("authUrl")
            if not login_id or not auth_url:
                raise UpstreamError("login/start не вернул authUrl")
        except BaseException:
            if server is not None:
                try:
                    server.close()
                except Exception:
                    pass
            _rmtree_retry(home)
            raise
        with self._lock:
            self.home = home
            self.server = server
            self.login_id = login_id
            self.auth_url = auth_url
        return auth_url

    def open_browser(self) -> bool:
        if not self.auth_url:
            return False
        try:
            res = self.opener(self.auth_url)
        except Exception as e:
            log(f"login: could not open browser: {e}")
            return False
        return res is not False

    def wait(self, timeout: float = 300.0, cancel_event: threading.Event | None = None) -> dict[str, Any] | None:
        """Returns the captured auth.json on success, None when cancelled, raises on failure/timeout."""
        srv = self.server
        if srv is None:
            raise UpstreamError("вход не запущен")
        note = srv.wait_notification("account/login/completed", timeout=timeout, cancel_event=cancel_event)
        if note is None:
            if cancel_event is not None and cancel_event.is_set():
                self.cancel()
                return None
            self.cancel()
            raise UpstreamError("время ожидания входа истекло (5 мин)")
        params = note.get("params") or {}
        if not params.get("success"):
            err = params.get("error") or "вход не удался"
            raise UpstreamError(str(err))
        # The auth file is written before/around the completion notification; allow a short flush window.
        auth = None
        for _ in range(25):
            if self.home:
                auth = read_auth_file(self.home / "auth.json")
                if auth:
                    break
            time.sleep(0.1)
        if not auth:
            raise UpstreamError("вход завершён, но auth.json не найден")
        return auth

    def cancel(self) -> None:
        srv = self.server
        if srv is not None and self.login_id:
            try:
                srv.send("account/login/cancel", {"loginId": self.login_id}, timeout=5)
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            srv, home = self.server, self.home
            self.server = None
            self.home = None
        if srv is not None:
            srv.close()
        if home is not None:
            _rmtree_retry(home)


# --------------------------------------------------------------------------- token refresh


def _refresh_via_http(auth: dict[str, Any], timeout: float = 25.0) -> dict[str, Any]:
    tokens = auth.get("tokens") or {}
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise UpstreamError("нет refresh_token")
    prov = tokens.get("oauth_provenance") if isinstance(tokens.get("oauth_provenance"), dict) else {}
    issuer = str(prov.get("issuer") or DEFAULT_ISSUER).rstrip("/")
    client_id = str(prov.get("client_id") or DEFAULT_CLIENT_ID)
    url = issuer + "/oauth/token"
    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
        "scope": "openid profile email",
    }
    try:
        r = requests.post(url, data=data, timeout=timeout, proxies=_proxies_arg(_request_proxies()))
    except Exception as e:
        raise UpstreamError(f"сеть refresh: {type(e).__name__}: {str(e)[:120]}") from e
    if r.status_code != 200:
        body = (r.text or "")[:300]
        if _is_region_block_text(body):
            raise RegionBlocked(
                "refresh: OpenAI не поддерживает регион выхода (unsupported_country_region_territory) — включите VPN/прокси"
            )
        raise UpstreamError(f"refresh HTTP {r.status_code}: {body[:160].replace(chr(10), ' ')}")
    try:
        body = r.json()
    except Exception as e:
        raise UpstreamError("refresh: ответ не JSON") from e
    access = body.get("access_token")
    if not access:
        raise UpstreamError("refresh: нет access_token в ответе")
    new_auth = json.loads(json.dumps(auth))
    nt = new_auth.setdefault("tokens", {})
    nt["access_token"] = access
    if body.get("refresh_token"):
        nt["refresh_token"] = body["refresh_token"]
    if body.get("id_token"):
        nt["id_token"] = body["id_token"]
    new_auth["last_refresh"] = iso_now()
    return new_auth


def _refresh_via_app_server(auth: dict[str, Any], exe: Path | None = None) -> dict[str, Any]:
    home = _make_temp_home("refresh")
    before = json.dumps(auth.get("tokens", {}), sort_keys=True)
    try:
        atomic_write_text(home / "auth.json", json.dumps(auth, ensure_ascii=False))
        srv = AppServer(home, exe=exe)
        try:
            srv.initialize()
            try:
                srv.send("account/read", {}, timeout=25)
            except Exception:
                pass
            try:
                srv.send("account/rateLimits/read", {}, timeout=20)
            except Exception:
                pass
            time.sleep(0.4)
        finally:
            srv.close()
        updated = read_auth_file(home / "auth.json")
        if not updated:
            raise UpstreamError("app-server не записал auth.json")
        if json.dumps(updated.get("tokens", {}), sort_keys=True) == before:
            raise UpstreamError("app-server не обновил токены")
        return updated
    finally:
        _rmtree_retry(home)


def refresh_auth(auth: dict[str, Any], exe: Path | None = None) -> dict[str, Any]:
    """Refresh an inactive profile's tokens. Direct OAuth refresh first; app-server as fallback."""
    errors = []
    try:
        new_auth = _refresh_via_http(auth)
        if is_chatgpt_auth(new_auth):
            return new_auth
    except Exception as e:
        errors.append(f"http: {e}")
        log(f"refresh: direct OAuth failed: {e}")
    try:
        new_auth = _refresh_via_app_server(auth, exe=exe)
        if is_chatgpt_auth(new_auth):
            return new_auth
    except Exception as e:
        errors.append(f"app-server: {e}")
        log(f"refresh: app-server failed: {e}")
    raise UpstreamError("; ".join(errors)[:400])


# --------------------------------------------------------------------------- full usage check for a profile


def check_profile_usage(
    profile_id: str,
    store: Any,
    stale_after: float | None = None,
    force_refresh: bool = False,
    allow_refresh: bool = True,
) -> dict[str, Any]:
    """Fetch usage for one profile, refreshing tokens and persisting updated auth on success.

    allow_refresh=False is used for the active profile: the running Codex app owns that refresh
    token, and the manager only syncs the app's refreshed auth.json back into the store.
    """
    auth = store.get_auth(profile_id)
    if not auth:
        raise UpstreamError("не удалось расшифровать auth профиля")
    ident = auth_identity(auth)
    need_refresh = force_refresh or (ident.get("access_exp") and ident["access_exp"] < now() + 60)
    if need_refresh:
        if not allow_refresh:
            raise TokenExpired("access_token истёк; Codex обновит его при следующем сообщении")
        auth = refresh_auth(auth)
        store.upsert_auth(auth, source="refresh")
    try:
        limits = fetch_usage(auth)
    except (TokenExpired, Unauthorized):
        # Token rejected despite local expiry looking fine: refresh once and retry.
        if not allow_refresh:
            raise TokenExpired("сессия активного аккаунта истекла; отправьте сообщение в Codex для обновления")
        auth = refresh_auth(auth)
        store.upsert_auth(auth, source="refresh")
        limits = fetch_usage(auth)
    return limits
