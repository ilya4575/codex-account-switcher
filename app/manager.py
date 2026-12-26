# Codex Account Switcher — manager daemon

# Language: Python 3.14, Windows 11
# Target: keeps Codex desktop under CDP control, injects the bottom-right account panel,
#         swaps auth.json per account, tracks 5h/weekly limits and auto-switches on exhaustion.

from __future__ import annotations

import json
import msvcrt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import psutil
import requests

from . import dpapi, netfix
from .codex_app import (
    CDP,
    app_processes,
    app_server_processes,
    app_window_visible,
    cdp_targets,
    find_app,
    focus_app_window,
    json_for_js,
    launch_app,
    pick_page,
    stop_app,
)
from .common import (
    ACTIVE_USAGE_INTERVAL,
    APP_DIR,
    APP_VERSION,
    AUTH_PATH,
    BACKUP_DIR,
    CODEX_HOME,
    DATA_DIR,
    DEBUG_PORT,
    INSTANCE_LOCK,
    MAX_ACCOUNTS,
    OTHER_USAGE_INTERVAL,
    REPO_SLUG,
    ROOT,
    TMP_DIR,
    USAGE_WORKERS,
    atomic_write_bytes,
    atomic_write_text,
    auth_identity,
    ensure_dirs,
    is_chatgpt_auth,
    log,
    now,
    pick_free_port,
    port_is_free,
    profile_id_for,
    read_auth_file,
    rotate_log_if_large,
)
from .inapp_login import InAppLogin
from .sms import SmsError, make_provider
from .store import ProfileStore
from .upstream import (
    AccessBlocked,
    ChatGptLogin,
    NetworkError,
    RegionBlocked,
    TokenExpired,
    Unauthorized,
    UpstreamError,
    check_profile_usage,
)

UI_JS_PATH = APP_DIR / "switcher_ui.js"
SHOW_WINDOW_FLAG = DATA_DIR / "show_window.flag"
RUNTIME_FILE = DATA_DIR / "runtime.json"
ACTIVE_TURNS_DB = CODEX_HOME / "sqlite" / "codex.db"
MAX_RELAUNCH_ATTEMPTS = 2

# ---- auto-continue page scripts (run in the Codex renderer via CDP) -----------------
# Sidebar rows carry data-app-action-sidebar-thread-id="local:<uuid>"; the selected
# (open) row also carries data-app-action-sidebar-thread-selected="true".
# The composer is [data-codex-composer="true"]; its root is the closest
# [data-composer-layout][data-composer-overflow] and the last button in it is Send
# ("Отправить" once text is inserted, "Остановить" while a turn is streaming).
_JS_CAPTURE_SELECTED = r"""
(function(){
  try {
    var norm = function(s){ s = String(s || ''); var i = s.lastIndexOf(':'); return i >= 0 ? s.slice(i + 1) : s; };
    var rows = Array.prototype.slice.call(document.querySelectorAll('[data-app-action-sidebar-thread-id]'));
    var sel = rows.find(function(r){ return r.getAttribute('data-app-action-sidebar-thread-selected') === 'true' || r.getAttribute('aria-current') === 'page'; });
    return JSON.stringify({ selected: sel ? norm(sel.getAttribute('data-app-action-sidebar-thread-id')) : null, rows: rows.length });
  } catch (e) { return JSON.stringify({ selected: null, error: String(e) }); }
})()
"""

_JS_UI_PROBE = r"""
(function(){
  try {
    var norm = function(s){ s = String(s || ''); var i = s.lastIndexOf(':'); return i >= 0 ? s.slice(i + 1) : s; };
    var rows = Array.prototype.slice.call(document.querySelectorAll('[data-app-action-sidebar-thread-id]'));
    var ids = rows.map(function(r){ return norm(r.getAttribute('data-app-action-sidebar-thread-id')); });
    var sel = rows.find(function(r){ return r.getAttribute('data-app-action-sidebar-thread-selected') === 'true' || r.getAttribute('aria-current') === 'page'; });
    var pms = Array.prototype.slice.call(document.querySelectorAll('[data-codex-composer="true"]'));
    var pm = pms.find(function(p){ var r = p.getBoundingClientRect(); return r.width > 0 && r.height > 0; }) || null;
    var root = pm ? pm.closest('[data-composer-layout][data-composer-overflow]') : null;
    var btns = root ? Array.prototype.slice.call(root.querySelectorAll('button')) : [];
    var btn = btns.length ? btns[btns.length - 1] : null;
    var pmText = pm ? String(pm.innerText || pm.textContent || '').trim() : '';
    return JSON.stringify({
      rows: rows.length,
      row_ids: ids,
      selected: sel ? norm(sel.getAttribute('data-app-action-sidebar-thread-id')) : null,
      composer: !!pm,
      composer_text: pmText.slice(0, 80),
      button: btn ? (btn.getAttribute('aria-label') || '') : '',
      button_disabled: btn ? (btn.getAttribute('aria-disabled') === 'true' || btn.disabled === true) : true
    });
  } catch (e) { return JSON.stringify({ error: String(e) }); }
})()
"""

_JS_CLICK_ROW = r"""
(function(){
  try {
    var TARGET = __TARGET__;
    var norm = function(s){ s = String(s || ''); var i = s.lastIndexOf(':'); return i >= 0 ? s.slice(i + 1) : s; };
    var rows = Array.prototype.slice.call(document.querySelectorAll('[data-app-action-sidebar-thread-id]'));
    var row = rows.find(function(r){ return norm(r.getAttribute('data-app-action-sidebar-thread-id')) === TARGET; });
    if (!row) return JSON.stringify({ ok: false, state: 'row_missing' });
    row.click();
    return JSON.stringify({ ok: true });
  } catch (e) { return JSON.stringify({ ok: false, state: 'js_error', error: String(e) }); }
})()
"""

_JS_SEND_CONTINUE = r"""
(async function(){
  try {
    var TARGET = __TARGET__, TEXT = __TEXT__;
    var wait = function(ms){ return new Promise(function(r){ setTimeout(r, ms); }); };
    var norm = function(s){ s = String(s || ''); var i = s.lastIndexOf(':'); return i >= 0 ? s.slice(i + 1) : s; };
    var rows = Array.prototype.slice.call(document.querySelectorAll('[data-app-action-sidebar-thread-id]'));
    var sel = rows.find(function(r){ return r.getAttribute('data-app-action-sidebar-thread-selected') === 'true' || r.getAttribute('aria-current') === 'page'; });
    var selId = sel ? norm(sel.getAttribute('data-app-action-sidebar-thread-id')) : null;
    if (selId !== TARGET) return JSON.stringify({ ok: false, state: 'not_selected', selected: selId });
    var visiblePm = function(){
      var pms = Array.prototype.slice.call(document.querySelectorAll('[data-codex-composer="true"]'));
      return pms.find(function(p){ var r = p.getBoundingClientRect(); return r.width > 0 && r.height > 0; }) || null;
    };
    var pm = visiblePm();
    if (!pm) return JSON.stringify({ ok: false, state: 'no_composer' });
    var root = pm.closest('[data-composer-layout][data-composer-overflow]');
    var btns = root ? Array.prototype.slice.call(root.querySelectorAll('button')) : [];
    var btn = btns.length ? btns[btns.length - 1] : null;
    if (!btn) return JSON.stringify({ ok: false, state: 'no_send_button' });
    var cur = String(pm.innerText || pm.textContent || '').trim();
    if (cur) return JSON.stringify({ ok: false, state: 'composer_busy', text: cur.slice(0, 60) });
    var label = btn.getAttribute('aria-label') || '';
    if (label === 'Остановить' || label.toLowerCase() === 'stop') return JSON.stringify({ ok: false, state: 'streaming', label: label });
    pm.focus();
    var inserted = false;
    try { inserted = document.execCommand('insertText', false, TEXT); } catch (e) {}
    await wait(180);
    var textNow = String(pm.innerText || pm.textContent || '').trim();
    if (!textNow || textNow.indexOf(TEXT) < 0) return JSON.stringify({ ok: false, state: 'insert_failed', inserted: inserted, text: textNow.slice(0, 60) });
    btns = root ? Array.prototype.slice.call(root.querySelectorAll('button')) : btns;
    btn = btns.length ? btns[btns.length - 1] : btn;
    label = btn ? (btn.getAttribute('aria-label') || '') : '';
    var disabled = !btn || btn.getAttribute('aria-disabled') === 'true' || btn.disabled === true;
    var low = label.toLowerCase();
    if (disabled || label === 'Остановить' || low === 'stop' || label === 'Возобновить' || low === 'resume') {
      return JSON.stringify({ ok: false, state: 'send_disabled', label: label, disabled: disabled });
    }
    btn.click();
    await wait(350);
    var pm2 = visiblePm();
    var left = pm2 ? String(pm2.innerText || pm2.textContent || '').trim() : '';
    return JSON.stringify({ ok: true, state: 'clicked', cleared: !left, after: left.slice(0, 60) });
  } catch (e) { return JSON.stringify({ ok: false, state: 'js_error', error: String(e) }); }
})()
"""

_STOP_BUTTON_LABELS = ("остановить", "stop")


def _plan_label(plan: str) -> str:
    p = (plan or "").strip()
    if not p:
        return "—"
    known = {
        "free": "Free",
        "plus": "Plus",
        "pro": "Pro",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
        "go": "Go",
    }
    low = p.lower()
    return known.get(low, low[:1].upper() + low[1:])


def _version_key(v: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in re.split(r"[^0-9]+", str(v or "")):
        if chunk:
            try:
                parts.append(int(chunk))
            except ValueError:
                parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def _short_error(e: Exception) -> str:
    if isinstance(e, TokenExpired):
        return "токен истёк"
    if isinstance(e, Unauthorized):
        return "сессия недействительна (401)"
    if isinstance(e, RegionBlocked):
        return "OpenAI не поддерживает регион выхода — включите VPN/прокси"
    if isinstance(e, AccessBlocked):
        return "нет доступа к chatgpt.com (Cloudflare 403) — включите VPN/прокси"
    if isinstance(e, NetworkError):
        return "нет связи с chatgpt.com"
    if isinstance(e, requests.exceptions.Timeout):
        return "таймаут сети"
    if isinstance(e, requests.exceptions.ConnectionError):
        return "нет соединения"
    s = str(e)
    if "<" in s and ">" in s:
        s = re.sub(r"<[^>]*>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    low = s.lower()
    if "unsupported_country_region_territory" in low or ("request_forbidden" in low and "country" in low):
        return "OpenAI не поддерживает регион выхода — включите VPN/прокси"
    if "HTTP 403" in s:
        return "нет доступа к chatgpt.com (HTTP 403) — включите VPN/прокси"
    return (s or type(e).__name__)[:150]


# ============================================================================ usage monitor


class UsageMonitor(threading.Thread):
    def __init__(self, manager: "Manager"):
        super().__init__(daemon=True, name="usage-monitor")
        self.manager = manager
        self.store = manager.store
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.force_all = False
        self.force_ids: set[str] = set()
        self.last_attempt: dict[str, float] = {}
        self.pool = ThreadPoolExecutor(max_workers=USAGE_WORKERS, thread_name_prefix="usage")
        self.last_confirmed_usage: dict[str, Any] = {}
        self.fail_streak: dict[str, int] = {}
        self.net_down = False
        self.net_error_text = ""
        self._last_net_log = 0.0

    def _interval_for(self, pid: str, active: str | None) -> float:
        base = ACTIVE_USAGE_INTERVAL if pid == active else OTHER_USAGE_INTERVAL
        streak = self.fail_streak.get(pid, 0)
        if not streak:
            return float(base)
        # Back off on repeated failures (e.g. VPN/proxy is off) instead of hammering every 10 s.
        cap = 60.0 if pid == active else 300.0
        floor = 20.0 if pid == active else 60.0
        return min(max(base * (2 if streak == 1 else 6), floor), cap)

    def force_all_now(self) -> None:
        with self.lock:
            self.force_all = True
        self.wake.set()

    def force(self, pid: str) -> None:
        with self.lock:
            self.force_ids.add(pid)
        self.wake.set()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake.set()
        try:
            self.pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _check(self, pid: str, allow_refresh: bool) -> tuple[str, str, Any, str]:
        try:
            limits = check_profile_usage(pid, self.store, allow_refresh=allow_refresh)
            self.store.update_usage(pid, limits, None)
            return ("ok", pid, limits, "")
        except Exception as e:
            msg = _short_error(e)
            low = str(e).lower()
            if isinstance(e, RegionBlocked) or "unsupported_country_region_territory" in low:
                kind = "region"
            elif isinstance(e, AccessBlocked):
                kind = "blocked"
            elif isinstance(e, (NetworkError, requests.exceptions.RequestException)):
                kind = "network"
            else:
                kind = ""
            self.store.update_usage(pid, None, msg)
            return ("err", pid, msg, kind)

    def run(self) -> None:
        time.sleep(1.0)
        while not self.stop_event.is_set():
            try:
                if self.manager.cdp is None or self.manager.busy and self.manager.busy.get("kind") == "switch":
                    self.wake.wait(0.4)
                    self.wake.clear()
                    continue
                self.manager.sync_active_auth()
                active = self.store.active_id
                profiles = self.store.profiles()
                ids = {p["id"] for p in profiles}
                with self.lock:
                    self.force_ids &= ids
                    force_all = self.force_all
                    self.force_all = False
                    forced = set(self.force_ids)
                    self.force_ids.clear()
                t = time.time()
                # Drop timestamps/streaks for removed profiles so ids can be reused cleanly.
                for pid in list(self.last_attempt):
                    if pid not in ids:
                        self.last_attempt.pop(pid, None)
                        self.fail_streak.pop(pid, None)
                due: list[str] = []
                for p in profiles:
                    pid = p["id"]
                    last = self.last_attempt.get(pid, 0.0)
                    interval = self._interval_for(pid, active)
                    if force_all or pid in forced or last == 0.0 or (t - last) >= interval:
                        due.append(pid)
                if not due:
                    self.wake.wait(0.5)
                    self.wake.clear()
                    continue
                due.sort(key=lambda x: 0 if x == active else 1)
                futs = {}
                for pid in due:
                    self.last_attempt[pid] = t
                    futs[self.pool.submit(self._check, pid, pid != active)] = pid
                errors = 0
                connectivity_errors = 0
                region_errors = 0
                any_ok = False
                for fut in as_completed(futs):
                    pid = futs[fut]
                    try:
                        status, _, payload, kind = fut.result()
                        if status == "err":
                            errors += 1
                            if kind:
                                connectivity_errors += 1
                            if kind == "region":
                                region_errors += 1
                            streak = self.fail_streak.get(pid, 0) + 1
                            self.fail_streak[pid] = streak
                            if streak == 1 or streak % 12 == 0:
                                log(f"usage: {pid[:8]} -> {payload} (fail #{streak})")
                        else:
                            any_ok = True
                            self.fail_streak[pid] = 0
                    except Exception as e:
                        errors += 1
                        log(f"usage task crashed: {e}")
                if any_ok:
                    self.net_down = False
                    self.net_error_text = ""
                elif errors and connectivity_errors == errors:
                    self.net_down = True
                    if region_errors:
                        self.net_error_text = (
                            "OpenAI не поддерживает регион выхода (unsupported_country_region_territory). "
                            "Включите VPN/прокси с поддерживаемой страной — обход DPI не меняет страну IP."
                        )
                    else:
                        self.net_error_text = "Нет доступа к chatgpt.com. Включите VPN/прокси — лимиты обновятся автоматически."
                    now_t = time.time()
                    if now_t - self._last_net_log > 60.0:
                        self._last_net_log = now_t
                        log("usage: chatgpt.com is unreachable (region/403/timeout); backing off, last known limits kept")
                self.manager.on_usage_batch_done(due)
            except Exception:
                log("usage monitor error: " + traceback.format_exc()[:800])
                self.wake.wait(1.0)
                self.wake.clear()


# ============================================================================ manager


class Manager:
    def __init__(self) -> None:
        ensure_dirs()
        netfix.ensure_local_no_proxy()
        self.store = ProfileStore()
        self.paused = bool(self.store.get_setting("paused", False))
        self.apply_route_setting()
        self.ui_js = UI_JS_PATH.read_text(encoding="utf-8")
        self.cdp: CDP | None = None
        self.busy: dict[str, Any] | None = None
        self.busy_lock = threading.RLock()
        self.notice: dict[str, Any] | None = None
        self.notice_lock = threading.RLock()
        self.notice_seq = 0
        self.op_lock = threading.Lock()
        self.cdp_lock = threading.RLock()
        self.login: ChatGptLogin | None = None
        self.login_cancel_event: threading.Event | None = None
        self.inapp: InAppLogin | None = None
        self.login_credentials: dict[str, Any] | None = None
        self.login_inapp = False
        self.login_manual = False
        self.login_error: str | None = None
        self.login_hint: str = ""
        self.usage: UsageMonitor | None = None

        self.grace_until = 0.0
        self.no_cdp_since: float | None = None
        self.ever_attached = False
        self.last_attach_err = 0.0
        # Bounded retry guard: relaunching is useful once or twice, an endless kill loop is not.
        self.relaunch_attempts = 0
        self.relaunch_hold = False
        self.last_launch_error = ""

        self.ui_check_next = 0.0
        self.next_sync = 0.0
        self.last_sig: str | None = None
        self.last_push = 0.0
        self.last_state: dict[str, Any] | None = None

        self.switch_finish: tuple[str, float] | None = None
        self.pending_switch_notice: dict[str, Any] | None = None
        self.continue_targets: list[str] = []
        self.continue_job: dict[str, Any] | None = None
        self.auto_marker: Any = None
        self.last_no_candidate_notice = 0.0
        self.stop_event = threading.Event()
        self.tray: Any = None
        self.gui: Any = None
        self.on_show_window: Any = None
        self.on_quit_gui: Any = None
        self._stopping = False
        self.next_tray = 0.0
        self._last_reconcile_warn = ""
        self.port = self._resolve_port()
        self._publish_runtime()

    # ------------------------------------------------------------------ debug port
    def _publish_runtime(self) -> None:
        """Share live port/route with the shortcut launcher (CodexPatcher --launch)."""
        try:
            info = netfix.route_info()
            mode = str(info.get("mode") or "")
            if mode == "upstream":
                proxy = str(info.get("upstream") or "")
            elif mode == "direct":
                # Start the local DPI-bypass proxy before publishing its URL, so the
                # launcher hands Codex the exact same endpoint the manager uses.
                try:
                    proxy = netfix.ensure_proxy().url
                except Exception as e:
                    log(f"runtime: netfix proxy start failed: {e}")
                    proxy = ""
            else:
                proxy = ""
            data = {
                "pid": os.getpid(),
                "port": int(self.port),
                "route_mode": mode,
                "proxy": proxy,
                "upstream": str(info.get("upstream") or ""),
                "label": str(info.get("label") or ""),
                "use_netfix": bool(info.get("use_netfix")),
                "paused": bool(getattr(self, "paused", False)),
                "updated_at": time.time(),
            }
            atomic_write_text(RUNTIME_FILE, json.dumps(data, ensure_ascii=False))
        except Exception as e:
            log(f"runtime: could not publish state: {e}")

    def _show_pill_enabled(self) -> bool:
        try:
            return bool(self.store.get_setting("show_pill", True))
        except Exception:
            return True

    def _resolve_port(self) -> int:
        """Reuse the saved CDP port when possible, otherwise persist a free one."""
        try:
            saved = int(self.store.get_setting("debug_port", 0) or 0)
        except Exception:
            saved = 0
        manual = False
        try:
            manual = str(self.store.get_setting("cdp_port_mode", "auto")) == "manual"
        except Exception:
            manual = False
        if manual and 1024 < saved < 65536:
            if cdp_targets(saved, timeout=0.4) or port_is_free(saved):
                log(f"cdp: using manual debug port {saved}")
                return saved
            log(f"cdp: manual port {saved} is busy; falling back to a free port")
        elif saved > 1024:
            if cdp_targets(saved, timeout=0.4):
                log(f"cdp: reusing debug port {saved} (Codex already listening)")
                return saved
            if port_is_free(saved):
                return saved
            log(f"cdp: saved port {saved} is busy; picking a free one")
        port = DEBUG_PORT if port_is_free(DEBUG_PORT) else pick_free_port()
        try:
            self.store.update_settings(debug_port=port)
        except Exception as e:
            log(f"cdp: could not persist port {port}: {e}")
        log(f"cdp: using debug port {port}")
        return port

    def apply_cdp_port(self, requested: int) -> tuple[bool, str]:
        """Switch CDP port: 0/None = auto-pick, otherwise manual. Restarts Codex if port changed."""
        try:
            requested = int(requested or 0)
        except Exception:
            self._push_notice("Некорректный порт", "error")
            return False, "Некорректный порт"
        if requested and not (1024 <= requested <= 65535):
            self._push_notice("Порт должен быть от 1024 до 65535", "error")
            return False, "Порт должен быть от 1024 до 65535"
        if requested:
            already_ours = bool(cdp_targets(requested, timeout=0.4))
            if not already_ours and not port_is_free(requested):
                msg = f"Порт {requested} занят другой программой"
                self._push_notice(msg, "error")
                return False, msg
        old_port = self.port
        if requested:
            new_port = requested
            self.store.update_settings(cdp_port_mode="manual", debug_port=new_port)
        else:
            new_port = pick_free_port()
            self.store.update_settings(cdp_port_mode="auto", debug_port=new_port)
        self.port = new_port
        self._reset_relaunch_guard()
        self._publish_runtime()
        log(f"cdp: port -> {new_port} (mode={'manual' if requested else 'auto'}, was {old_port})")
        if new_port != old_port:
            was_running = self.cdp is not None or bool(app_processes())
            self._drop_cdp()
            if was_running:
                try:
                    stop_app(graceful_wait=1.2)
                except Exception as e:
                    log(f"cdp: stop_app failed: {e}")
                try:
                    appdir = find_app()
                    if appdir:
                        self.grace_until = time.time() + 24.0
                        self.no_cdp_since = None
                        p = launch_app(appdir, new_port)
                        log(f"cdp: relaunched Codex pid={p.pid} port={new_port}")
                    else:
                        log("cdp: Codex package not found for relaunch")
                except Exception as e:
                    log(f"cdp: relaunch failed: {e}")
        self.ui_check_next = 0.0
        changed = new_port != old_port
        suffix = " — Codex перезапускается" if changed else ""
        msg = f"Порт CDP: {new_port}{suffix}"
        self._push_notice(msg, "good")
        return True, msg

    # ------------------------------------------------------------------ small state helpers
    def _set_busy(self, d: dict[str, Any] | None) -> None:
        with self.busy_lock:
            self.busy = dict(d) if d else None

    def _clear_busy(self) -> None:
        with self.busy_lock:
            self.busy = None

    def _push_notice(self, text: str, level: str = "info") -> None:
        with self.notice_lock:
            self.notice_seq += 1
            self.notice = {"id": self.notice_seq, "text": text, "level": level, "ts": now()}
        self.ui_check_next = 0.0
        log(f"notice: {text}")
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.notify(text, level)
            except Exception as e:
                log(f"tray: notify failed: {e}")

    def _get_busy(self) -> dict[str, Any] | None:
        with self.busy_lock:
            if not self.busy:
                return None
            b = dict(self.busy)
            b.pop("deadline", None)
            b.pop("started", None)
            return b

    def _get_notice(self) -> dict[str, Any] | None:
        with self.notice_lock:
            return dict(self.notice) if self.notice else None

    # ------------------------------------------------------------------ network route
    def apply_route_setting(self) -> None:
        """Load the saved egress preference into netfix before anything dials out."""
        try:
            raw = str(self.store.get_setting("upstream_proxy", "") or "").strip()
        except Exception:
            raw = ""
        netfix.set_upstream_preference(raw)
        info = netfix.route_info()
        log(f"route: {info['label']} (setting: {raw or 'auto'})")

    def set_upstream_proxy(self, raw: str) -> tuple[bool, str]:
        """auto ('') / 'off' (DPI bypass only) / explicit http(s)/socks5 proxy URL."""
        text = str(raw or "").strip()
        if text and not netfix.is_off_value(text) and not netfix.normalize_proxy_url(text):
            return False, "Некорректный адрес прокси (пример: http://127.0.0.1:10809 или socks5://127.0.0.1:1080)"
        netfix.set_upstream_preference(text)
        try:
            self.store.update_settings(upstream_proxy=text)
        except Exception as e:
            log(f"route: could not save setting: {e}")
        info = netfix.route_info()
        self._publish_runtime()
        log(f"route -> {info['label']} (setting: {text or 'auto'})")
        usage = getattr(self, "usage", None)
        if usage is not None:
            try:
                usage.fail_streak.clear()
                usage.net_down = False
                usage.net_error_text = ""
                usage.force_all_now()
            except Exception:
                pass
        self.ui_check_next = 0.0
        self._push_state(force=True)
        return True, info["label"]

    # ------------------------------------------------------------------ startup / app lifecycle
    def _reset_relaunch_guard(self) -> None:
        self.relaunch_attempts = 0
        self.relaunch_hold = False
        self.last_launch_error = ""

    def startup_launch(self) -> None:
        if os.environ.get("CODEX_SWITCHER_LAUNCHER_OWNS_START") == "1":
            log("startup: launcher owns Codex start; skipping auto-launch")
            return
        if getattr(self, "paused", False):
            log("startup: paused; not launching Codex")
            return
        if cdp_targets(self.port, timeout=1.0):
            return
        if app_processes():
            # Running without our debug port: tick() will relaunch it after a short grace.
            return
        if not self.store.data.get("launch_app_on_start", True):
            return
        try:
            self._reset_relaunch_guard()
            appdir = find_app()
            if not appdir:
                self.last_launch_error = "приложение Codex не найдено"
                log("startup: Codex app not found (Store package or standalone install)")
                return
            self.grace_until = time.time() + 24.0
            self.no_cdp_since = None
            p = launch_app(appdir, self.port)
            log(f"startup: launched Codex {appdir} pid={p.pid} port={self.port}")
        except Exception as e:
            self.grace_until = 0.0
            self.last_launch_error = str(e)
            log(f"startup: launch failed: {e}")

    def _relaunch_with_debug_port(self, reason: str) -> subprocess.Popen | None:
        """Stop a Codex process that has no CDP port and launch it again with flags.

        Returns the Popen on success; raises on launch errors. Caller must hold op_lock.
        """
        attempt = int(getattr(self, "relaunch_attempts", 0)) + 1
        self.relaunch_attempts = attempt
        log(f"{reason}: stopping Codex and relaunching with --remote-debugging-port (attempt {attempt}/{MAX_RELAUNCH_ATTEMPTS}, port {self.port})")
        stop_app(graceful_wait=1.2)
        self._drop_cdp()
        mode = str(self.store.get_setting("cdp_port_mode", "auto") or "auto") if hasattr(self, "store") else "auto"
        if attempt > 1 and mode != "manual":
            new_port = pick_free_port()
            if new_port != self.port:
                log(f"relaunch: previous port {self.port} did not answer; trying auto port {new_port}")
                self.port = new_port
                try:
                    self.store.update_settings(debug_port=new_port)
                except Exception as e:
                    log(f"relaunch: could not save new port: {e}")
                self._publish_runtime()
        appdir = find_app()
        if not appdir:
            raise RuntimeError("Codex не найден среди установленных приложений")
        self.grace_until = time.time() + 24.0
        self.no_cdp_since = None
        p = launch_app(appdir, self.port)
        self.last_launch_error = ""
        log(f"relaunch: launched Codex {appdir} pid={p.pid} port={self.port}")
        return p

    def _hold_relaunch(self) -> None:
        if getattr(self, "relaunch_hold", False):
            return
        self.relaunch_hold = True
        self.no_cdp_since = None
        msg = (
            f"Codex не отвечает на порту отладки {self.port} после {self.relaunch_attempts} попыток. "
            "Автоперезапуск остановлен — нажмите «Открыть Codex» или перезапустите его вручную."
        )
        log("relaunch: giving up automatically; " + msg)
        self._push_notice(msg, "error")

    def _manage_app_processes(self, t: float) -> None:
        """Called when CDP is unavailable and no switch is in progress."""
        procs = app_processes()
        if not procs:
            self.no_cdp_since = None
            if getattr(self, "relaunch_attempts", 0) or getattr(self, "relaunch_hold", False):
                self._reset_relaunch_guard()
            return
        if getattr(self, "paused", False):
            self.no_cdp_since = None
            return
        if t < self.grace_until:
            return
        if self.no_cdp_since is None:
            self.no_cdp_since = t
            return
        if t - self.no_cdp_since < 3.0:
            return
        try:
            if not app_window_visible({p["pid"] for p in procs}):
                # Process is shutting down / background only: user closed Codex, leave it alone.
                self.no_cdp_since = None
                return
        except Exception:
            pass
        if getattr(self, "relaunch_hold", False):
            return
        if not self.op_lock.acquire(blocking=False):
            return
        try:
            if getattr(self, "relaunch_attempts", 0) >= MAX_RELAUNCH_ATTEMPTS:
                self._hold_relaunch()
                return
            self._relaunch_with_debug_port("Codex is running without CDP")
        except Exception as e:
            self.last_launch_error = str(e)
            log(f"relaunch failed: {e}")
            self.grace_until = time.time() + 8.0
            self.no_cdp_since = None
            if getattr(self, "relaunch_attempts", 0) >= MAX_RELAUNCH_ATTEMPTS:
                self._hold_relaunch()
        finally:
            self.op_lock.release()

    # ------------------------------------------------------------------ CDP attach / inject
    def _install_ui(self, cdp: CDP) -> None:
        if not self._show_pill_enabled():
            return
        try:
            cdp.call("Runtime.addBinding", {"name": "__codexSwitcherSend"}, timeout=5)
        except Exception as e:
            log(f"addBinding failed: {str(e)[:120]}")
        try:
            cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": self.ui_js}, timeout=6)
        except Exception as e:
            log(f"addScriptToEvaluateOnNewDocument failed: {str(e)[:120]}")
        cdp.evaluate(self.ui_js, timeout=10)

    def _try_attach(self, target: dict[str, Any]) -> bool:
        cdp = None
        try:
            cdp = CDP(target["webSocketDebuggerUrl"])
            cdp.call("Runtime.enable", timeout=5)
            try:
                cdp.call("Page.enable", timeout=5)
            except Exception:
                pass
            try:
                cdp.call("Page.setBypassCSP", {"enabled": True}, timeout=5)
            except Exception as e:
                log(f"setBypassCSP failed: {str(e)[:120]}")
            self._install_ui(cdp)
            self.cdp = cdp
            self.grace_until = 0.0
            self.no_cdp_since = None
            self.ever_attached = True
            self._reset_relaunch_guard()
            self.last_sig = None
            self.ui_check_next = 0.0
            log(f"attached to renderer: {target.get('url', '')[:100]}")
            # Flush context events collected during initial calls, then push state.
            try:
                cdp.events.clear()
            except Exception:
                pass
            self._push_state(cdp, force=True)
            return True
        except Exception as e:
            if cdp is not None:
                cdp.close()
            if time.time() - self.last_attach_err > 5.0:
                self.last_attach_err = time.time()
                log(f"attach failed: {type(e).__name__}: {str(e)[:160]}")
            return False

    def _drop_cdp(self) -> None:
        if self.cdp is not None:
            try:
                self.cdp.close()
            except Exception:
                pass
        self.cdp = None
        self.last_sig = None
        self.last_state = None
        self.ui_check_next = 0.0

    def _ensure_ui_and_push(self, t: float) -> None:
        cdp = self.cdp
        if cdp is None:
            return
        if not self._show_pill_enabled():
            return
        typ = cdp.evaluate("typeof window.__codexSwitcherUpdate", timeout=5)
        if typ != "function":
            log("UI missing in page; re-injecting")
            self._install_ui(cdp)
            self.last_sig = None
        self._push_state(cdp, force=False, t=t)

    def _push_state(self, cdp: CDP | None = None, force: bool = False, t: float | None = None) -> None:
        cdp = cdp or self.cdp
        if cdp is None:
            return
        t = t if t is not None else time.time()
        state = self.build_state()
        self.last_state = state
        sig = self._state_sig(state)
        if not force and sig == self.last_sig and (t - self.last_push) < 10.0:
            return
        expr = "window.__codexSwitcherUpdate(" + json_for_js(state) + ")"
        cdp.evaluate(expr, timeout=8)
        self.last_sig = sig
        self.last_push = t

    # ------------------------------------------------------------------ state snapshot
    def build_state(self) -> dict[str, Any]:
        profiles = self.store.profiles()
        active_id = self.store.active_id
        entries: list[dict[str, Any]] = []
        best_id = None
        best_score = -1
        for p in profiles:
            usage = p.get("usage") if isinstance(p.get("usage"), dict) else None
            has_usage = bool(usage)
            windows: list[dict[str, Any]] = []
            if usage:
                for w in usage.get("windows") or []:
                    windows.append(
                        {
                            "label": w.get("label") or "",
                            "remaining": w.get("remaining", 0),
                            "used": w.get("used", 0),
                            "reset_at": w.get("reset_at"),
                            "reset_after": w.get("reset_after"),
                        }
                    )
            exhausted = bool(usage and usage.get("limit_reached"))
            score = usage.get("score", 0) if usage else None
            plan = p.get("plan") or (usage.get("plan") if usage else "") or ""
            entry = {
                "id": p["id"],
                "email": p.get("email") or "",
                "name": p.get("name") or "",
                "plan": plan,
                "plan_label": _plan_label(plan),
                "active": p["id"] == active_id,
                "source": p.get("source") or "",
                "windows": windows,
                "has_usage": has_usage,
                "exhausted": exhausted,
                "score": score,
                "usage_error": p.get("usage_error"),
                "usage_at": p.get("usage_at") or 0,
                "added_at": p.get("added_at") or 0,
                "last_used_at": p.get("last_used_at") or 0,
            }
            entries.append(entry)
            if has_usage and not exhausted:
                sc = int(score or 0)
                if sc > best_score or (sc == best_score and p["id"] == active_id):
                    best_score = sc
                    best_id = p["id"]
        if len(entries) <= 1 or best_score <= 0:
            best_id = None
        for e in entries:
            e["best"] = bool(best_id and e["id"] == best_id)
        usage_mon = getattr(self, "usage", None)
        net_error = usage_mon.net_error_text if (usage_mon is not None and getattr(usage_mon, "net_down", False)) else None
        return {
            "active_id": active_id,
            "auto_switch": self.store.auto_switch,
            "auto_continue": self._auto_continue_enabled(),
            "profiles": entries,
            "best_id": best_id,
            "busy": self._get_busy(),
            "notice": self._get_notice(),
            "count": len(entries),
            "max_accounts": MAX_ACCOUNTS,
            "net_error": net_error,
            "server_now": now(),
        }

    @staticmethod
    def _state_sig(state: dict[str, Any]) -> str:
        s = dict(state)
        s.pop("server_now", None)
        return json.dumps(s, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    # ------------------------------------------------------------------ UI events
    def _process_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            if not isinstance(ev, dict):
                continue
            m = ev.get("method")
            if m == "Runtime.bindingCalled":
                params = ev.get("params") or {}
                if params.get("name") == "__codexSwitcherSend":
                    try:
                        action = json.loads(params.get("payload") or "{}")
                    except Exception:
                        continue
                    try:
                        self._handle_action(action)
                    except Exception:
                        log("action handler error: " + traceback.format_exc()[:600])
            elif m in (
                "Runtime.executionContextCreated",
                "Runtime.executionContextDestroyed",
                "Runtime.executionContextsCleared",
                "Page.frameNavigated",
                "Page.loadEventFired",
                "Inspector.targetCrashed",
            ):
                self.ui_check_next = 0.0
                self.last_sig = None

    def _handle_action(self, action: dict[str, Any]) -> None:
        if not isinstance(action, dict):
            return
        typ = action.get("type")
        if typ == "switch":
            self.request_switch(str(action.get("id") or ""), "manual")
        elif typ == "toggle_auto":
            val = bool(action.get("value"))
            self.store.set_auto_switch(val)
            log(f"auto-switch -> {val}")
            self.ui_check_next = 0.0
        elif typ == "toggle_auto_continue":
            self.set_auto_continue(bool(action.get("value")))
        elif typ == "refresh":
            if self.usage:
                self.usage.force_all_now()
            log("manual usage refresh requested")
        elif typ == "add_account":
            self.start_login()
        elif typ == "login_open_url":
            if self.login is not None:
                self.open_login_browser()
            else:
                self._push_notice("Вход уже завершён", "warn")
        elif typ == "login_cancel":
            if self.login_cancel_event is not None:
                self.login_cancel_event.set()
                log("login cancel requested")

    # ------------------------------------------------------------------ auth sync / backup
    def sync_active_auth(self, force: bool = False) -> bool:
        active = self.store.active_id
        if not active:
            return False
        meta = self.store.get_profile(active)
        if not meta:
            return False
        disk = read_auth_file(AUTH_PATH)
        if not disk:
            return False
        disk_ident = auth_identity(disk)
        disk_account = disk_ident.get("account_id") or ""
        if not meta.get("account_id") or disk_account != meta.get("account_id"):
            # Reconcile: manual login/logout or a crash mid-switch can leave auth.json on another account.
            busy = self._get_busy()
            if disk_account and not (busy and busy.get("kind") in ("switch", "login")):
                other = self.store.find_by_account(disk_account)
                if other and other.get("id") != active:
                    try:
                        self.store.set_active(other["id"])
                        self.ui_check_next = 0.0
                        email = other.get("email") or other["id"]
                        log(f"reconcile: adopted account {email} from auth.json")
                        self._push_notice(f"Codex вошёл как {email} — активный профиль синхронизирован", "info")
                        if self.usage:
                            self.usage.force(other["id"])
                    except Exception as e:
                        log(f"reconcile: failed to adopt disk account: {e}")
                elif not other and self._last_reconcile_warn != disk_account:
                    self._last_reconcile_warn = disk_account
                    email = disk_ident.get("email") or disk_account
                    log(f"reconcile: unknown account on disk: {email}")
                    self._push_notice(f"Codex использует аккаунт вне списка ({email}) — добавьте его через «+»", "warn")
            return False
        stored = self.store.get_auth(active)
        if stored is None:
            return False

        def sig(a: dict[str, Any]) -> str:
            return json.dumps(
                {"t": a.get("tokens"), "l": a.get("last_refresh"), "m": a.get("auth_mode")},
                sort_keys=True,
                ensure_ascii=False,
            )

        if sig(disk) != sig(stored):
            self.store.upsert_auth(disk, source="active-sync")
            log(f"synced refreshed auth.json into active profile {meta.get('email') or active}")
            return True
        return False

    def _backup_auth(self, auth: dict[str, Any] | None) -> None:
        if not auth:
            return
        try:
            hist = BACKUP_DIR / "history"
            hist.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
            plain = json.dumps(auth, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            atomic_write_bytes(hist / f"auth-{stamp}.bin", dpapi.protect(plain))
            # History snapshots are DPAPI-protected per user; drop legacy plaintext copies and old ones.
            legacy = list(hist.glob("auth-*.json"))
            for old in legacy:
                try:
                    old.unlink()
                except Exception:
                    pass
            files = sorted(hist.glob("auth-*.bin"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[20:]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception as e:
            log(f"auth backup failed: {e}")

    # ------------------------------------------------------------------ switching
    def request_switch(self, pid: str, reason: str = "manual") -> None:
        if not pid:
            return
        if self.busy is not None:
            self._push_notice("Дождитесь завершения текущей операции", "warn")
            return
        target = self.store.get_profile(pid)
        if not target:
            self._push_notice("Аккаунт не найден", "error")
            return
        if pid == self.store.active_id:
            return
        if not self.op_lock.acquire(blocking=False):
            self._push_notice("Дождитесь завершения текущей операции", "warn")
            return
        try:
            email = target.get("email") or pid
            self._set_busy(
                {
                    "kind": "switch",
                    "reason": reason,
                    "text": f"Переключаю на {email}…",
                    "started": time.time(),
                    "deadline": time.time() + 45.0,
                }
            )
            self.switch_finish = None
            self.pending_switch_notice = None
            self.continue_targets = []
            self.continue_job = None
            self.ui_check_next = 0.0
            log(f"switch requested -> {email} ({pid}) reason={reason}")
            th = threading.Thread(target=self._do_switch, args=(pid, reason), daemon=True, name="switch-worker")
            th.start()
        except Exception:
            self.op_lock.release()
            self._clear_busy()
            raise

    @staticmethod
    def _wait_new_app_server(old_pids: set[int], timeout: float) -> int | None:
        end = time.time() + timeout
        while time.time() < end:
            for p in app_server_processes():
                if p["pid"] not in old_pids:
                    return p["pid"]
            time.sleep(0.05)
        return None

    @staticmethod
    def _kill_app_servers() -> set[int]:
        pids = set()
        for p in app_server_processes():
            pids.add(p["pid"])
            try:
                psutil.Process(p["pid"]).kill()
            except Exception:
                pass
        return pids

    @staticmethod
    def _auth_file_for_write(auth: dict[str, Any]) -> str:
        return json.dumps(auth, ensure_ascii=False, indent=2)

    def _do_switch(self, pid: str, reason: str) -> None:
        t0 = time.time()
        old_active = self.store.active_id
        old_profile = self.store.get_profile(old_active) if old_active else None
        old_auth_disk: dict[str, Any] | None = None
        ok_hot = False
        try:
            self.sync_active_auth()
            target = self.store.get_profile(pid)
            auth = self.store.get_auth(pid)
            if not target or not auth or not is_chatgpt_auth(auth):
                raise RuntimeError("профиль не найден или токены повреждены")
            old_auth_disk = read_auth_file(AUTH_PATH)
            self._backup_auth(old_auth_disk)
            want_account = str((auth.get("tokens") or {}).get("account_id") or auth_identity(auth).get("account_id") or "")

            # Snapshot open / in-progress chats while the old account's DOM and DB are intact.
            self._capture_continue_targets()

            # ---- hot swap: write auth.json, then restart only the app-server child (respawns in ~0.1 s)
            atomic_write_text(AUTH_PATH, self._auth_file_for_write(auth))
            self.store.set_active(pid)
            old_pids = self._kill_app_servers()
            if not old_pids:
                raise RuntimeError("app-server не найден для горячего переключения")
            new_pid = self._wait_new_app_server(old_pids, timeout=6.0)
            if not new_pid:
                raise RuntimeError("app-server не перезапустился")
            # If the dying old app-server happened to rewrite auth.json after our write, fix it once.
            disk = read_auth_file(AUTH_PATH)
            got_account = str((disk.get("tokens") or {}).get("account_id") or auth_identity(disk).get("account_id") or "") if disk else ""
            if got_account != want_account:
                log("auth.json was overwritten during hot swap; rewriting and respawning app-server again")
                atomic_write_text(AUTH_PATH, self._auth_file_for_write(auth))
                old_pids2 = self._kill_app_servers()
                new_pid = self._wait_new_app_server(old_pids2, timeout=6.0)
                if not new_pid:
                    raise RuntimeError("app-server не перезапустился (повтор)")
                disk = read_auth_file(AUTH_PATH)
                got_account = str((disk.get("tokens") or {}).get("account_id") or auth_identity(disk).get("account_id") or "") if disk else ""
                if got_account != want_account:
                    raise RuntimeError("auth.json перезаписывается другим процессом")
            email = (target.get("email") or pid)
            if reason == "auto" and old_profile:
                text = f"Лимит {old_profile.get('email') or 'аккаунта'} исчерпан — переключено на {email}"
            else:
                text = f"Аккаунт переключён: {email}"
            self.pending_switch_notice = {"text": text, "level": "good"}
            self.switch_finish = ("hot_ready", time.time() + 1.0)
            self.ui_check_next = 0.0
            self.auto_marker = None
            if self.usage:
                self.usage.force(pid)
            ok_hot = True
            log(f"switch(hot) done in {time.time() - t0:.2f}s -> {email}; new app-server pid={new_pid}")
        except Exception as e:
            log("hot switch failed: " + str(e)[:200])
        if ok_hot:
            self.op_lock.release()
            return
        # ---- fallback: full app restart (also handles the case where the app was closed)
        try:
            log("switch: falling back to full app restart")
            target = self.store.get_profile(pid)
            auth = self.store.get_auth(pid)
            if not target or not auth or not is_chatgpt_auth(auth):
                raise RuntimeError("профиль не найден или токены повреждены")
            atomic_write_text(AUTH_PATH, self._auth_file_for_write(auth))
            self.store.set_active(pid)
            if getattr(self, "paused", False):
                email = target.get("email") or pid
                self._clear_busy()
                self.switch_finish = None
                self.pending_switch_notice = None
                self.continue_targets = []
                self._push_notice(f"Аккаунт переключён: {email} (Codex не трогаю — пауза)", "good")
                log(f"switch(paused) wrote auth -> {email}; Codex not launched")
                return
            if not self.continue_targets:
                self._capture_continue_targets()
            stop_app(graceful_wait=1.2)
            self._drop_cdp()
            self.grace_until = time.time() + 25.0
            self.no_cdp_since = None
            appdir = find_app()
            if not appdir:
                raise RuntimeError("Codex не найден в WindowsApps")
            self._backup_auth(read_auth_file(AUTH_PATH))
            p = launch_app(appdir, self.port)
            email = target.get("email") or pid
            self.pending_switch_notice = {"text": f"Аккаунт переключён: {email}", "level": "good"}
            self.switch_finish = ("on_attach", time.time())
            self.ui_check_next = 0.0
            self.auto_marker = None
            if self.usage:
                self.usage.force(pid)
            log(f"switch(full) launched pid={p.pid} after {time.time() - t0:.2f}s -> {email}")
        except Exception as e2:
            log("switch failed completely: " + traceback.format_exc()[:900])
            # Roll back to the previous account when possible.
            try:
                if old_auth_disk:
                    atomic_write_text(AUTH_PATH, self._auth_file_for_write(old_auth_disk))
                if old_active and self.store.get_profile(old_active):
                    self.store.set_active(old_active)
            except Exception:
                pass
            self.switch_finish = None
            self.pending_switch_notice = None
            self.continue_targets = []
            self._clear_busy()
            self._push_notice("Не удалось переключить аккаунт: " + (_short_error(e2) if isinstance(e2, Exception) else "ошибка"), "error")
        finally:
            try:
                self.op_lock.release()
            except RuntimeError:
                pass

    def _maybe_finish_switch(self, t: float) -> None:
        b = self.busy
        if not b or b.get("kind") != "switch":
            return
        mode = self.switch_finish
        if mode is not None:
            kind, ts = mode
            if self.cdp is not None and t >= ts:
                notice = self.pending_switch_notice or {"text": "Аккаунт переключён", "level": "good"}
                self.switch_finish = None
                self.pending_switch_notice = None
                self._clear_busy()
                self._push_notice(notice["text"], notice.get("level", "good"))
                self.ui_check_next = 0.0
                log("switch finished; UI resumed")
                self._start_auto_continue(str(b.get("reason") or "manual"))
                return
        deadline = float(b.get("deadline") or 0)
        if deadline and t > deadline:
            self.switch_finish = None
            self.pending_switch_notice = None
            self.continue_targets = []
            self._clear_busy()
            self._push_notice("Переключение заняло слишком много времени — проверьте окно Codex", "error")
            log("switch timed out")

    # ------------------------------------------------------------------ add account (OAuth login)
    def start_login(self, credentials: dict[str, Any] | None = None) -> None:
        if self.busy is not None:
            self._push_notice("Дождитесь завершения текущей операции", "warn")
            return
        if len(self.store.profiles()) >= MAX_ACCOUNTS:
            self._push_notice(f"Достигнут лимит {MAX_ACCOUNTS} аккаунтов", "warn")
            return
        if not self.op_lock.acquire(blocking=False):
            self._push_notice("Дождитесь завершения текущей операции", "warn")
            return
        try:
            creds = credentials if isinstance(credentials, dict) else None
            self.login_credentials = creds
            self.login_error = None
            self.login_hint = ""
            self.login_manual = False
            self.login_inapp = bool(creds and creds.get("mode") in ("password", "google"))
            in_app = self.login_inapp
            text = "Вход в аккаунт в фоне…" if in_app else "Ожидание входа в браузере…"
            self._set_busy({"kind": "login", "text": text, "started": time.time()})
            cancel = threading.Event()
            self.login_cancel_event = cancel
            login = ChatGptLogin()
            self.login = login
            self.ui_check_next = 0.0
            log("login: starting OAuth flow (" + ("windowless headless" if in_app else "browser") + ")")
            self._push_notice(
                "Вход в аккаунт запущен в фоне — окно не открывается" if in_app else "Открываю браузер для входа",
                "info",
            )
            threading.Thread(target=self._do_login, args=(login, cancel, creds), daemon=True, name="login-worker").start()
        except Exception as e:
            self.login = None
            self.login_cancel_event = None
            self._clear_busy()
            try:
                self.op_lock.release()
            except RuntimeError:
                pass
            self._push_notice("Не удалось запустить вход: " + _short_error(e), "error")

    def _stop_inapp(self) -> None:
        inapp = self.inapp
        self.inapp = None
        if inapp is not None:
            try:
                inapp.close()
            except Exception:
                pass

    def _on_inapp_event(self, kind: str, payload: Any) -> None:
        """Progress from the windowless headless login -> status line, notices and notifications."""
        if self.inapp is None:
            return
        self.ui_check_next = 0.0
        hints = {
            "installed": "Открываю страницу входа…",
            "opened": "Заполняю данные в фоне…",
            "filled_email": "Ввожу email…",
            "filled_password": "Ввожу пароль…",
            "clicked_google": "Перехожу к Google…",
            "filled_google_email": "Ввожу Google email…",
            "filled_google_password": "Ввожу Google пароль…",
            "filled_phone": "Ввожу номер телефона…",
            "filled_code": "Ввожу SMS-код…",
            "captcha": "Нужна проверка «я не робот» — войдите в браузере",
            "google_blocked": "Google не пустил фоновый вход — войдите в браузере",
            "phone_manual": "Нужен номер телефона — войдите в браузере",
            "code_manual": "Нужен SMS-код — войдите в браузере",
        }
        if kind in hints:
            self.login_hint = hints[kind]
        manual_kinds = {
            "captcha": ("Нужна проверка «я не робот»", "warn"),
            "google_blocked": ("Google не пустил фоновый вход", "warn"),
            "phone_manual": ("Нужен номер телефона", "warn"),
            "code_manual": ("Нужен SMS-код", "warn"),
        }
        if kind == "error":
            self.login_error = str(payload)[:300]
            self.login_inapp = False
            self._stop_inapp()
            self._open_browser_fallback("Вход в фоне не удался: " + str(payload)[:140], "error")
        elif kind in manual_kinds:
            text, level = manual_kinds[kind]
            self.login_inapp = False
            self._stop_inapp()
            self._open_browser_fallback(text, level)
        elif kind == "phone_ready":
            self._push_notice(f"Телефон получен: {payload} — ввожу номер", "info")
        elif kind == "code_ready":
            self._push_notice("SMS-код получен — ввожу", "good")
        elif kind == "sms_error":
            self._push_notice("SMS-провайдер: " + str(payload)[:120], "error")

    def _open_browser_fallback(self, why: str, level: str = "warn") -> bool:
        """Open the same OAuth URL in the real browser after a headless login step failed."""
        self.login_inapp = False
        self.login_manual = False
        self._stop_inapp()
        login = self.login
        url = getattr(login, "auth_url", None) if login is not None else None
        opened = False
        if login is not None and url:
            try:
                opened = bool(login.open_browser())
            except Exception as e:
                log(f"login: browser fallback failed: {e}")
                opened = False
        if opened:
            self.login_hint = "Фоновый вход не удался — вход открыт в браузере"
            self._push_notice(why + " — открыл вход в браузере", level)
        else:
            self.login_manual = True
            self.login_hint = "Фоновый вход не удался — нажмите «Открыть в браузере»"
            self._push_notice(why + " — нажмите «Открыть в браузере»", level)
        self.ui_check_next = 0.0
        return opened

    def _do_login(self, login: ChatGptLogin, cancel: threading.Event, creds: dict[str, Any] | None = None) -> None:
        try:
            url = login.start()
            self.ui_check_next = 0.0
            if creds and creds.get("mode") in ("password", "google"):
                try:
                    try:
                        sms = make_provider(creds)
                    except SmsError as e:
                        sms = None
                        log(f"login: sms provider unavailable: {e}")
                    self.inapp = InAppLogin(creds, sms=sms, on_event=self._on_inapp_event)
                    self.inapp.start(url)
                    log("login: windowless headless login started")
                except Exception as e:
                    # Any headless startup failure must land in the working browser flow, not a dead end.
                    log(f"login: headless start failed: {e}; opening browser fallback")
                    self.login_inapp = False
                    self.login_manual = False
                    self.login_error = None
                    self._stop_inapp()
                    self._open_browser_fallback("Фоновый вход не запустился", "warn")
            else:
                log("login: OAuth URL ready; opening browser")
                try:
                    opened = bool(login.open_browser())
                except Exception as e:
                    log(f"login: browser open failed: {e}")
                    opened = False
                if opened:
                    self.login_hint = "Завершите вход в открытой вкладке браузера"
                else:
                    self.login_manual = True
                    self.login_hint = "Браузер не открылся — нажмите «Открыть в браузере»"
                    self._push_notice("Не удалось открыть браузер — нажмите «Открыть в браузере»", "warn")
            auth = login.wait(timeout=300.0, cancel_event=cancel)
            if auth is None:
                self._push_notice("Вход отменён", "info")
                log("login: cancelled by user")
                return
            ident = auth_identity(auth)
            email = ident.get("email") or ident.get("account_id") or "аккаунт"
            account_id = ident.get("account_id") or ""
            existed = bool(account_id and self.store.find_by_account(account_id))
            pid = self.store.upsert_auth(auth, source="oauth")
            log(f"login: captured tokens for {email} ({pid}) existed={existed} plan={ident.get('plan')}")
            # Fresh install / signed-out app: the first OAuth account becomes active in the store,
            # so also put its auth on disk and respawn app-server to sign the app in.
            if self.store.active_id == pid:
                disk = read_auth_file(AUTH_PATH)
                disk_account = ""
                if disk:
                    disk_account = str((disk.get("tokens") or {}).get("account_id") or auth_identity(disk).get("account_id") or "")
                if disk_account != account_id:
                    try:
                        self._backup_auth(disk)
                        atomic_write_text(AUTH_PATH, self._auth_file_for_write(auth))
                        old_pids = self._kill_app_servers()
                        new_pid = self._wait_new_app_server(old_pids, timeout=6.0) if old_pids else None
                        log(f"login: first active account written to auth.json; app-server respawn pid={new_pid}")
                        self.ui_check_next = 0.0
                    except Exception as e:
                        log(f"login: could not apply first account to disk: {e}")
            if self.usage:
                self.usage.force(pid)
            if existed:
                self._push_notice(f"Аккаунт {email} уже был в списке — токены обновлены", "good")
            else:
                self._push_notice(f"Аккаунт добавлен: {email}", "good")
        except UpstreamError as e:
            log(f"login failed: {e}")
            self.login_error = str(e)[:300]
            self._push_notice("Не удалось войти: " + str(e)[:160], "error")
        except Exception as e:
            log("login crashed: " + traceback.format_exc()[:900])
            self.login_error = _short_error(e)
            self._push_notice("Ошибка входа: " + _short_error(e), "error")
        finally:
            self._stop_inapp()
            self.login_credentials = None
            self.login_inapp = False
            self.login_manual = False
            try:
                login.close()
            except Exception:
                pass
            self.login = None
            self.login_cancel_event = None
            self._clear_busy()
            try:
                self.op_lock.release()
            except RuntimeError:
                pass
            self.ui_check_next = 0.0

    # ------------------------------------------------------------------ auto-switch
    def on_usage_batch_done(self, ids: list[str]) -> None:
        self.ui_check_next = 0.0

    def _maybe_auto_switch(self) -> None:
        if getattr(self, "paused", False):
            return
        if self.busy is not None or self.cdp is None:
            return
        if not self.store.auto_switch:
            return
        active = self.store.active_id
        if not active:
            return
        profiles = self.store.profiles()
        ap = next((p for p in profiles if p["id"] == active), None)
        if not ap:
            return
        usage = ap.get("usage") if isinstance(ap.get("usage"), dict) else None
        if not usage or not usage.get("limit_reached"):
            return
        marker = (active, usage.get("fetched_at"))
        if self.auto_marker == marker:
            return
        # Make sure no other heavy operation (login/switch) owns the lock.
        if not self.op_lock.acquire(blocking=False):
            return
        self.op_lock.release()
        candidates = [
            p
            for p in profiles
            if p["id"] != active
            and isinstance(p.get("usage"), dict)
            and not p["usage"].get("limit_reached")
            and int(p["usage"].get("score") or 0) > 0
        ]
        self.auto_marker = marker
        if not candidates:
            if time.time() - self.last_no_candidate_notice > 45.0:
                self.last_no_candidate_notice = time.time()
                self._push_notice("Лимит активного аккаунта исчерпан, но свободных аккаунтов нет", "warn")
            return
        # Highest remaining score wins; on a tie prefer the earlier-added account.
        best = max(candidates, key=lambda p: (int(p["usage"].get("score") or 0), -float(p.get("added_at") or 0)))
        log(
            f"auto-switch: active {ap.get('email')} exhausted; best candidate {best.get('email')} "
            f"score={best['usage'].get('score')}"
        )
        self._push_notice(
            f"Лимит {ap.get('email') or 'активного аккаунта'} исчерпан — переключаю на {best.get('email') or 'резервный'}",
            "warn",
        )
        self.request_switch(best["id"], "auto")

    # ------------------------------------------------------------------ auto-continue
    def _auto_continue_enabled(self) -> bool:
        try:
            return bool(self.store.get_setting("auto_continue", True))
        except Exception:
            return True

    @staticmethod
    def _norm_thread_id(raw: Any) -> str:
        s = str(raw or "").strip()
        if ":" in s:
            s = s.rsplit(":", 1)[-1]
        return s

    def _active_turn_threads(self) -> list[str]:
        """Thread ids with a turn in flight per Codex's active_chat_turns table."""
        out: list[str] = []
        path = ACTIVE_TURNS_DB
        if not path.exists():
            return out
        try:
            con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)
            try:
                rows = con.execute(
                    "SELECT thread_id FROM active_chat_turns ORDER BY observed_at_ms DESC"
                ).fetchall()
            finally:
                con.close()
            for row in rows:
                tid = self._norm_thread_id(row[0] if row else "")
                if tid and tid not in out:
                    out.append(tid)
        except Exception as e:
            log(f"auto-continue: could not read active_chat_turns: {e}")
        return out

    def _locked_eval(self, cdp: CDP, expr: str, timeout: float = 5.0, await_promise: bool = False) -> Any:
        lock = getattr(self, "cdp_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            return cdp.evaluate(expr, await_promise=await_promise, timeout=timeout)
        finally:
            if lock is not None:
                lock.release()

    def _cdp_eval_json(
        self, cdp: CDP, expr: str, timeout: float = 3.0, await_promise: bool = False
    ) -> dict[str, Any] | None:
        try:
            raw = self._locked_eval(cdp, expr, timeout=timeout, await_promise=await_promise)
        except Exception as e:
            log(f"auto-continue: page evaluate failed: {type(e).__name__}: {str(e)[:140]}")
            return None
        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str):
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _capture_continue_targets(self) -> list[str]:
        """Snapshot the open chat + any chats with a running turn before the app-server dies."""
        targets: list[str] = []
        cdp = self.cdp
        if cdp is not None:
            info = self._cdp_eval_json(cdp, _JS_CAPTURE_SELECTED, timeout=2.5)
            sel = self._norm_thread_id((info or {}).get("selected"))
            if sel:
                targets.append(sel)
        for tid in self._active_turn_threads():
            if tid not in targets:
                targets.append(tid)
        self.continue_targets = targets
        log(f"auto-continue: captured targets={targets}")
        return targets

    def _start_auto_continue(self, reason: str = "manual") -> None:
        targets = list(getattr(self, "continue_targets", None) or [])
        self.continue_targets = []
        self.continue_job = None
        if not self._auto_continue_enabled():
            log(f"auto-continue: disabled; skip ({reason})")
            return
        if getattr(self, "paused", False):
            log("auto-continue: paused; skip")
            return
        try:
            text = str(self.store.get_setting("continue_text", "Продолжай") or "").strip() or "Продолжай"
        except Exception:
            text = "Продолжай"
        t = time.time()
        self.continue_job = {
            "reason": reason,
            "targets": targets,
            "queue": [],
            "phase": "wait",
            "current": None,
            "text": text,
            "started": t,
            "deadline": t + 75.0,
            "ready_deadline": t + 25.0,
            "next_at": 0.0,
            "ready_since": 0.0,
            "select_started": 0.0,
            "clicked_at": 0.0,
            "missing_since": 0.0,
            "sent_at": 0.0,
            "send_attempts": 0,
            "sent": [],
            "skipped": [],
            "failed": [],
        }
        log(f"auto-continue: scheduled reason={reason} text={text!r} targets={targets}")

    def _finish_auto_continue(self, reason: str = "done") -> None:
        job = self.continue_job
        self.continue_job = None
        if not job:
            return
        sent = list(job.get("sent") or [])
        skipped = list(job.get("skipped") or [])
        failed = list(job.get("failed") or [])
        text = str(job.get("text") or "Продолжай")
        log(
            f"auto-continue: finished ({reason}) sent={len(sent)} skipped={len(skipped)} "
            f"failed={len(failed)}"
        )
        if reason == "paused":
            return
        if sent:
            n = len(sent)
            if n == 1:
                body = f"«{text}» отправлено в активный чат"
            else:
                mod10, mod100 = n % 10, n % 100
                if mod10 == 1 and mod100 != 11:
                    word = "чат"
                elif 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
                    word = "чата"
                else:
                    word = "чатов"
                body = f"«{text}» отправлено в {n} {word}"
            if failed:
                self._push_notice(body + f" (не все: {len(failed)})", "warn")
            else:
                self._push_notice(body, "good")
        elif failed:
            err = str((failed[-1] or {}).get("error") or "ошибка")
            self._push_notice(f"Авто-«{text}»: не удалось отправить — {err}", "warn")

    @staticmethod
    def _continue_pop_current(job: dict[str, Any]) -> str:
        queue = job.setdefault("queue", [])
        tid = str(job.get("current") or "")
        if tid and tid in queue:
            if queue[0] == tid:
                queue.pop(0)
            else:
                queue.remove(tid)
        job["current"] = None
        job["select_started"] = 0.0
        job["clicked_at"] = 0.0
        job["missing_since"] = 0.0
        job["send_attempts"] = 0
        job["phase"] = "select"
        return tid

    def _step_auto_continue(self, t: float) -> None:
        job = self.continue_job
        if job is None:
            return
        if getattr(self, "paused", False):
            self._finish_auto_continue("paused")
            return
        if t > float(job.get("deadline") or 0.0):
            if job.get("current") or job.get("queue"):
                tid = str(job.get("current") or "")
                job.setdefault("failed", []).append({"id": tid, "error": "таймаут"})
            self._finish_auto_continue("timeout")
            return
        if t < float(job.get("next_at") or 0.0):
            return
        cdp = self.cdp
        if cdp is None:
            job["next_at"] = t + 0.25
            return
        phase = str(job.get("phase") or "wait")

        if phase == "wait":
            info = self._cdp_eval_json(cdp, _JS_UI_PROBE, timeout=3.0)
            if info is None or info.get("error"):
                if t > float(job.get("ready_deadline") or 0.0):
                    job.setdefault("failed", []).append({"id": "", "error": "UI недоступен"})
                    self._finish_auto_continue("bad-ui")
                    return
                job["next_at"] = t + 0.25
                return
            if not info.get("rows") or not info.get("composer"):
                job["ready_since"] = 0.0
                if t > float(job.get("ready_deadline") or 0.0):
                    job.setdefault("failed", []).append({"id": "", "error": "окно Codex не готово"})
                    self._finish_auto_continue("not-ready")
                    return
                job["next_at"] = t + 0.25
                return
            # Hot swap tears the renderer DOM down shortly after the app-server dies and
            # repopulates it seconds later; wait for the UI to stay ready before sending.
            ready_since = float(job.get("ready_since") or 0.0)
            if not ready_since:
                job["ready_since"] = t
                job["next_at"] = t + 0.3
                return
            if t - ready_since < 1.2:
                job["next_at"] = t + 0.3
                return
            rows_now = set(str(x) for x in (info.get("row_ids") or []))
            queue: list[str] = []
            selected_now = self._norm_thread_id(info.get("selected"))
            if selected_now:
                queue.append(selected_now)
            for raw in list(job.get("targets") or []):
                nt = self._norm_thread_id(raw)
                if nt and nt not in queue:
                    queue.append(nt)
            for tid in [q for q in queue if q not in rows_now]:
                job.setdefault("skipped", []).append({"id": tid, "error": "нет в списке чатов"})
                log(f"auto-continue: skip {tid} (not in sidebar)")
            queue = [q for q in queue if q in rows_now]
            job["queue"] = queue
            if not queue:
                log("auto-continue: no active chat found")
                self._finish_auto_continue("no-targets")
                return
            log(f"auto-continue: UI ready; queue={queue}")
            job["phase"] = "select"
            job["next_at"] = 0.0
            return

        if phase == "select":
            queue = job.setdefault("queue", [])
            if not queue:
                self._finish_auto_continue("done")
                return
            tid = str(queue[0])
            info = self._cdp_eval_json(cdp, _JS_UI_PROBE, timeout=3.0)
            if info is None or info.get("error"):
                job["next_at"] = t + 0.3
                return
            rows_now = set(str(x) for x in (info.get("row_ids") or []))
            if tid not in rows_now:
                # The sidebar can briefly empty during hot-swap recovery: wait for the row
                # to come back before declaring it gone.
                missing_since = float(job.get("missing_since") or 0.0)
                if not missing_since or job.get("current") != tid:
                    job["current"] = tid
                    job["select_started"] = 0.0
                    job["clicked_at"] = 0.0
                    job["missing_since"] = t
                    job["next_at"] = t + 0.3
                    return
                if t - missing_since < 6.0:
                    job["next_at"] = t + 0.3
                    return
                queue.pop(0)
                job.setdefault("skipped", []).append({"id": tid, "error": "нет в списке чатов"})
                job["current"] = None
                job["missing_since"] = 0.0
                job["select_started"] = 0.0
                job["clicked_at"] = 0.0
                job["next_at"] = 0.0
                log(f"auto-continue: skip {tid} (row gone)")
                return
            job["missing_since"] = 0.0
            if info.get("selected") == tid and info.get("composer"):
                job["current"] = tid
                job["phase"] = "send"
                job["next_at"] = 0.0
                return
            if job.get("current") != tid:
                job["current"] = tid
                job["select_started"] = t
                job["clicked_at"] = 0.0
                job["send_attempts"] = 0
            if t - float(job.get("select_started") or t) > 8.0:
                self._continue_pop_current(job)
                job.setdefault("failed", []).append({"id": tid, "error": "чат не открылся"})
                job["next_at"] = 0.0
                log(f"auto-continue: failed to open {tid}")
                return
            if info.get("selected") != tid:
                if t - float(job.get("clicked_at") or 0.0) >= 2.5:
                    expr = _JS_CLICK_ROW.replace("__TARGET__", json_for_js(tid))
                    res = self._cdp_eval_json(cdp, expr, timeout=3.0)
                    job["clicked_at"] = t
                    log(f"auto-continue: select {tid} -> {res}")
                job["next_at"] = t + 0.25
                return
            # Selected, but the composer has not rendered yet.
            job["next_at"] = t + 0.25
            return

        if phase == "send":
            tid = str(job.get("current") or "")
            if not tid:
                job["phase"] = "select"
                job["next_at"] = 0.0
                return
            expr = _JS_SEND_CONTINUE.replace("__TARGET__", json_for_js(tid)).replace(
                "__TEXT__", json_for_js(str(job.get("text") or "Продолжай"))
            )
            res = self._cdp_eval_json(cdp, expr, timeout=8.0, await_promise=True)
            if res is None:
                job["send_attempts"] = int(job.get("send_attempts") or 0) + 1
                if job["send_attempts"] >= 3:
                    self._continue_pop_current(job)
                    job.setdefault("failed", []).append({"id": tid, "error": "нет ответа от окна"})
                    job["next_at"] = 0.0
                else:
                    job["next_at"] = t + 0.35
                return
            if res.get("ok"):
                job["phase"] = "verify"
                job["sent_at"] = t
                job["next_at"] = t + 0.35
                log(f"auto-continue: clicked send in {tid} (cleared={res.get('cleared')})")
                return
            state = str(res.get("state") or "")
            if state == "streaming":
                self._continue_pop_current(job)
                job.setdefault("skipped", []).append({"id": tid, "error": "уже выполняется"})
                job["next_at"] = 0.0
                log(f"auto-continue: skip {tid} (turn already running)")
                return
            if state in ("not_selected", "no_composer", "no_send_button"):
                job["phase"] = "select"
                job["select_started"] = t
                job["clicked_at"] = 0.0
                job["next_at"] = t + 0.2
                return
            if state == "composer_busy":
                self._continue_pop_current(job)
                job.setdefault("skipped", []).append({"id": tid, "error": "в поле ввода уже есть текст"})
                job["next_at"] = 0.0
                log(f"auto-continue: skip {tid} (composer not empty)")
                return
            job["send_attempts"] = int(job.get("send_attempts") or 0) + 1
            log(f"auto-continue: send in {tid} failed: {res}")
            if job["send_attempts"] >= 2:
                self._continue_pop_current(job)
                job.setdefault("failed", []).append(
                    {"id": tid, "error": str(res.get("label") or state or "ошибка")}
                )
                job["next_at"] = 0.0
            else:
                job["next_at"] = t + 0.35
            return

        if phase == "verify":
            tid = str(job.get("current") or "")
            info = self._cdp_eval_json(cdp, _JS_UI_PROBE, timeout=3.0)
            sent_at = float(job.get("sent_at") or t)
            if info is not None and not info.get("error"):
                button = str(info.get("button") or "").strip().lower()
                composer_present = bool(info.get("composer"))
                cleared = composer_present and not str(info.get("composer_text") or "").strip()
                same = info.get("selected") == tid
                if same and (cleared or button in _STOP_BUTTON_LABELS):
                    self._continue_pop_current(job)
                    job.setdefault("sent", []).append(tid)
                    job["next_at"] = t + 0.25
                    log(f"auto-continue: sent to {tid}")
                    return
            if t - sent_at > 3.0:
                self._continue_pop_current(job)
                job.setdefault("failed", []).append({"id": tid, "error": "сообщение не отправилось"})
                job["next_at"] = t + 0.25
                log(f"auto-continue: verification failed for {tid}")
                return
            job["next_at"] = t + 0.3
            return

        # Unknown phase -> restart planning.
        job["phase"] = "wait"
        job["next_at"] = 0.0

    # ------------------------------------------------------------------ tray / panel controls
    def _eval_ui(self, expr: str) -> None:
        cdp = self.cdp
        if cdp is None:
            self._push_notice("Окно Codex не подключено", "warn")
            return
        try:
            self._locked_eval(cdp, expr, timeout=5)
        except Exception as e:
            log(f"ui eval failed: {e}")

    def toggle_panel(self) -> None:
        self._eval_ui("window.__codexSwitcherTogglePanel && window.__codexSwitcherTogglePanel()")

    def reset_pill_position(self) -> None:
        self._eval_ui("window.__codexSwitcherResetPos && window.__codexSwitcherResetPos()")

    def tray_refresh_usage(self) -> None:
        if self.usage:
            self.usage.force_all_now()
        log("tray: manual usage refresh requested")

    def set_paused(self, value: bool) -> None:
        value = bool(value)
        if value == bool(getattr(self, "paused", False)):
            return
        self.paused = value
        try:
            self.store.update_settings(paused=value)
        except Exception as e:
            log(f"pause: could not save setting: {e}")
        if value:
            if self.cdp is not None:
                try:
                    self._locked_eval(self.cdp, "window.__codexSwitcherDestroy && window.__codexSwitcherDestroy()", timeout=3)
                except Exception:
                    pass
            self._drop_cdp()
            self.no_cdp_since = None
            self.grace_until = 0.0
            self._reset_relaunch_guard()
            log("pause ON: Codex is not launched, relaunched, auto-switched or injected")
            self._push_notice("Пауза: Codex не трогаю — не запускаю и не перезапускаю", "info")
        else:
            self.no_cdp_since = None
            self._reset_relaunch_guard()
            log("pause OFF: management resumed")
            self._push_notice("Пауза снята: снова слежу за Codex", "info")
        self.ui_check_next = 0.0
        self._publish_runtime()
        self._push_state(force=True)

    def set_auto_switch(self, value: bool) -> None:
        self.store.set_auto_switch(bool(value))
        log(f"auto-switch -> {bool(value)}")
        self.ui_check_next = 0.0
        self._push_state(force=True)

    def set_auto_continue(self, value: bool) -> None:
        value = bool(value)
        try:
            self.store.update_settings(auto_continue=value)
        except Exception as e:
            log(f"auto_continue: could not save setting: {e}")
        log(f"auto_continue -> {value}")
        if not value:
            self.continue_job = None
        self.ui_check_next = 0.0
        self._push_state(force=True)

    def set_show_pill(self, value: bool) -> None:
        value = bool(value)
        try:
            self.store.update_settings(show_pill=value)
        except Exception as e:
            log(f"show_pill: could not save setting: {e}")
        log(f"show_pill -> {value}")
        if not value:
            if self.cdp is not None:
                try:
                    self._locked_eval(self.cdp, "window.__codexSwitcherDestroy && window.__codexSwitcherDestroy()", timeout=5)
                except Exception as e:
                    log(f"show_pill: destroy failed: {e}")
        else:
            self.last_sig = None
            self.ui_check_next = 0.0
            if self.cdp is not None:
                try:
                    self._ensure_ui_and_push(time.time())
                except Exception as e:
                    log(f"show_pill: re-inject failed: {e}")

    def show_window(self) -> None:
        cb = self.on_show_window
        if cb is None:
            return
        try:
            cb()
        except Exception as e:
            log(f"show_window failed: {e}")

    def quit_app(self) -> None:
        log("quit requested")
        self.stop()

    def open_login_browser(self) -> bool:
        if self.login is None:
            self._push_notice("Вход уже завершён", "warn")
            return False
        self._stop_inapp()
        self.login_inapp = False
        self.login_manual = False
        self.login_error = None
        try:
            opened = bool(self.login.open_browser())
        except Exception as e:
            log(f"login: open browser failed: {e}")
            opened = False
        if not opened:
            self.login_manual = True
            self.login_hint = "Браузер не открылся — нажмите «Открыть в браузере»"
            self._push_notice("Не удалось открыть браузер — нажмите «Открыть в браузере»", "warn")
            return False
        self.login_hint = "Завершите вход в открытой вкладке браузера"
        self.ui_check_next = 0.0
        self._push_notice("Открываю вход в браузере", "info")
        return True

    def use_browser_login(self) -> bool:
        return self.open_login_browser()

    # ------------------------------------------------------------------ updates
    def check_update(self) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{REPO_SLUG}/releases?per_page=30"
        current = APP_VERSION
        try:
            r = requests.get(
                url,
                timeout=12,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "CodexAccountSwitcher"},
            )
        except Exception as e:
            return {"ok": False, "message": "Не удалось проверить обновления: " + _short_error(e), "current": current}
        if r.status_code == 404:
            return {"ok": True, "current": current, "latest": current, "has_update": False}
        if r.status_code != 200:
            return {"ok": False, "message": f"GitHub ответил {r.status_code}", "current": current}
        try:
            data = r.json()
        except Exception:
            return {"ok": False, "message": "Некорректный ответ GitHub", "current": current}
        if not isinstance(data, list):
            return {"ok": False, "message": "Некорректный ответ GitHub", "current": current}
        best_rel: dict[str, Any] | None = None
        best_key: tuple[int, ...] | None = None
        best_latest = ""
        best_asset: dict[str, Any] | None = None
        for rel in data:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "").strip()
            ver = tag.lstrip("vV")
            if not ver:
                continue
            exe = None
            for a in rel.get("assets") or []:
                if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".exe"):
                    exe = a
                    break
            if exe is None:
                continue
            key = _version_key(ver)
            if best_key is None or key > best_key:
                best_key = key
                best_rel = rel
                best_latest = ver
                best_asset = exe
        if best_rel is None or best_key is None or best_asset is None:
            return {"ok": True, "current": current, "latest": current, "has_update": False}
        tag = str(best_rel.get("tag_name") or "").strip()
        asset_url = str(best_asset.get("browser_download_url") or "")
        asset_name = str(best_asset.get("name") or "")
        has_update = bool(best_latest and best_key > _version_key(current) and asset_url)
        return {
            "ok": True,
            "current": current,
            "latest": best_latest,
            "tag": tag,
            "has_update": has_update,
            "asset_url": asset_url,
            "asset_name": asset_name,
            "html_url": str(best_rel.get("html_url") or ""),
            "notes": str(best_rel.get("body") or "")[:1500],
        }

    def install_update(self, asset_url: str, latest: str, asset_name: str = "") -> dict[str, Any]:
        if not getattr(sys, "frozen", False):
            return {"ok": False, "message": "Автообновление работает только у собранного exe"}
        if not asset_url:
            return {"ok": False, "message": "В релизе нет exe-ассета"}
        target = Path(sys.executable).resolve()
        upd_dir = ROOT / "update"
        upd_dir.mkdir(parents=True, exist_ok=True)
        new_exe = upd_dir / (asset_name or "CodexAccountSwitcher.exe")
        if new_exe.resolve() == target:
            return {"ok": False, "message": "Скачанный файл совпадает с текущим exe"}
        try:
            with requests.get(asset_url, timeout=120, stream=True, headers={"User-Agent": "CodexAccountSwitcher"}) as r:
                r.raise_for_status()
                tmp = new_exe.with_name(new_exe.name + ".part")
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(64 * 1024):
                        if chunk:
                            f.write(chunk)
                os.replace(tmp, new_exe)
        except Exception as e:
            return {"ok": False, "message": "Не удалось скачать обновление: " + _short_error(e)}
        try:
            self._spawn_exe_update(new_exe, target)
        except Exception as e:
            return {"ok": False, "message": "Не удалось запустить обновление: " + _short_error(e)}
        self._push_notice(f"Обновление {latest} установится после перезапуска…", "info")

        def _quit_soon() -> None:
            time.sleep(0.8)
            self.quit_app()

        threading.Thread(target=_quit_soon, daemon=True, name="update-quit").start()
        return {"ok": True, "message": f"Скачано {latest}. Перезапускаю…"}

    def _spawn_exe_update(self, new_exe: Path, target: Path) -> None:
        def _q(p: Path) -> str:
            return str(p).replace("'", "''")

        ps = (
            f"$p={os.getpid()};"
            f"try{{Wait-Process -Id $p -Timeout 40 -ErrorAction SilentlyContinue}}catch{{}};"
            "Start-Sleep -Milliseconds 500;"
            f"Copy-Item -LiteralPath '{_q(new_exe)}' -Destination '{_q(target)}' -Force;"
            f"Start-Process -FilePath '{_q(target)}'"
        )
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )

    def cancel_login(self) -> bool:
        if self.login_cancel_event is None:
            return False
        self.login_cancel_event.set()
        self._stop_inapp()
        self.login_inapp = False
        self.login_manual = False
        log("login cancel requested")
        return True

    def gui_state(self) -> dict[str, Any]:
        """State snapshot for the desktop window: page state + connection/settings details."""
        state = self.build_state()
        try:
            app_running = bool(app_processes())
        except Exception:
            app_running = False
        try:
            manual_port = str(self.store.get_setting("cdp_port_mode", "auto")) == "manual"
        except Exception:
            manual_port = False
        login_url = None
        if self.login is not None:
            login_url = getattr(self.login, "auth_url", None)
        busy = state.get("busy") or {}
        state["connection"] = {
            "attached": self.cdp is not None,
            "app_running": app_running,
            "port": self.port,
            "manual_port": manual_port,
            "ever_attached": bool(getattr(self, "ever_attached", False)),
            "relaunch_hold": bool(getattr(self, "relaunch_hold", False)),
        }
        state["route"] = netfix.route_info()
        state["paused"] = bool(getattr(self, "paused", False))
        state["settings"] = {
            "show_pill": self._show_pill_enabled(),
            "auto_continue": self._auto_continue_enabled(),
            "launch_app_on_start": bool(self.store.get_setting("launch_app_on_start", True)),
            "upstream_proxy": str(self.store.get_setting("upstream_proxy", "") or ""),
            "paused": bool(getattr(self, "paused", False)),
        }
        state["login"] = {
            "active": bool(busy.get("kind") == "login"),
            "url": login_url,
            "inapp": bool(getattr(self, "login_inapp", False) and getattr(self, "inapp", None) is not None),
            "manual": bool(getattr(self, "login_manual", False)),
            "error": getattr(self, "login_error", None) or "",
            "hint": getattr(self, "login_hint", None) or "",
        }
        state["version"] = APP_VERSION
        return state

    def open_codex(self) -> dict[str, Any]:
        """Open/focus Codex. If it runs without CDP, relaunch it once with debug flags."""
        if self.busy is not None:
            return {"ok": False, "message": "Дождитесь завершения текущей операции"}
        if self.cdp is not None:
            ok = focus_app_window()
            log(f"open_codex: already connected; focus={'ok' if ok else 'no-window'}")
            return {"ok": True}
        if getattr(self, "paused", False):
            if app_processes():
                focus_app_window()
                return {"ok": True, "message": "Пауза: Codex не трогаю"}
            return {"ok": False, "message": "Пауза: Codex не запускаю. Сначала снимите паузу."}
        if not self.op_lock.acquire(timeout=2.0):
            return {"ok": False, "message": "Дождитесь завершения текущей операции"}
        try:
            if self.cdp is not None:
                focus_app_window()
                return {"ok": True}
            procs = app_processes()
            if procs and time.time() < self.grace_until:
                # Our own launch is still starting up; do not kill it on an impatient click.
                focus_app_window()
                return {"ok": True, "message": "Codex запускается…"}
            appdir = find_app()
            if not appdir:
                msg = "Codex не найден. Установите приложение Codex или перезапустите патчер."
                self._push_notice(msg, "error")
                log("open_codex: " + msg)
                return {"ok": False, "message": msg}
            self._reset_relaunch_guard()
            if procs:
                self._relaunch_with_debug_port("open_codex: running without CDP")
            else:
                self.grace_until = time.time() + 24.0
                self.no_cdp_since = None
                p = launch_app(appdir, self.port)
                self.last_launch_error = ""
                log(f"open_codex: launched Codex {appdir} pid={p.pid} port={self.port}")
            self.no_cdp_since = None
            self.ui_check_next = 0.0
            return {"ok": True, "message": "Запускаю Codex…"}
        except Exception as e:
            self.last_launch_error = str(e)
            msg = "Не удалось запустить Codex: " + _short_error(e)
            self._push_notice(msg, "error")
            log("open_codex failed: " + traceback.format_exc()[:700])
            return {"ok": False, "message": msg}
        finally:
            try:
                self.op_lock.release()
            except RuntimeError:
                pass

    def _update_tray_tip(self) -> None:
        tray = getattr(self, "tray", None)
        if tray is None:
            return
        try:
            if getattr(self, "paused", False):
                tray.set_tooltip("Codex: ⏸ пауза (Codex не трогаю)")
                return
            state = self.last_state or self.build_state()
            active = next((p for p in state.get("profiles") or [] if p.get("active")), None)
            if active:
                who = active.get("email") or active.get("id") or "аккаунт"
                if active.get("exhausted"):
                    tail = "лимит исчерпан"
                elif active.get("has_usage"):
                    tail = f"осталось {active.get('score', 0)}%"
                else:
                    tail = "лимиты неизвестны"
                tip = f"Codex: {who} — {tail}"
            else:
                tip = "Codex: аккаунт не выбран"
            if not state.get("auto_switch"):
                tip += " · авто выкл"
            tray.set_tooltip(tip)
        except Exception:
            pass

    # ------------------------------------------------------------------ main tick
    def tick(self) -> None:
        t = time.time()
        try:
            if SHOW_WINDOW_FLAG.exists():
                SHOW_WINDOW_FLAG.unlink()
                self.show_window()
        except Exception:
            pass
        lock = getattr(self, "cdp_lock", None)
        if lock is None:
            lock = threading.RLock()
            self.cdp_lock = lock
        with lock:
            if self.cdp is not None:
                try:
                    events = self.cdp.drain()
                    if events:
                        self._process_events(events)
                    self._maybe_finish_switch(t)
                    try:
                        self._step_auto_continue(t)
                    except Exception:
                        log("auto-continue error: " + traceback.format_exc()[:600])
                    if t >= self.ui_check_next:
                        self._ensure_ui_and_push(t)
                        self.ui_check_next = t + 0.6
                except Exception as e:
                    log(f"CDP connection lost: {type(e).__name__}: {str(e)[:120]}")
                    self._drop_cdp()
            else:
                self._maybe_finish_switch(t)
                try:
                    self._step_auto_continue(t)
                except Exception:
                    log("auto-continue error: " + traceback.format_exc()[:600])
                if self.busy is not None and self.busy.get("kind") == "switch":
                    # During a switch wait for the page; never relaunch on our own here.
                    target = pick_page(cdp_targets(self.port, timeout=0.25))
                    if target:
                        self._try_attach(target)
                elif not getattr(self, "paused", False):
                    target = pick_page(cdp_targets(self.port, timeout=0.25))
                    if target:
                        self._try_attach(target)
                    else:
                        self._manage_app_processes(t)
        if t >= self.next_sync:
            try:
                self.sync_active_auth()
            except Exception as e:
                log(f"sync_active_auth error: {e}")
            self.next_sync = t + 4.0
        try:
            self._maybe_auto_switch()
        except Exception:
            log("auto-switch error: " + traceback.format_exc()[:600])
        if self.tray is not None and t >= self.next_tray:
            self._update_tray_tip()
            self.next_tray = t + 2.0

    def run(self) -> None:
        log("=== Codex Account Switcher starting ===")
        try:
            from .tray import Tray

            self.tray = Tray(self)
            self.tray.start()
            log("tray: started")
        except Exception as e:
            self.tray = None
            log(f"tray: unavailable ({e})")
        self.usage = UsageMonitor(self)
        self.usage.start()
        self._publish_runtime()
        self.startup_launch()
        log("manager loop ready")
        try:
            while not self.stop_event.is_set():
                try:
                    self.tick()
                except Exception:
                    log("tick error: " + traceback.format_exc()[:900])
                time.sleep(0.12)
        except KeyboardInterrupt:
            log("manager stopped (Ctrl+C)")
        finally:
            self.stop()

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self.stop_event.set()
        show_cb = self.on_quit_gui
        self.on_quit_gui = None
        if show_cb is not None:
            try:
                show_cb()
            except Exception:
                pass
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
            self.tray = None
        if self.usage:
            self.usage.stop()
        self._drop_cdp()
        try:
            if RUNTIME_FILE.exists():
                data = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
                if int(data.get("pid") or 0) == os.getpid():
                    RUNTIME_FILE.unlink()
        except Exception:
            pass


# ============================================================================ entry point


def _acquire_single_instance() -> Any | None:
    ensure_dirs()
    f = open(INSTANCE_LOCK, "a+b")
    try:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        f.close()
        return None


def _cleanup_old_tmp() -> None:
    try:
        ensure_dirs()
        cutoff = time.time() - 3600
        for p in TMP_DIR.iterdir():
            try:
                if p.is_dir() and (p.name.startswith("login-") or p.name.startswith("refresh-")) and p.stat().st_mtime < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass
    except Exception:
        pass


def main() -> int:
    lock = _acquire_single_instance()
    if lock is None:
        # Second launch: ask the running instance to bring its window up.
        try:
            ensure_dirs()
            SHOW_WINDOW_FLAG.write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        log("another manager instance is already running; asked it to show the window")
        return 0
    try:
        rotate_log_if_large()
        _cleanup_old_tmp()
        try:
            if SHOW_WINDOW_FLAG.exists():
                SHOW_WINDOW_FLAG.unlink()
        except Exception:
            pass
        manager = Manager()
        mgr_thread = threading.Thread(target=manager.run, name="manager", daemon=True)
        mgr_thread.start()
        try:
            from .gui import run_gui

            run_gui(manager)
        except Exception:
            log("gui failed to start: " + traceback.format_exc()[:1200])
        if not manager.stop_event.is_set():
            # GUI unavailable: keep the tray daemon alive until an exit signal.
            log("gui not running; staying in tray-only mode")
            try:
                while not manager.stop_event.wait(0.5):
                    pass
            except KeyboardInterrupt:
                pass
        manager.stop()
        mgr_thread.join(timeout=5.0)
    except Exception:
        log("fatal: " + traceback.format_exc()[:2000])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
