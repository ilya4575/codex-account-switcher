# Codex Account Switcher — offline logic self-test (no live app, network or real profiles touched)

# Language: Python 3.14, Windows 11
# Run: python tools\selftest.py

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import dpapi, manager as manager_mod, store as store_mod, upstream
from app.common import auth_identity, is_chatgpt_auth, profile_id_for

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"{name} failed: {detail}")
    PASS += 1
    print(f"ok  {name}")


def b64(o) -> str:
    return base64.urlsafe_b64encode(json.dumps(o, separators=(",", ":")).encode()).decode().rstrip("=")


def jwt(payload: dict) -> str:
    return b64({"alg": "none", "typ": "JWT"}) + "." + b64(payload) + ".sig"


def synth_auth(account_id: str, email: str, plan: str = "plus", exp: int | None = None) -> dict:
    claims = {
        "email": email,
        "name": email.split("@")[0],
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": "user-" + account_id,
            "chatgpt_plan_type": plan,
        },
        "exp": int(exp if exp is not None else time.time() + 3600),
    }
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": jwt(claims),
            "access_token": jwt(claims),
            "refresh_token": "refresh-" + account_id,
            "account_id": account_id,
        },
        "last_refresh": "2026-12-21T00:00:00Z",
    }


def make_usage(fetched_at: float, windows: list[tuple[str, int, int]], limit_reached: bool = False, plan: str = "plus") -> dict:
    ws = []
    for key, secs, remaining in windows:
        ws.append(
            {
                "key": key,
                "seconds": secs,
                "label": upstream.window_label(secs),
                "used": 100 - remaining,
                "remaining": remaining,
                "reset_at": 1800000000,
                "reset_after": 3600,
            }
        )
    score = min([w["remaining"] for w in ws]) if ws else (0 if limit_reached else 100)
    if limit_reached:
        score = 0
    return {
        "plan": plan,
        "windows": ws,
        "limit_reached": limit_reached,
        "reached_type": "primary_window" if limit_reached else None,
        "score": score,
        "fetched_at": fetched_at,
    }


# --------------------------------------------------------------------------- window labels
def test_window_labels() -> None:
    check("label 5h", upstream.window_label(18000) == "5 ч")
    check("label weekly", upstream.window_label(604800) == "нед.")
    check("label 30d", upstream.window_label(2592000) == "30 дн.")
    check("label 24h", upstream.window_label(86400) == "сутки")
    check("label hours", upstream.window_label(10800) == "3 ч")
    check("label minutes", upstream.window_label(120) == "2 мин")


# --------------------------------------------------------------------------- usage parsing
def test_usage_parsing() -> None:
    plus = {
        "plan_type": "plus",
        "rate_limit": {
            "limit_reached": False,
            "primary_window": {"used_percent": 42.4, "limit_window_seconds": 18000, "reset_after_seconds": 1200, "reset_at": 111},
            "secondary_window": {"used_percent": 10, "limit_window_seconds": 604800, "reset_after_seconds": 100000, "reset_at": 222},
        },
        "rate_limit_reached_type": None,
    }
    u = upstream.usage_to_limits(plus)
    check("plus windows count", len(u["windows"]) == 2, str(u))
    check("plus labels", [w["label"] for w in u["windows"]] == ["5 ч", "нед."])
    check("plus used rounding", [w["used"] for w in u["windows"]] == [42, 10])
    check("plus remaining", [w["remaining"] for w in u["windows"]] == [58, 90])
    check("plus score is min remaining", u["score"] == 58)
    check("plus not exhausted", u["limit_reached"] is False)
    check("plus reset passthrough", u["windows"][0]["reset_at"] == 111 and u["windows"][1]["reset_after"] == 100000)

    free = {
        "plan_type": "free",
        "rate_limit": {
            "limit_reached": False,
            "primary_window": {"used_percent": 0, "limit_window_seconds": 2592000, "reset_after_seconds": 2590495, "reset_at": 333},
            "secondary_window": None,
        },
        "rate_limit_reached_type": None,
    }
    uf = upstream.usage_to_limits(free)
    check("free single 30d window", len(uf["windows"]) == 1 and uf["windows"][0]["label"] == "30 дн." and uf["score"] == 100)
    check("free plan", uf["plan"] == "free")

    # Exhaustion by remaining == 0
    exhausted = {
        "plan_type": "plus",
        "rate_limit": {
            "limit_reached": False,
            "primary_window": {"used_percent": 100, "limit_window_seconds": 18000, "reset_after_seconds": 50, "reset_at": 1},
            "secondary_window": {"used_percent": 20, "limit_window_seconds": 604800, "reset_after_seconds": 50, "reset_at": 2},
        },
        "rate_limit_reached_type": None,
    }
    ue = upstream.usage_to_limits(exhausted)
    check("window at 0 marks exhausted", ue["limit_reached"] is True and ue["score"] == 0)
    check("exhausted keeps windows", len(ue["windows"]) == 2)

    # Exhaustion by limit_reached / rate_limit_reached_type
    reached = {
        "plan_type": "plus",
        "rate_limit": {"limit_reached": False, "primary_window": {"used_percent": 50, "limit_window_seconds": 18000}},
        "rate_limit_reached_type": "primary_window",
    }
    ur = upstream.usage_to_limits(reached)
    check("reached_type marks exhausted", ur["limit_reached"] is True and ur["score"] == 0 and ur["reached_type"] == "primary_window")

    empty = upstream.usage_to_limits({"plan_type": "plus", "rate_limit": {}})
    check("no windows default not exhausted", empty["limit_reached"] is False and empty["score"] == 100 and empty["windows"] == [])


# --------------------------------------------------------------------------- identity / auth
def test_identity() -> None:
    auth = synth_auth("acct-1", "person@example.com", "plus")
    ident = auth_identity(auth)
    check("identity email", ident["email"] == "person@example.com")
    check("identity account", ident["account_id"] == "acct-1")
    check("identity plan", ident["plan"] == "plus")
    check("identity user", ident["user_id"] == "user-acct-1")
    check("chatgpt auth predicate", is_chatgpt_auth(auth) is True)
    check("profile id = account id", profile_id_for(ident, auth) == "acct-1")
    bad = dict(auth)
    bad["auth_mode"] = "apikey"
    check("apikey not chatgpt auth", is_chatgpt_auth(bad) is False)
    check("garbage not auth", is_chatgpt_auth({"auth_mode": "chatgpt", "tokens": None}) is False)

    # Non-expired vs expired expiry reading
    expired = synth_auth("acct-2", "x@example.com", exp=100)
    check("expired access_exp parsed", auth_identity(expired)["access_exp"] == 100)


# --------------------------------------------------------------------------- dpapi
def test_dpapi() -> None:
    plain = b'{"tokens":{"access_token":"secret-value"}}'
    enc = dpapi.protect(plain)
    check("dpapi ciphertext differs", enc != plain and len(enc) > len(plain))
    check("dpapi roundtrip", dpapi.unprotect(enc) == plain)
    try:
        dpapi.unprotect(enc[:-3] + bytes([enc[-3] ^ 0xFF]) + enc[-2:])
        tampered_ok = False
    except Exception:
        tampered_ok = True
    check("dpapi tamper rejected", tampered_ok)


# --------------------------------------------------------------------------- store
def test_store() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="dd-selftest-"))
    old_store_dir = store_mod.PROFILES_DIR
    old_auth_path = store_mod.AUTH_PATH
    try:
        store_mod.PROFILES_DIR = tmp / "profiles"
        store_mod.AUTH_PATH = tmp / "missing-auth.json"
        store_mod.PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        st = store_mod.ProfileStore(path=tmp / "profiles.json")
        check("empty store starts empty", st.profiles() == [] and st.active_id is None and st.auto_switch is True)

        a = synth_auth("acct-a", "a@example.com", "free")
        b = synth_auth("acct-b", "b@example.com", "plus")
        pa = st.upsert_auth(a, source="oauth")
        pb = st.upsert_auth(b, source="oauth")
        check("store upsert ids", pa == "acct-a" and pb == "acct-b")
        check("first upsert becomes active", st.active_id == "acct-a")
        check("store has two profiles", [p["email"] for p in st.profiles()] == ["a@example.com", "b@example.com"])
        check("store blob encrypted at rest", (store_mod.PROFILES_DIR / "acct-a.bin").read_bytes()[:4] != b'{"to')
        got = st.get_auth("acct-a")
        check("store auth roundtrip", bool(got) and got["tokens"]["account_id"] == "acct-a" and got["tokens"]["refresh_token"] == "refresh-acct-a")

        st.set_active(pb)
        check("set_active", st.active_id == "acct-b")
        st.set_auto_switch(False)
        check("auto_switch off persists", st.auto_switch is False)
        st.set_auto_switch(True)
        check(
            "auto_continue default on",
            st.get_setting("auto_continue") is True and st.get_setting("continue_text") == "Продолжай",
        )
        st.update_settings(auto_continue=False, continue_text="Дальше")
        check(
            "auto_continue setting updates",
            st.get_setting("auto_continue") is False and st.get_setting("continue_text") == "Дальше",
        )
        st.update_settings(auto_continue=True, continue_text="Продолжай")

        usage = make_usage(100.0, [("primary_window", 18000, 70), ("secondary_window", 604800, 40)])
        st.update_usage(pb, usage, None)
        prof_b = st.get_profile(pb)
        check("update_usage stored", prof_b["usage"]["score"] == 40 and prof_b["usage_error"] is None)
        check("usage updates plan", prof_b["plan"] == "plus")

        st.update_usage(pb, None, "таймаут сети")
        prof_b = st.get_profile(pb)
        check("usage error keeps last usage", prof_b["usage"]["score"] == 40 and prof_b["usage_error"] == "таймаут сети")

        # Re-upsert must not blank known usage
        st.upsert_auth(synth_auth("acct-b", "b@example.com", "plus"), source="refresh")
        prof_b = st.get_profile(pb)
        check("token update preserves usage", prof_b["usage"]["score"] == 40 and prof_b["usage_error"] is None)

        # Reload from disk
        st2 = store_mod.ProfileStore(path=tmp / "profiles.json")
        check("reload persists active/auto/profiles", st2.active_id == "acct-b" and st2.auto_switch is True and len(st2.profiles()) == 2)
        check("reload auth decrypts", st2.get_auth("acct-b")["tokens"]["account_id"] == "acct-b")

        st2.delete_profile("acct-b")
        check("delete active falls back", st2.active_id == "acct-a" and len(st2.profiles()) == 1)
        check("delete removes blob", not (store_mod.PROFILES_DIR / "acct-b.bin").exists())

        # 100-account cap
        st3 = store_mod.ProfileStore(path=tmp / "cap.json")
        for i in range(100):
            st3.upsert_auth(synth_auth(f"cap-{i}", f"cap{i}@example.com"))
        check("cap allows 100", len(st3.profiles()) == 100)
        try:
            st3.upsert_auth(synth_auth("cap-overflow", "over@example.com"))
            capped = False
        except store_mod.StoreError:
            capped = True
        check("cap rejects 101st", capped)
        check("updating existing at cap allowed", st3.upsert_auth(synth_auth("cap-0", "cap0@example.com")) == "cap-0")
    finally:
        store_mod.PROFILES_DIR = old_store_dir
        store_mod.AUTH_PATH = old_auth_path
        try:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


# --------------------------------------------------------------------------- manager state + auto-switch
class StubStore:
    def __init__(self, profiles: list[dict], active_id: str | None, auto: bool = True):
        self._profiles = profiles
        self.active_id = active_id
        self.auto_switch = auto
        self.settings = {
            "show_pill": True,
            "cdp_port_mode": "auto",
            "launch_app_on_start": True,
            "debug_port": 0,
        }
        self.notice = None

    def get_setting(self, key: str, default=None):
        return self.settings.get(key, default)

    def update_settings(self, **fields) -> None:
        self.settings.update(fields)

    def set_auto_switch(self, value: bool) -> None:
        self.auto_switch = bool(value)

    def profiles(self) -> list[dict]:
        return [dict(p) for p in self._profiles]

    def get_profile(self, pid: str):
        for p in self._profiles:
            if p["id"] == pid:
                return dict(p)
        return None

    def find_by_account(self, account_id: str):
        for p in self._profiles:
            if p.get("account_id") == account_id or p["id"] == account_id:
                return dict(p)
        return None

    def set_active(self, pid: str) -> None:
        self.active_id = pid


def bare_manager(store: StubStore):
    m = object.__new__(manager_mod.Manager)
    m.store = store
    m.busy = None
    m.busy_lock = threading.RLock()
    m.notice = None
    m.notice_lock = threading.RLock()
    m.cdp = object()
    m.op_lock = threading.Lock()
    m.cdp_lock = threading.RLock()
    m.continue_targets = []
    m.continue_job = None
    m.auto_marker = None
    m.last_no_candidate_notice = 0.0
    m.notice_seq = 0
    m.ui_check_next = 0.0
    m.usage = None
    m.port = 9333
    m.ever_attached = False
    m.login = None
    m.login_cancel_event = None
    m.inapp = None
    m.login_credentials = None
    m.login_inapp = False
    m.login_manual = False
    m.login_error = None
    m.login_hint = ""
    m.tray = None
    m.gui = None
    m.last_state = None
    m._last_reconcile_warn = ""
    m._stopping = False
    m.stop_event = threading.Event()
    return m


def prof(pid: str, email: str, usage: dict | None, added_at: float = 1.0) -> dict:
    return {
        "id": pid,
        "email": email,
        "name": "",
        "plan": (usage or {}).get("plan") or "plus",
        "windows": [],
        "has_usage": usage is not None,
        "usage": usage,
        "usage_error": None,
        "added_at": added_at,
    }


def test_build_state() -> None:
    profiles = [
        prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 40), ("secondary_window", 604800, 70)]), added_at=1),
        prof("b", "b@example.com", make_usage(10.0, [("primary_window", 18000, 58), ("secondary_window", 604800, 90)]), added_at=2),
        prof("c", "c@example.com", None, added_at=3),
        prof("d", "d@example.com", make_usage(10.0, [("primary_window", 18000, 0)], limit_reached=True), added_at=4),
    ]
    st = StubStore(profiles, "a")
    m = bare_manager(st)
    state = m.build_state()
    by_id = {e["id"]: e for e in state["profiles"]}
    check("state active flag", by_id["a"]["active"] is True and by_id["b"]["active"] is False)
    check("state windows mapped", [w["label"] for w in by_id["a"]["windows"]] == ["5 ч", "нед."])
    check("state exhausted flagged", by_id["d"]["exhausted"] is True and by_id["a"]["exhausted"] is False)
    check("state best picks highest score", state["best_id"] == "b" and by_id["b"]["best"] is True and sum(1 for e in state["profiles"] if e["best"]) == 1)
    check("state no-usage profile", by_id["c"]["has_usage"] is False and by_id["c"]["score"] is None)
    check("state counts", state["count"] == 4 and state["max_accounts"] == 100)
    check("state auto_continue default on", state["auto_continue"] is True)
    st.update_settings(auto_continue=False)
    check("state auto_continue reflects setting", m.build_state()["auto_continue"] is False)
    st.update_settings(auto_continue=True)
    check("plan label free/paid", manager_mod._plan_label("free") == "Free" and manager_mod._plan_label("plus") == "Plus" and manager_mod._plan_label("") == "—")

    # Tie: active wins
    st_tie = StubStore(
        [
            prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 70)])),
            prof("b", "b@example.com", make_usage(10.0, [("primary_window", 18000, 70)])),
        ],
        "a",
    )
    check("state tie prefers active", bare_manager(st_tie).build_state()["best_id"] == "a")

    # All exhausted / zero scores -> no best badge
    st_zero = StubStore(
        [
            prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 0)], limit_reached=True)),
            prof("b", "b@example.com", make_usage(10.0, [("primary_window", 18000, 0)], limit_reached=True)),
        ],
        "a",
    )
    check("state no best when all empty", bare_manager(st_zero).build_state()["best_id"] is None)

    # Single account never gets "best" (nothing to switch to)
    st_one = StubStore([prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 80)]))], "a")
    check("state single profile no best", bare_manager(st_one).build_state()["best_id"] is None)

    # Signature ignores server_now and catches real changes
    s1 = m.build_state()
    s2 = dict(s1)
    s2["server_now"] = s1["server_now"] + 12345.0
    check("state sig ignores server_now", manager_mod.Manager._state_sig(s1) == manager_mod.Manager._state_sig(s2))
    s3 = dict(s1)
    s3["auto_switch"] = not s1["auto_switch"]
    check("state sig detects changes", manager_mod.Manager._state_sig(s1) != manager_mod.Manager._state_sig(s3))


def test_auto_switch() -> None:
    # Active exhausted, two healthy candidates -> highest score wins, marker prevents loop.
    active_used = make_usage(100.0, [("primary_window", 18000, 0)], limit_reached=True)
    b_used = make_usage(100.0, [("primary_window", 18000, 58), ("secondary_window", 604800, 90)])
    c_used = make_usage(100.0, [("primary_window", 18000, 72), ("secondary_window", 604800, 65)])
    d_used = make_usage(100.0, [("primary_window", 18000, 0)], limit_reached=True)
    st = StubStore(
        [
            prof("a", "a@example.com", active_used),
            prof("b", "b@example.com", b_used),
            prof("c", "c@example.com", c_used),
            prof("d", "d@example.com", d_used),
            prof("e", "e@example.com", None),
        ],
        "a",
        auto=True,
    )
    m = bare_manager(st)
    calls: list[tuple[str, str]] = []
    notices: list[tuple[str, str]] = []
    m.request_switch = lambda pid, reason="manual": calls.append((pid, reason))
    m._push_notice = lambda text, level="info": notices.append((text, level))
    m._maybe_auto_switch()
    check("auto picks highest score", calls == [("c", "auto")], str(calls))
    check("auto notice mentions both emails", bool(notices) and "a@example.com" in notices[0][0] and "c@example.com" in notices[0][0], str(notices))
    check("auto notice level warn", notices and notices[0][1] == "warn")
    m._maybe_auto_switch()
    check("auto marker prevents repeat", calls == [("c", "auto")])

    # Toggle off -> no switch even if marker cleared
    st2 = StubStore(
        [
            prof("a", "a@example.com", active_used),
            prof("b", "b@example.com", b_used),
        ],
        "a",
        auto=False,
    )
    m2 = bare_manager(st2)
    calls2: list[tuple[str, str]] = []
    m2.request_switch = lambda pid, reason="manual": calls2.append((pid, reason))
    m2._push_notice = lambda text, level="info": None
    m2._maybe_auto_switch()
    check("auto disabled does nothing", calls2 == [])

    # Active not exhausted -> nothing
    st3 = StubStore(
        [
            prof("a", "a@example.com", make_usage(100.0, [("primary_window", 18000, 50)])),
            prof("b", "b@example.com", b_used),
        ],
        "a",
        auto=True,
    )
    m3 = bare_manager(st3)
    calls3: list[tuple[str, str]] = []
    m3.request_switch = lambda pid, reason="manual": calls3.append((pid, reason))
    m3._push_notice = lambda text, level="info": None
    m3._maybe_auto_switch()
    check("healthy active not switched", calls3 == [])

    # No candidates -> warn once, no switch; retry within 45 s stays quiet
    st4 = StubStore(
        [
            prof("a", "a@example.com", active_used),
            prof("d", "d@example.com", d_used),
            prof("e", "e@example.com", None),
        ],
        "a",
        auto=True,
    )
    m4 = bare_manager(st4)
    calls4: list[tuple[str, str]] = []
    notices4: list[tuple[str, str]] = []
    m4.request_switch = lambda pid, reason="manual": calls4.append((pid, reason))
    m4._push_notice = lambda text, level="info": notices4.append((text, level))
    m4._maybe_auto_switch()
    check("no candidate no switch", calls4 == [])
    check("no candidate warns", len(notices4) == 1 and notices4[0][1] == "warn", str(notices4))
    m4._maybe_auto_switch()
    check("no-candidate notice throttled", len(notices4) == 1)

    # Busy or detached -> nothing
    m5 = bare_manager(
        StubStore([prof("a", "a@example.com", active_used), prof("b", "b@example.com", b_used)], "a", auto=True)
    )
    m5.cdp = None
    calls5: list[tuple[str, str]] = []
    m5.request_switch = lambda pid, reason="manual": calls5.append((pid, reason))
    m5._push_notice = lambda text, level="info": None
    m5._maybe_auto_switch()
    check("detached manager no auto-switch", calls5 == [])


# --------------------------------------------------------------------------- auto-continue after switch
class FakeContinueCDP:
    """Scripted Codex renderer stand-in for the auto-continue state machine."""

    _STR = r'("(?:[^"\\]|\\.)*")'

    def __init__(self, rows=None, selected=None, composer=True, button="Возобновить", composer_text=""):
        self.rows = list(rows or [])
        self.selected = selected
        self.composer = composer
        self.button = button
        self.composer_text = composer_text
        self.streaming: set[str] = set()
        self.clicks: list[str] = []
        self.sends: list[tuple[str, str]] = []
        self.evals: list[str] = []

    def _probe(self) -> dict:
        streaming = self.selected in self.streaming
        btn = "Остановить" if streaming else self.button
        text = "" if streaming else self.composer_text
        return {
            "rows": len(self.rows),
            "row_ids": list(self.rows),
            "selected": self.selected,
            "composer": bool(self.composer),
            "composer_text": text,
            "button": btn,
            "button_disabled": btn not in ("Отправить", "Остановить"),
        }

    def evaluate(self, expr: str, await_promise: bool = False, timeout: float = 12.0):
        self.evals.append(expr)
        if expr == manager_mod._JS_CAPTURE_SELECTED:
            return json.dumps({"selected": self.selected, "rows": len(self.rows)})
        if expr == manager_mod._JS_UI_PROBE:
            return json.dumps(self._probe())
        if "execCommand" in expr:
            m = re.search(r"var TARGET = " + self._STR + r", TEXT = " + self._STR + r";", expr)
            if not m:
                return json.dumps({"ok": False, "state": "js_error", "error": "parse"})
            tid, text = json.loads(m.group(1)), json.loads(m.group(2))
            if self.selected != tid:
                return json.dumps({"ok": False, "state": "not_selected", "selected": self.selected})
            if not self.composer:
                return json.dumps({"ok": False, "state": "no_composer"})
            if self.composer_text:
                return json.dumps({"ok": False, "state": "composer_busy", "text": self.composer_text})
            if tid in self.streaming:
                return json.dumps({"ok": False, "state": "streaming", "label": "Остановить"})
            self.sends.append((tid, text))
            self.streaming.add(tid)
            self.composer_text = ""
            return json.dumps({"ok": True, "state": "clicked", "cleared": True})
        if "row.click" in expr:
            m = re.search(r"var TARGET = " + self._STR + r";", expr)
            if not m:
                return json.dumps({"ok": False, "state": "js_error", "error": "parse"})
            tid = json.loads(m.group(1))
            self.clicks.append(tid)
            if tid in self.rows:
                self.selected = tid
                self.composer_text = ""
                return json.dumps({"ok": True})
            return json.dumps({"ok": False, "state": "row_missing"})
        return json.dumps({"ok": False, "state": "js_error", "error": "unknown expr"})


def _drive_continue(m, t0: float | None = None, steps: int = 500, dt: float = 0.1) -> float:
    t = time.time() if t0 is None else t0
    for _ in range(steps):
        if m.continue_job is None:
            break
        m._step_auto_continue(t)
        t += dt
    return t


def test_auto_continue() -> None:
    import shutil

    tmp = Path(tempfile.mkdtemp(prefix="dd-selftest-cont-"))
    db = tmp / "codex.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE active_chat_turns (profile TEXT NOT NULL, account_id TEXT NOT NULL, user_id TEXT NOT NULL, "
        "thread_id TEXT NOT NULL, launch_id TEXT NOT NULL, observed_at_ms INTEGER NOT NULL, "
        "PRIMARY KEY (profile, account_id, user_id, thread_id)) WITHOUT ROWID"
    )
    con.execute("INSERT INTO active_chat_turns VALUES ('p','a','u','run-1','l1',20)")
    con.execute("INSERT INTO active_chat_turns VALUES ('p','a','u','run-2','l1',10)")
    con.commit()
    con.close()
    old_db = manager_mod.ACTIVE_TURNS_DB
    manager_mod.ACTIVE_TURNS_DB = db

    def make_store(**settings) -> StubStore:
        s = StubStore(
            [
                prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 40)])),
                prof("b", "b@example.com", make_usage(10.0, [("primary_window", 18000, 70)])),
            ],
            "a",
        )
        s.update_settings(**settings)
        return s

    try:
        # ---- capture: selected DOM chat first, then in-progress turns from SQLite
        st = make_store()
        cdp = FakeContinueCDP(rows=["open-1", "run-1", "run-2"], selected="open-1")
        m = bare_manager(st)
        m.cdp = cdp
        got = m._capture_continue_targets()
        check("auto-continue capture selected first then active turns", got == ["open-1", "run-1", "run-2"], str(got))
        cdp2 = FakeContinueCDP(rows=["run-1"], selected="run-1")
        m.cdp = cdp2
        got2 = m._capture_continue_targets()
        check("auto-continue capture dedupes selected/active", got2 == ["run-1", "run-2"], str(got2))
        m.cdp = None
        got3 = m._capture_continue_targets()
        check("auto-continue capture without CDP uses active turns", got3 == ["run-1", "run-2"], str(got3))
        check("thread id normalization strips host prefix", manager_mod.Manager._norm_thread_id("local:abc-1") == "abc-1")

        # ---- full state machine: selected chat + second running chat
        cdp = FakeContinueCDP(rows=["open-1", "run-1"], selected="open-1")
        m = bare_manager(make_store())
        m.cdp = cdp
        notices: list[tuple[str, str]] = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["open-1", "run-1"]
        m._start_auto_continue("manual")
        check(
            "auto-continue job scheduled",
            m.continue_job is not None and m.continue_job["phase"] == "wait" and m.continue_targets == [],
        )
        _drive_continue(m)
        check("auto-continue job finishes", m.continue_job is None)
        check(
            "auto-continue sends to selected and running chats",
            cdp.sends == [("open-1", "Продолжай"), ("run-1", "Продолжай")],
            str(cdp.sends),
        )
        check("auto-continue clicks the other chat row", cdp.clicks == ["run-1"], str(cdp.clicks))
        check(
            "auto-continue success notice",
            bool(notices) and "2 чата" in notices[-1][0] and notices[-1][1] == "good",
            str(notices),
        )

        # ---- empty target list discovers the currently open chat after UI returns
        cdp = FakeContinueCDP(rows=["sel-9", "other"], selected="sel-9")
        m = bare_manager(make_store(continue_text="Дальше"))
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = []
        m._start_auto_continue("auto")
        _drive_continue(m)
        check("auto-continue uses custom text and discovers selected chat", cdp.sends == [("sel-9", "Дальше")], str(cdp.sends))
        check("auto-continue notice uses custom text", bool(notices) and "«Дальше»" in notices[-1][0], str(notices))

        # ---- already streaming chat is skipped, no duplicate send
        cdp = FakeContinueCDP(rows=["busy-1"], selected="busy-1")
        cdp.streaming.add("busy-1")
        m = bare_manager(make_store())
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["busy-1"]
        m._start_auto_continue("manual")
        job = m.continue_job
        _drive_continue(m)
        check(
            "auto-continue skips a chat with a running turn",
            m.continue_job is None
            and cdp.sends == []
            and job is not None
            and job["skipped"]
            and job["skipped"][0]["id"] == "busy-1"
            and notices == [],
            str(job),
        )

        # ---- composer with an existing draft is left untouched
        cdp = FakeContinueCDP(rows=["draft-1"], selected="draft-1", composer_text="черновик")
        m = bare_manager(make_store())
        m.cdp = cdp
        m._push_notice = lambda text, level="info": None
        m.continue_targets = ["draft-1"]
        m._start_auto_continue("manual")
        job = m.continue_job
        _drive_continue(m)
        check(
            "auto-continue does not overwrite a draft",
            cdp.sends == [] and job is not None and job["skipped"] and job["skipped"][0]["id"] == "draft-1",
            str(job),
        )

        # ---- setting off -> no job, no CDP calls
        cdp = FakeContinueCDP(rows=["x"], selected="x")
        m = bare_manager(make_store(auto_continue=False))
        m.cdp = cdp
        m.continue_targets = ["x"]
        m._start_auto_continue("auto")
        check(
            "auto-continue disabled does nothing",
            m.continue_job is None and cdp.evals == [] and m.continue_targets == [],
        )

        # ---- hot swap UI not back yet -> waits while polling, then times out cleanly
        cdp = FakeContinueCDP(rows=[], selected=None, composer=False)
        m = bare_manager(make_store())
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["ghost"]
        m._start_auto_continue("auto")
        job = m.continue_job
        assert job is not None
        job["ready_deadline"] = time.time() + 0.5
        _drive_continue(m, steps=100)
        check(
            "auto-continue waits for UI then fails without sending",
            m.continue_job is None
            and cdp.sends == []
            and len(cdp.evals) >= 2
            and notices
            and notices[-1][1] == "warn"
            and "не готово" in notices[-1][0],
            str(notices),
        )

        # ---- UI returns after a few empty polls (hot-swap recovery)
        cdp = FakeContinueCDP(rows=[], selected=None, composer=False)
        m = bare_manager(make_store())
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["rec-1"]
        m._start_auto_continue("manual")
        t = time.time()
        for _ in range(4):
            m._step_auto_continue(t)
            t += 0.3
        checks_before = len(cdp.evals)
        cdp.rows, cdp.selected, cdp.composer = ["rec-1"], "rec-1", True
        _drive_continue(m, t0=t, steps=200)
        check(
            "auto-continue recovers when UI repopulates",
            checks_before >= 4 and cdp.sends == [("rec-1", "Продолжай")] and m.continue_job is None,
            str(cdp.sends),
        )

        # ---- switch finish hook starts auto-continue with the switch reason
        cdp = FakeContinueCDP(rows=["open-1"], selected="open-1")
        m = bare_manager(make_store())
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["open-1"]
        m._set_busy(
            {
                "kind": "switch",
                "reason": "auto",
                "text": "Переключаю…",
                "started": time.time(),
                "deadline": time.time() + 40,
            }
        )
        m.pending_switch_notice = {"text": "Аккаунт переключён: b@example.com", "level": "good"}
        m.switch_finish = ("hot_ready", time.time() - 1.0)
        m._maybe_finish_switch(time.time())
        check(
            "switch finish clears busy and starts auto-continue",
            m.busy is None
            and m.continue_job is not None
            and m.continue_job["reason"] == "auto"
            and m.continue_job["targets"] == ["open-1"]
            and notices
            and "b@example.com" in notices[0][0],
            str(m.continue_job),
        )
        _drive_continue(m)
        check(
            "auto-continue runs after switch finish hook",
            cdp.sends == [("open-1", "Продолжай")] and m.continue_job is None,
            str(cdp.sends),
        )

        # ---- unfinished switch (no finish hook) never starts a job
        m2 = bare_manager(make_store())
        m2.cdp = FakeContinueCDP(rows=["open-1"], selected="open-1")
        m2.continue_targets = ["open-1"]
        m2._set_busy(
            {
                "kind": "switch",
                "reason": "manual",
                "text": "Переключаю…",
                "started": time.time(),
                "deadline": time.time() + 40,
            }
        )
        m2.pending_switch_notice = {"text": "…", "level": "good"}
        m2.switch_finish = ("hot_ready", time.time() + 30.0)
        m2._maybe_finish_switch(time.time())
        check(
            "auto-continue not started before switch completes",
            m2.continue_job is None and len(m2.continue_targets) == 1,
        )

        # ---- pause cancels the queued job silently
        cdp = FakeContinueCDP(rows=["p-1"], selected="p-1")
        m = bare_manager(make_store())
        m.cdp = cdp
        notices = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        m.continue_targets = ["p-1"]
        m._start_auto_continue("manual")
        m.paused = True
        _drive_continue(m)
        check("pause cancels auto-continue silently", m.continue_job is None and cdp.sends == [] and notices == [])
        m.paused = False

        # ---- toggling off cancels an in-flight job
        cdp = FakeContinueCDP(rows=["t-1"], selected="t-1")
        st = make_store()
        m = bare_manager(st)
        m.cdp = cdp
        m.continue_targets = ["t-1"]
        m._start_auto_continue("manual")
        m.set_auto_continue(False)
        check(
            "turning auto-continue off cancels active job",
            m.continue_job is None and st.get_setting("auto_continue") is False and cdp.sends == [],
        )
    finally:
        manager_mod.ACTIVE_TURNS_DB = old_db
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


# --------------------------------------------------------------------------- token expiry guard + helper paths
def test_expired_guard() -> None:
    old = synth_auth("acct-old", "old@example.com", exp=int(time.time()) - 60)

    class ExpiredStore:
        def get_auth(self, pid):
            return old

    try:
        upstream.check_profile_usage("acct-old", store=ExpiredStore(), allow_refresh=False)
        raised = False
    except upstream.TokenExpired:
        raised = True
    except Exception:
        raised = False
    check("expired active token needs app refresh (no refresh attempt)", raised)


def test_login_error_path() -> None:
    """Regression: a failing account/login/start used to deadlock on its own non-reentrant lock."""
    import shutil

    tmp = Path(tempfile.mkdtemp(prefix="dd-login-"))
    old_tmp = upstream.TMP_DIR
    old_server = upstream.AppServer

    class FailingServer:
        closed = False

        def __init__(self, home, exe=None):
            self.home = Path(home)

        def initialize(self) -> None:
            pass

        def send(self, method, params=None, timeout=25.0):
            return {"error": {"message": "boom"}}

        def close(self) -> None:
            FailingServer.closed = True

    upstream.TMP_DIR = tmp
    upstream.AppServer = FailingServer
    try:
        login = upstream.ChatGptLogin()
        result: dict[str, str] = {}

        def run() -> None:
            try:
                login.start()
            except upstream.UpstreamError as e:
                result["error"] = str(e)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(3.0)
        check("login start error returns without deadlock", not worker.is_alive())
        check("login start error is reported", "login/start" in result.get("error", ""), str(result))
        check("login start error closes server", FailingServer.closed is True)
        acquired = login._lock.acquire(timeout=0.5)
        check("login lock released after error", acquired)
        if acquired:
            login._lock.release()
        check("login start error removes temp home", not any(tmp.iterdir()))
        check("login start error leaves no server", login.server is None and login.home is None)
    finally:
        upstream.TMP_DIR = old_tmp
        upstream.AppServer = old_server
        shutil.rmtree(tmp, ignore_errors=True)


def test_windowless_login() -> None:
    m = bare_manager(StubStore([], None))
    m.login_inapp = True
    m.login_manual = False
    m.login_error = None
    m.login_hint = ""
    m.ui_check_next = 0.0
    m.busy = {"kind": "login", "text": "Вход в аккаунт в фоне…"}

    class DummyInapp:
        closed = 0

        def close(self):
            self.closed += 1

    class DummyLogin:
        auth_url = "https://auth.openai.com/x"
        opened = 0
        result = True

        def open_browser(self):
            self.opened += 1
            return self.result

    class DummyTray:
        def __init__(self):
            self.notes = []

        def notify(self, text, level="info"):
            self.notes.append((text, level))

    inapp = DummyInapp()
    login = DummyLogin()
    tray = DummyTray()
    m.inapp = inapp
    m.login = login
    m.tray = tray
    gs = m.gui_state()
    check(
        "windowless login state exposes inapp status",
        gs["login"]["active"] and gs["login"]["inapp"] and not gs["login"]["manual"],
        str(gs["login"]),
    )

    # Manual-required event: close the headless browser and auto-open the real browser.
    m._on_inapp_event("captcha", None)
    check("captcha closes headless browser", inapp.closed == 1 and m.inapp is None and not m.login_inapp)
    check(
        "captcha auto-opens real browser",
        login.opened == 1 and m.login_manual is False and "открыт в браузере" in m.login_hint,
        f"opened={login.opened} manual={m.login_manual} hint={m.login_hint}",
    )
    check(
        "manual step pushes notice with browser hint",
        bool(m.notice) and "браузере" in m.notice["text"] and m.notice["level"] == "warn",
        str(m.notice),
    )
    check("manual step notifies tray", bool(tray.notes) and tray.notes[-1][1] == "warn", str(tray.notes))
    notes_before = len(tray.notes)
    notice_before = dict(m.notice)
    m._on_inapp_event("phone_ready", "+10000000000")
    check(
        "stale events ignored after fallback",
        len(tray.notes) == notes_before and m.notice == notice_before and m.login_manual is False,
    )
    gs = m.gui_state()
    check(
        "fallback state visible to gui",
        not gs["login"]["manual"] and not gs["login"]["inapp"] and bool(gs["login"]["url"]) and "браузере" in gs["login"]["hint"],
        str(gs["login"]),
    )

    # Browser cannot open: keep login alive and show the manual button.
    login.result = False
    fail_inapp = DummyInapp()
    m.inapp = fail_inapp
    m.login_inapp = True
    opened_before = login.opened
    m._on_inapp_event("google_blocked", None)
    check("failed browser fallback closes headless", fail_inapp.closed == 1 and m.inapp is None and not m.login_inapp)
    check(
        "failed browser fallback switches to manual",
        login.opened == opened_before + 1 and m.login_manual is True and "Открыть в браузере" in m.login_hint,
        f"{login.opened} {m.login_manual} {m.login_hint}",
    )
    check(
        "failed browser fallback warns",
        bool(m.notice) and m.notice["level"] == "warn" and "Открыть в браузере" in m.notice["text"],
        str(m.notice),
    )
    gs = m.gui_state()
    check("manual state visible to gui", gs["login"]["manual"] and not gs["login"]["inapp"] and bool(gs["login"]["url"]))
    login.result = True
    opened_before = login.opened
    ok = m.use_browser_login()
    check("manual button opens browser", ok is True and login.opened == opened_before + 1 and m.login_manual is False)

    # Error event: surface the error and auto-open the real browser.
    err_inapp = DummyInapp()
    m.inapp = err_inapp
    m.login_inapp = True
    m.login_manual = False
    m.login_error = None
    m.busy = {"kind": "login", "text": "Вход в аккаунт в фоне…"}
    opened_before = login.opened
    m._on_inapp_event("error", "фоновый браузер не запустился")
    check(
        "headless error auto-opens browser",
        err_inapp.closed == 1
        and m.inapp is None
        and not m.login_inapp
        and not m.login_manual
        and login.opened == opened_before + 1
        and "не запустился" in (m.login_error or "")
        and "открыт в браузере" in m.login_hint,
        f"{m.login_manual} {m.login_error} {m.login_hint}",
    )
    check(
        "headless error notifies tray as error",
        bool(tray.notes) and tray.notes[-1][1] == "error" and "браузере" in m.notice["text"],
        str(tray.notes[-1:]),
    )
    gs = m.gui_state()
    check("error state visible to gui", not gs["login"]["manual"] and bool(gs["login"]["error"]) and not gs["login"]["inapp"])

    # Error event when no browser can be opened: manual fallback keeps the error text.
    login.result = False
    err2 = DummyInapp()
    m.inapp = err2
    m.login_inapp = True
    m.login_manual = False
    m.login_error = None
    m._on_inapp_event("error", "сбой входа")
    check(
        "headless error without browser becomes manual",
        err2.closed == 1
        and m.login_manual is True
        and "сбой входа" in (m.login_error or "")
        and "Открыть в браузере" in m.login_hint,
        f"{m.login_manual} {m.login_error} {m.login_hint}",
    )

    m.inapp = DummyInapp()
    m.login_inapp = True
    ev = threading.Event()
    m.login_cancel_event = ev
    check(
        "cancel closes windowless login",
        m.cancel_login() is True and ev.is_set() and m.inapp is None and not m.login_inapp,
    )


def test_default_login_flow() -> None:
    class FakeBrowserLogin:
        instances: list = []

        def __init__(self):
            self.auth_url = None
            self.opened = 0
            self.closed = False
            self.waiting = threading.Event()
            self.release = threading.Event()
            FakeBrowserLogin.instances.append(self)

        def start(self):
            self.auth_url = "https://auth.openai.com/oauth"
            return self.auth_url

        def open_browser(self):
            self.opened += 1
            return True

        def wait(self, timeout=0, cancel_event=None):
            self.waiting.set()
            self.release.wait(3.0)
            return None

        def close(self):
            self.closed = True

    class FakeBrokenBrowserLogin(FakeBrowserLogin):
        instances: list = []

        def open_browser(self):
            self.opened += 1
            return False

    class FakeInAppBoom:
        def __init__(self, *a, **k):
            raise RuntimeError("headless start failed")

    def wait_done(mgr, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline and (mgr.busy is not None or mgr.login is not None):
            time.sleep(0.02)

    orig_cls = manager_mod.ChatGptLogin
    orig_inapp = manager_mod.InAppLogin
    try:
        # Default button flow: no credentials -> OAuth URL opened in the real browser.
        manager_mod.ChatGptLogin = FakeBrowserLogin
        m = bare_manager(StubStore([], None))
        m.login_inapp = False
        m.login_manual = True
        m.login_error = "old error"
        m.login_hint = "old hint"
        m.login_credentials = None
        m.start_login()
        check("default login creates oauth login", len(FakeBrowserLogin.instances) == 1)
        inst = FakeBrowserLogin.instances[0]
        check("default login reaches browser wait", inst.waiting.wait(2.0), "login worker did not reach wait")
        check("default login opens real browser", inst.opened == 1 and inst.auth_url.startswith("https://auth.openai.com"))
        check(
            "default login has no headless form state",
            not m.login_inapp and m.inapp is None and not m.login_manual and m.busy and m.busy.get("kind") == "login",
            str(m.busy),
        )
        check("default login hint is browser-based", "браузер" in (m.login_hint or ""), m.login_hint)
        inst.release.set()
        wait_done(m)
        check("default login finishes cleanly", m.busy is None and m.login is None and inst.closed and not m.op_lock.locked())

        # Browser launch failure -> manual button fallback with warning.
        manager_mod.ChatGptLogin = FakeBrokenBrowserLogin
        m2 = bare_manager(StubStore([], None))
        m2.login_inapp = False
        m2.login_manual = False
        m2.login_error = None
        m2.login_hint = ""
        m2.start_login()
        inst2 = FakeBrowserLogin.instances[-1]
        check("broken browser reaches wait", inst2.waiting.wait(2.0), "worker did not reach wait")
        check(
            "broken browser shows manual button",
            inst2.opened == 1 and m2.login_manual is True and "Открыть в браузере" in (m2.login_hint or ""),
            f"{m2.login_manual} {m2.login_hint}",
        )
        check("broken browser warns", bool(m2.notice) and m2.notice["level"] == "warn", str(m2.notice))
        inst2.release.set()
        wait_done(m2)
        check("broken browser login finishes cleanly", m2.busy is None and m2.login is None and not m2.op_lock.locked())

        # Legacy headless crash must fall back to the real browser, not a dead end.
        manager_mod.ChatGptLogin = FakeBrowserLogin
        manager_mod.InAppLogin = FakeInAppBoom
        m3 = bare_manager(StubStore([], None))
        m3.login_inapp = False
        m3.login_manual = False
        m3.login_error = None
        m3.login_hint = ""
        m3.start_login({"mode": "password", "email": "a@b.c", "password": "x"})
        inst3 = FakeBrowserLogin.instances[-1]
        check("headless crash reaches wait", inst3.waiting.wait(2.0), "worker did not reach wait")
        check(
            "headless crash opens real browser fallback",
            inst3.opened == 1 and not m3.login_inapp and not m3.login_manual and "открыт в браузере" in (m3.login_hint or ""),
            f"{inst3.opened} {m3.login_inapp} {m3.login_manual} {m3.login_hint}",
        )
        inst3.release.set()
        wait_done(m3)
        check("headless crash login finishes cleanly", m3.busy is None and m3.login is None and not m3.op_lock.locked())
    finally:
        manager_mod.ChatGptLogin = orig_cls
        manager_mod.InAppLogin = orig_inapp


def test_local_network_bypass() -> None:
    import http.server

    from app import codex_app, netfix, patcher

    env = {"NO_PROXY": "corp.local", "no_proxy": "localhost"}
    netfix.ensure_local_no_proxy(env)
    for key in ("NO_PROXY", "no_proxy"):
        parts = [x.lower() for x in env[key].split(",")]
        check(f"{key} gains loopback bypass", all(x in parts for x in ("127.0.0.1", "localhost", "::1")), env[key])
    check(
        "no_proxy keeps existing entries",
        "corp.local" in env["NO_PROXY"].lower() and env["NO_PROXY"].count("localhost") == 1,
        env["NO_PROXY"],
    )
    netfix.ensure_local_no_proxy(env)
    check("no_proxy injection idempotent", env["NO_PROXY"].count("127.0.0.1") == 1, env["NO_PROXY"])

    payload = json.dumps(
        [{"type": "page", "url": "app://codex", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/page/1"}]
    ).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")
    old_env = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        targets = codex_app.cdp_targets(port, timeout=1.0)
        check("cdp_targets bypasses proxy env", isinstance(targets, list) and bool(targets) and targets[0].get("type") == "page", str(targets))
        check("patcher cdp_alive bypasses proxy env", patcher.cdp_alive(port, timeout=1.0) is True)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(1.0)
        for k in keys:
            os.environ.pop(k, None)
        for k, v in old_env.items():
            if v is not None:
                os.environ[k] = v


def test_network_errors() -> None:
    import requests

    blocked = upstream.AccessBlocked("HTTP 403: chatgpt.com блокирует прямой доступ (Cloudflare)")
    sb = manager_mod._short_error(blocked)
    check("blocked error is concise", "VPN" in sb and "<html" not in sb and len(sb) < 90)
    check("network error is concise", "нет связи" in manager_mod._short_error(upstream.NetworkError("сеть: ReadTimeout")))
    html_err = upstream.UpstreamError("HTTP 403: <html><body>Cloudflare blocked</body></html>")
    s = manager_mod._short_error(html_err)
    check("html stripped from generic 403", "<html" not in s and "403" in s and "VPN" in s)
    check("timeout concise", manager_mod._short_error(requests.exceptions.ReadTimeout("x")) == "таймаут сети")
    check("expired concise", manager_mod._short_error(upstream.TokenExpired("x")) == "токен истёк")
    region_body = '{"error":{"code":"unsupported_country_region_territory","message":"Country, region, or territory not supported"}}'
    check("region body detected", upstream._is_region_block_text(region_body))
    check("region body not false positive", not upstream._is_region_block_text("plain upstream 500"))
    region_msg = manager_mod._short_error(upstream.RegionBlocked("OpenAI не поддерживает регион выхода"))
    check("region error is concise", "регион" in region_msg and "VPN" in region_msg and len(region_msg) < 90)
    region_raw = manager_mod._short_error(upstream.UpstreamError(region_body))
    check("region code in generic error still mapped", "регион" in region_raw and "unsupported_country" not in region_raw)

    # fetch_usage maps the OpenAI JSON body to RegionBlocked, not a generic HTTP error
    old_req = upstream._request_proxies
    old_cli = upstream.cli_version
    old_get = upstream.requests.get

    class FakeResp:
        status_code = 403
        headers = {"content-type": "application/json"}
        text = region_body

    try:
        upstream._request_proxies = lambda: None
        upstream.cli_version = lambda: "0.0.0"
        upstream.requests.get = lambda *a, **k: FakeResp()
        auth = synth_auth("acct-r", "r@example.com")
        raised = None
        try:
            upstream.fetch_usage(auth, proxies={}, attempts=1)
        except Exception as e:
            raised = e
        check("region 403 raises RegionBlocked", isinstance(raised, upstream.RegionBlocked), repr(raised))
    finally:
        upstream._request_proxies = old_req
        upstream.cli_version = old_cli
        upstream.requests.get = old_get

    class NetUsage:
        net_down = True
        net_error_text = "Нет доступа к chatgpt.com. Включите VPN/прокси — лимиты обновятся автоматически."

    st = StubStore([prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 80)]))], "a")
    m = bare_manager(st)
    check("net_error absent by default", m.build_state()["net_error"] is None)
    m.usage = NetUsage()
    state = m.build_state()
    check("net_error included in state", bool(state["net_error"]) and "VPN" in state["net_error"])
    s2 = dict(state)
    s2["net_error"] = None
    check("state sig detects net_error change", manager_mod.Manager._state_sig(state) != manager_mod.Manager._state_sig(s2))

    # Backoff schedule on a bare UsageMonitor (no threads started)
    mon = object.__new__(manager_mod.UsageMonitor)
    mon.fail_streak = {}
    check("usage interval normal active", mon._interval_for("a", "a") == 10.0)
    check("usage interval normal other", mon._interval_for("b", "a") == 120.0)
    mon.fail_streak["a"] = 1
    check("usage interval active backoff 1", mon._interval_for("a", "a") == 20.0)
    mon.fail_streak["a"] = 5
    check("usage interval active backoff capped", mon._interval_for("a", "a") == 60.0)
    mon.fail_streak["b"] = 1
    check("usage interval other backoff 1", mon._interval_for("b", "a") == 240.0)
    mon.fail_streak["b"] = 2
    check("usage interval other backoff capped", mon._interval_for("b", "a") == 300.0)
    mon.fail_streak["a"] = 0
    check("usage interval resets after success", mon._interval_for("a", "a") == 10.0)


def test_reconcile() -> None:
    import shutil

    tmp = Path(tempfile.mkdtemp(prefix="dd-reconcile-"))
    old_auth_path = manager_mod.AUTH_PATH
    pa = prof("a", "a@example.com", None)
    pa["account_id"] = "accA"
    pb = prof("b", "b@example.com", None)
    pb["account_id"] = "accB"
    try:
        auth_file = tmp / "auth.json"
        auth_file.write_text(json.dumps(synth_auth("accB", "b@example.com")), encoding="utf-8")
        manager_mod.AUTH_PATH = auth_file
        st = StubStore([pa, pb], "a")
        m = bare_manager(st)
        m.notice_seq = 0
        m.last_state = None
        m._last_reconcile_warn = ""
        m.tray = None
        changed = m.sync_active_auth()
        check("reconcile adopts disk account", changed is False and st.active_id == "b")
        check("reconcile notice names account", bool(m.notice and "b@example.com" in m.notice["text"]))

        # Unknown account on disk: keep current active, warn once.
        auth_file.write_text(json.dumps(synth_auth("accZ", "z@example.com")), encoding="utf-8")
        st.active_id = "a"
        m.notice = None
        m.sync_active_auth()
        check("reconcile unknown account keeps active", st.active_id == "a")
        check("reconcile unknown account warns", bool(m.notice and m.notice["level"] == "warn"))
        m.notice = None
        m.sync_active_auth()
        check("reconcile unknown account warns once", m.notice is None)

        # Mid-switch: never override active_id while busy.
        auth_file.write_text(json.dumps(synth_auth("accB", "b@example.com")), encoding="utf-8")
        m.busy = {"kind": "switch", "text": "switching"}
        m.sync_active_auth()
        check("reconcile skipped during switch", st.active_id == "a")
    finally:
        manager_mod.AUTH_PATH = old_auth_path
        shutil.rmtree(tmp, ignore_errors=True)


def test_tray_and_port() -> None:
    from app import common, tray

    p = common.pick_free_port()
    check("dynamic port in range", 1024 < p < 65536 and common.port_is_free(p))
    check("tray module constructs command", "run_switcher.py" in tray.startup_command() or tray.startup_command().startswith('"'))
    check("tray has lifecycle api", all(hasattr(tray.Tray, n) for n in ("start", "stop", "set_tooltip", "_show_menu", "notify")))
    check("tray notification constants", tray.NIF_INFO == 0x10 and tray.NIIF_WARNING == 0x2)
    t = object.__new__(tray.Tray)
    t._lock = threading.Lock()
    t._last_notify_text = ""
    t._last_notify_ts = 0.0
    t._added = False
    t._hwnd = 0
    check("tray notify is safe without icon", t.notify("x") is False)
    check("tray icon present", (common.APP_DIR / "assets" / "icon.ico").exists())
    check("ui drag helpers exported", "function onPillPointerDown" in (common.APP_DIR / "switcher_ui.js").read_text(encoding="utf-8"))
    check("ui reset position exported", "__codexSwitcherResetPos" in (common.APP_DIR / "switcher_ui.js").read_text(encoding="utf-8"))


def test_netfix_route() -> None:
    from app import netfix

    check("proxy url normalized", netfix.normalize_proxy_url("127.0.0.1:10809") == "http://127.0.0.1:10809")
    check("proxy url keeps credentials", netfix.normalize_proxy_url("socks5://u:p@127.0.0.1:1080") == "socks5://u:p@127.0.0.1:1080")
    scheme, host, port, user, pwd = netfix._parse_proxy_parts("socks5://u:p@127.0.0.1:1080")
    check("proxy parts parse credentials", (scheme, host, port, user, pwd) == ("socks5", "127.0.0.1", 1080, "u", "p"))
    check("proxy url rejects unknown scheme", netfix.normalize_proxy_url("ftp://127.0.0.1:21") is None)
    check("proxy url rejects missing port", netfix.normalize_proxy_url("http://127.0.0.1") is None)
    check("off values detected", netfix.is_off_value("OFF") and netfix.is_off_value("direct") and not netfix.is_off_value(""))
    old_env = os.environ.pop("CODEX_SWITCHER_UPSTREAM_PROXY", None)
    old_sys = netfix._read_system_proxy_url
    try:
        netfix._read_system_proxy_url = lambda: None
        netfix.set_upstream_preference("off")
        check("forced direct route", netfix.upstream_proxy() is None and netfix.route_info()["mode"] == "direct")
        netfix.set_upstream_preference("http://127.0.0.1:10809")
        info = netfix.route_info()
        check("explicit upstream route", netfix.upstream_proxy() == "http://127.0.0.1:10809" and info["mode"] == "upstream" and "10809" in info["label"])
        netfix.set_upstream_preference("")
        check("auto route resets preference", netfix.get_upstream_preference() == "")
        netfix._read_system_proxy_url = lambda: "http://127.0.0.1:10809"
        check("auto route prefers system proxy", netfix.upstream_proxy() == "http://127.0.0.1:10809")
        netfix._read_system_proxy_url = lambda: None
        check("auto route falls back to direct", netfix.upstream_proxy() is None)
        os.environ["CODEX_SWITCHER_UPSTREAM_PROXY"] = "socks5://127.0.0.1:1080"
        check("env upstream override wins", netfix.upstream_proxy() == "socks5://127.0.0.1:1080")
        os.environ["CODEX_SWITCHER_UPSTREAM_PROXY"] = "off"
        check("env upstream off forces direct", netfix.upstream_proxy() is None)
    finally:
        netfix._read_system_proxy_url = old_sys
        netfix.set_upstream_preference("")
        os.environ.pop("CODEX_SWITCHER_UPSTREAM_PROXY", None)
        if old_env is not None:
            os.environ["CODEX_SWITCHER_UPSTREAM_PROXY"] = old_env


def test_gui_state() -> None:
    from app import common, gui as gui_mod, tray as tray_mod

    profs = [
        prof("a", "a@example.com", make_usage(10.0, [("primary_window", 18000, 40)])),
        prof("b", "b@example.com", make_usage(10.0, [("primary_window", 18000, 70)])),
    ]
    st = StubStore(profs, "a")
    m = bare_manager(st)
    m.cdp = None
    gs = m.gui_state()
    check(
        "gui state connection block",
        set(gs["connection"]) >= {"attached", "app_running", "port", "manual_port", "ever_attached", "relaunch_hold"},
    )
    check(
        "gui state settings block",
        gs["settings"]["show_pill"] is True
        and gs["settings"]["auto_continue"] is True
        and "launch_app_on_start" in gs["settings"],
    )
    check("gui state login block", gs["login"] == {"active": False, "url": None, "inapp": False, "manual": False, "error": "", "hint": ""})
    check("gui state route block", "route" in gs and "label" in gs["route"] and "mode" in gs["route"])
    check("gui state keeps accounts", gs["count"] == 2 and gs["profiles"][0]["email"] == "a@example.com")

    old_route_env = os.environ.pop("CODEX_SWITCHER_UPSTREAM_PROXY", None)
    try:
        route_ok, route_label = m.set_upstream_proxy("http://127.0.0.1:10809")
        check("route setting applied", route_ok and "10809" in route_label and st.get_setting("upstream_proxy") == "http://127.0.0.1:10809")
        check("route visible in gui state", m.gui_state()["settings"]["upstream_proxy"] == "http://127.0.0.1:10809" and "10809" in m.gui_state()["route"]["label"])
        bad_route_ok, bad_route_msg = m.set_upstream_proxy("ftp://nope")
        check("route rejects invalid url", bad_route_ok is False and "прокси" in bad_route_msg.lower())
        check("invalid route keeps previous", st.get_setting("upstream_proxy") == "http://127.0.0.1:10809")
        off_ok, off_label = m.set_upstream_proxy("off")
        check("route off applies direct", off_ok and m.gui_state()["route"]["mode"] == "direct" and st.get_setting("upstream_proxy") == "off")
        auto_ok, _ = m.set_upstream_proxy("")
        check("route auto resets", auto_ok and st.get_setting("upstream_proxy") == "")
    finally:
        m.set_upstream_proxy("")
        if old_route_env is not None:
            os.environ["CODEX_SWITCHER_UPSTREAM_PROXY"] = old_route_env

    m.set_show_pill(False)
    check("show_pill off persisted", st.get_setting("show_pill") is False and m.gui_state()["settings"]["show_pill"] is False)
    m.set_show_pill(True)
    check("show_pill on persisted", st.get_setting("show_pill") is True)

    m.set_auto_continue(False)
    check(
        "auto_continue off persisted",
        st.get_setting("auto_continue") is False
        and m.gui_state()["settings"]["auto_continue"] is False
        and m.build_state()["auto_continue"] is False,
    )
    m._handle_action({"type": "toggle_auto_continue", "value": True})
    check(
        "panel toggle_auto_continue switches on",
        st.get_setting("auto_continue") is True and m.gui_state()["settings"]["auto_continue"] is True,
    )

    old_procs = manager_mod.app_processes
    manager_mod.app_processes = lambda: []
    try:
        bad_ok, bad_msg = m.apply_cdp_port(80)
        check("gui port rejects low port", bad_ok is False and "1024" in bad_msg)
        check("gui port error pushes notice", bool(m.notice) and m.notice["level"] == "error")
        old_auto = m.apply_cdp_port(0)
        check("gui port auto picks free port", old_auto[0] is True and 1024 < m.port < 65536)
        check("gui port auto mode saved", st.get_setting("cdp_port_mode") == "auto" and st.get_setting("debug_port") == m.port)
        manual_ok, _ = m.apply_cdp_port(m.port)
        check("gui port manual accepts current port", manual_ok is True and st.get_setting("cdp_port_mode") == "manual")
    finally:
        manager_mod.app_processes = old_procs

    html = (common.APP_DIR / "gui.html").read_text(encoding="utf-8")
    check("gui html present and wired", "pywebview.api" in html and "set_show_pill" in html and "set_cdp_port" in html)
    check("gui html auto_continue toggle wired", "swAutoContinue" in html and "set_auto_continue" in html)
    check("gui html route controls", all(x in html for x in ("routeMode", "routeHint", "set_upstream_proxy", "btnRouteApply")))
    check(
        "gui html has no login window or screencast",
        all(x not in html for x in ("inappModal", "inappImg", "login_frame", "login_input", "renderLoginModal", "btnTryBrowser")),
    )
    check(
        "gui html keeps browser fallback button",
        all(x in html for x in ("btnOpenLogin", "Открыть в браузере", "loginBanner", "loginTitle")),
    )
    check(
        "gui html add account uses browser oauth",
        "act('add_account')" in html and all(x not in html for x in ("inappCard", "add_account_inapp", "inappEmail", "inappPass")),
    )
    check("gui html no stale background-login wording", "Фоновый вход не удался" not in html)
    mod_src = (common.APP_DIR / "gui.py").read_text(encoding="utf-8")
    check("gui api has no frame/input bridge", "def login_frame" not in mod_src and "def login_input" not in mod_src)
    check("gui api exposes auto_continue", "def set_auto_continue" in mod_src)
    ui_src = (common.APP_DIR / "switcher_ui.js").read_text(encoding="utf-8")
    check(
        "panel ui exposes auto_continue toggle",
        "toggle_auto_continue" in ui_src and "state.auto_continue" in ui_src,
    )
    inapp_src = (common.APP_DIR / "inapp_login.py").read_text(encoding="utf-8")
    check(
        "inapp login is windowless headless",
        "--headless=new" in inapp_src
        and all(x not in inapp_src for x in ("startScreencast", "screencastFrame", "get_frame", "has_frame", "queue_input", "screenshot")),
    )
    check(
        "gui module api methods",
        all(
            hasattr(gui_mod.GuiApi, n)
            for n in ("get_state", "switch", "add_account", "set_show_pill", "set_upstream_proxy", "set_startup", "set_cdp_port", "quit_app")
        ),
    )
    check("gui html path exists", gui_mod.GUI_HTML_PATH.exists())
    check("ui destroy hook exported", "__codexSwitcherDestroy" in (common.APP_DIR / "switcher_ui.js").read_text(encoding="utf-8"))
    check("tray window items exist", hasattr(tray_mod, "ID_SHOW_WINDOW") and hasattr(tray_mod, "ID_PILL"))
    check("show window flag under data dir", manager_mod.SHOW_WINDOW_FLAG.parent == common.DATA_DIR)


def test_project_paths() -> None:
    from app import common

    check("project root has run_switcher.py", (common.ROOT / "run_switcher.py").exists())
    check("ui script present", (common.APP_DIR / "switcher_ui.js").exists())
    check("max accounts 100", common.MAX_ACCOUNTS == 100)
    check("debug port fallback 9333", common.DEBUG_PORT == 9333)


def test_codex_discovery() -> None:
    import shutil

    from app import codex_discovery as disc

    tmp = Path(tempfile.mkdtemp(prefix="dd-disc-"))
    saved = (
        disc.appx_roots_from_registry,
        disc.uninstall_roots_from_registry,
        disc.app_paths_from_registry,
        disc.known_install_bases,
    )

    def mk_app(root: Path, rel_exe: str) -> Path:
        exe = root / rel_exe
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        res = exe.parent / "resources"
        res.mkdir(parents=True, exist_ok=True)
        (res / "app.asar").write_bytes(b"asar")
        return exe

    try:
        store_root = tmp / "StorePkg" / "OpenAI.Codex_1.0_x64__abc"
        store_exe = mk_app(store_root, "app/ChatGPT.exe")
        codex_root = tmp / "Vendor" / "Codex"
        codex_exe = mk_app(codex_root, "Codex.exe")
        squirrel_root = tmp / "SquirrelCodex" / "app-1.2.3"
        squirrel_exe = mk_app(squirrel_root, "ChatGPT.exe")
        chatgpt_root = tmp / "ChatGPTApp" / "ChatGPT"
        chatgpt_exe = mk_app(chatgpt_root, "ChatGPT.exe")
        other_root = tmp / "Programs" / "OtherApp"
        mk_app(other_root, "Other.exe")
        fake_root = tmp / "Fake" / "Codex"
        fake_root.mkdir(parents=True, exist_ok=True)
        (fake_root / "Codex.exe").write_bytes(b"MZ")

        check("discovery finds store app exe", disc.find_exe(store_root) == store_exe)
        check("discovery finds standalone codex.exe", disc.find_exe(codex_root) == codex_exe)
        check("discovery finds squirrel layout", disc.find_exe(squirrel_root) == squirrel_exe)
        check("discovery rejects non-electron folder", disc.find_exe(fake_root) is None)
        check("discovery rejects other electron exe", disc.find_exe(other_root) is None)
        check("root_from_exe store layout", disc.root_from_exe(store_exe) == store_root)
        check("root_from_exe standalone layout", disc.root_from_exe(codex_exe) == codex_root)
        check("root_from_exe non-app exe", disc.root_from_exe("C:\\Windows\\notepad.exe") is None)

        disc.appx_roots_from_registry = lambda: []
        disc.uninstall_roots_from_registry = lambda: []
        disc.app_paths_from_registry = lambda: []
        disc.known_install_bases = lambda: []
        apps = disc.discover_apps(extra_bases=[(tmp, 4)])
        check(
            "discover synthetic apps all found",
            set(apps) == {store_root, codex_root, squirrel_root, chatgpt_root},
            str(apps),
        )
        check("discover ranks store codex first", apps and apps[0] == store_root, str(apps))
        check("discover deprioritizes chatgpt-only path", apps and apps[-1] == chatgpt_root, str(apps))
        extra = disc.discover_apps(extra_bases=[(tmp / "Programs", 3)])
        check("discover ignores unrelated electron apps", all("otherapp" not in str(a).lower() for a in extra))
    finally:
        (
            disc.appx_roots_from_registry,
            disc.uninstall_roots_from_registry,
            disc.app_paths_from_registry,
            disc.known_install_bases,
        ) = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_codex_launch_and_guard() -> None:
    import shutil
    import types

    from app import codex_app, manager as mm
    from app import netfix

    tmp = Path(tempfile.mkdtemp(prefix="dd-launch-"))
    orig_popen = codex_app.subprocess.Popen
    orig_route = netfix.resolve_route
    orig_log = codex_app.log
    orig_apps = mm.app_processes
    orig_vis = mm.app_window_visible
    orig_stop = mm.stop_app
    orig_find = mm.find_app
    orig_launch = mm.launch_app
    m = None
    try:
        root = tmp / "Programs" / "Codex"
        exe = root / "Codex.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        (root / "resources").mkdir()
        (root / "resources" / "app.asar").write_bytes(b"asar")
        (root / "resources" / "codex.exe").write_bytes(b"MZ")
        check("standalone bundled codex.exe found", codex_app.app_server_exe(root) == root / "resources" / "codex.exe")

        calls: list[tuple[list[str], dict]] = []
        codex_app.log = lambda *a, **k: None
        codex_app.subprocess.Popen = lambda args, **kw: calls.append((args, kw)) or types.SimpleNamespace(pid=4242)
        netfix.resolve_route = lambda force=True: {"mode": "upstream", "proxy": "http://127.0.0.1:10809", "label": "proxy"}
        p = codex_app.launch_app(root, 9555)
        args, kw = calls[-1]
        check("launch standalone returns popen", p.pid == 4242)
        check(
            "launch standalone args with upstream proxy",
            args[0] == str(exe)
            and "--remote-debugging-port=9555" in args
            and "--disable-quic" in args
            and "--proxy-server=http://127.0.0.1:10809" in args,
            str(args),
        )
        check("launch standalone cwd is exe dir", kw.get("cwd") == str(exe.parent))

        netfix.resolve_route = lambda force=True: {"mode": "tun", "proxy": "", "label": "tun"}
        codex_app.launch_app(root, 9666)
        args2, _ = calls[-1]
        check(
            "launch tun route uses no-proxy-server",
            "--no-proxy-server" in args2 and not any(a.startswith("--proxy-server=") for a in args2),
            str(args2),
        )
        try:
            codex_app.launch_app(tmp / "missing", 9777)
            missing_failed = False
        except RuntimeError:
            missing_failed = True
        check("launch missing exe raises", missing_failed)

        # Manager relaunch loop guard: at most 2 attempts, then hold + error notice.
        codex_app.subprocess.Popen = orig_popen
        netfix.resolve_route = orig_route
        codex_app.log = orig_log
        st = StubStore([prof("a", "a@example.com", None)], "a")
        m = bare_manager(st)
        m.cdp = None
        m.grace_until = 0.0
        m.no_cdp_since = None
        m.relaunch_attempts = 0
        m.relaunch_hold = False
        m.last_launch_error = ""
        notices: list[tuple[str, str]] = []
        m._push_notice = lambda text, level="info": notices.append((text, level))
        mm.app_processes = lambda: [{"pid": 1, "ppid": 0, "exe": str(exe)}]
        mm.app_window_visible = lambda pids=None: True
        mm.stop_app = lambda graceful_wait=1.2: 0.1
        mm.find_app = lambda *a, **k: root
        launches: list[tuple[str, int]] = []

        class _FakeProc:
            pid = 777

        mm.launch_app = lambda appdir, port: launches.append((str(appdir), port)) or _FakeProc()

        t0 = time.time()
        m._manage_app_processes(t0)
        check("guard waits for no-cdp grace", not launches and m.no_cdp_since == t0)
        m._manage_app_processes(t0 + 3.1)
        check("guard first relaunch with debug port", len(launches) == 1 and m.relaunch_attempts == 1)
        m._manage_app_processes(t0 + 10.0)
        check("guard respects startup grace after relaunch", len(launches) == 1)
        grace1 = m.grace_until
        m._manage_app_processes(grace1 + 0.1)
        check("guard re-arms no-cdp timer after grace", m.no_cdp_since == grace1 + 0.1)
        m._manage_app_processes(grace1 + 3.2)
        check("guard second relaunch", len(launches) == 2 and m.relaunch_attempts == 2, str(launches))
        grace2 = m.grace_until
        m._manage_app_processes(grace2 + 0.1)
        m._manage_app_processes(grace2 + 3.2)
        check("guard caps relaunch attempts", len(launches) == 2 and m.relaunch_hold is True)
        check("guard hold pushes error notice", bool(notices) and notices[-1][1] == "error" and "2" in notices[-1][0], str(notices))
        m._manage_app_processes(grace2 + 30.0)
        check("guard stays held without relaunch", len(launches) == 2)
        check("guard op_lock released", not m.op_lock.locked())

        mm.app_processes = lambda: []
        m._manage_app_processes(grace2 + 31.0)
        check("guard resets when app stops", m.relaunch_hold is False and m.relaunch_attempts == 0)

        # open_codex feedback: not found -> visible error, paused -> refuses to launch.
        m.cdp = None
        m.grace_until = 0.0
        mm.app_processes = lambda: []
        mm.find_app = lambda *a, **k: None
        res = m.open_codex()
        check("open_codex not found reports error", res.get("ok") is False and "не найден" in res.get("message", "").lower(), str(res))
        check("open_codex not found pushes notice", notices[-1][1] == "error")
        m.paused = True
        res_p = m.open_codex()
        check("open_codex paused refuses launch", res_p.get("ok") is False and "пауза" in res_p.get("message", "").lower(), str(res_p))
        m.paused = False
        check("gui state source exposes relaunch_hold", "relaunch_hold" in manager_mod.Manager.gui_state.__code__.co_consts)
    finally:
        codex_app.subprocess.Popen = orig_popen
        netfix.resolve_route = orig_route
        codex_app.log = orig_log
        mm.app_processes = orig_apps
        mm.app_window_visible = orig_vis
        mm.stop_app = orig_stop
        mm.find_app = orig_find
        mm.launch_app = orig_launch
        shutil.rmtree(tmp, ignore_errors=True)


def test_patcher() -> None:
    import shutil
    import subprocess

    from app import patcher

    tmp = Path(tempfile.mkdtemp(prefix="dd-patch-"))
    env_names = ("CODEX_PATCHER_HOME", "CODEX_SWITCHER_HOME")
    old_env = {k: os.environ.get(k) for k in env_names}
    saved_find = patcher.find_codex_apps
    saved_shortcut_targets = patcher.discover_shortcut_targets
    saved_running = patcher.running_app_roots
    saved_saved = patcher._load_saved_roots
    saved_install = patcher.install_self_copy
    saved_patch_shortcuts = patcher.patch_shortcuts
    saved_run_entries = patcher.patch_run_entries
    saved_autostart = patcher.ensure_switcher_autostart
    saved_find_switcher = patcher.find_switcher_exe
    saved_save_roots = patcher._save_saved_roots
    saved_rt = patcher._read_switcher_runtime
    saved_app_procs = patcher._app_processes
    saved_cdp_alive = patcher.cdp_alive
    saved_ensure_sw = patcher.ensure_switcher_running
    saved_port_free = patcher.port_is_free
    try:
        home = tmp / "home"
        switcher = tmp / "switcher"
        (switcher / "data").mkdir(parents=True)
        os.environ["CODEX_PATCHER_HOME"] = str(home)
        os.environ["CODEX_SWITCHER_HOME"] = str(switcher)
        profiles_path = switcher / "data" / "profiles.json"
        profiles_path.write_text(json.dumps({"debug_port": 9555, "upstream_proxy": "http://127.0.0.1:10809"}), encoding="utf-8")
        check("patcher reads saved debug port", patcher.read_debug_port() == 9555)
        check("patcher reads upstream proxy", patcher.read_upstream_proxy() == "http://127.0.0.1:10809")
        profiles_path.write_text(json.dumps({"debug_port": 80, "upstream_proxy": "off"}), encoding="utf-8")
        check("patcher ignores invalid port", patcher.read_debug_port() == 9333)
        check("patcher ignores off proxy", patcher.read_upstream_proxy() == "")
        profiles_path.write_text(json.dumps({"debug_port": "abc", "upstream_proxy": "127.0.0.1:10809"}), encoding="utf-8")
        check("patcher falls back on bad values", patcher.read_debug_port() == 9333 and patcher.read_upstream_proxy() == "")
        profiles_path.write_text(json.dumps({"debug_port": 9555, "upstream_proxy": "http://127.0.0.1:10809"}), encoding="utf-8")

        check(
            "patcher builds base launch args",
            patcher.build_launch_args(9555, "") == ["--remote-debugging-port=9555", "--disable-quic"],
        )
        check(
            "patcher builds proxy launch args",
            patcher.build_launch_args(9555, "http://127.0.0.1:10809")
            == ["--remote-debugging-port=9555", "--disable-quic", "--proxy-server=http://127.0.0.1:10809"],
        )

        app_root = tmp / "Apps" / "Codex"
        exe = app_root / "Codex.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        (app_root / "resources").mkdir()
        (app_root / "resources" / "app.asar").write_bytes(b"asar")

        patcher.find_codex_apps = lambda include_shortcuts=False: [app_root]
        patcher._read_switcher_runtime = lambda: {}
        patcher._app_processes = lambda: []
        patcher.cdp_alive = lambda *a, **k: False
        patcher.ensure_switcher_running = lambda dry_run=False: True
        patcher.port_is_free = lambda port: True
        dry = patcher.launch_codex(dry_run=True)
        check(
            "patcher launcher dry-run uses exe port proxy",
            dry.get("ok") is True
            and dry.get("exe") == str(exe)
            and "--remote-debugging-port=9555" in dry.get("args", [])
            and "--proxy-server=http://127.0.0.1:10809" in dry.get("args", []),
            str(dry),
        )

        quoted = f'"{exe}" --remote-debugging-port=9555'
        check("patcher parses quoted command", patcher._exe_from_command(quoted) == exe)
        check("patcher matches codex exe command", patcher._matches_codex_command(quoted, set(), []))
        check("patcher does not match notepad", not patcher._matches_codex_command('"C:\\Windows\\notepad.exe"', set(), []))
        updater = app_root / "Update.exe"
        updater.write_bytes(b"MZ")
        check(
            "patcher matches updater inside root",
            patcher._matches_codex_command(f'"{updater}" --processStart Codex.exe', set(), [str(app_root).lower()]),
        )
        squirrel_root = tmp / "Squirrel" / "Codex"
        sq_app = squirrel_root / "app-1.2.3"
        (sq_app / "resources").mkdir(parents=True)
        sq_updater = squirrel_root / "Update.exe"
        sq_updater.write_bytes(b"MZ")
        (sq_app / "Codex.exe").write_bytes(b"MZ")
        (sq_app / "resources" / "app.asar").write_bytes(b"asar")

        patcher.running_app_roots = lambda: []
        patcher._load_saved_roots = lambda: []
        patcher.discover_shortcut_targets = lambda: [str(exe)]
        import app.codex_discovery as _d

        old_discover = _d.discover_apps
        _d.discover_apps = lambda **k: []
        try:
            apps = patcher.find_codex_apps()
            check("patcher discovers app from shortcuts alone", apps == [app_root], str(apps))
        finally:
            _d.discover_apps = old_discover
        patcher._load_saved_roots = saved_saved
        patcher._save_saved_roots([app_root])
        check("patcher saves roots file", patcher._load_saved_roots() == [app_root], str(patcher._load_saved_roots()))
        patcher._load_saved_roots = lambda: []

        # Real shortcut fixtures in a temp sandbox.
        desktop = tmp / "Desktop"
        start = tmp / "StartMenu" / "Programs"
        desktop.mkdir()
        start.mkdir(parents=True)
        launcher = home / "CodexPatcher.exe"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes(b"MZ")
        notepad = Path(r"C:\Windows\notepad.exe")

        def ps_quote(s: str) -> str:
            return "'" + str(s).replace("'", "''") + "'"

        def run_ps(body: str) -> str:
            runner = tmp / "run.ps1"
            runner.write_text("$ErrorActionPreference = 'Stop'\n" + body, encoding="utf-8-sig")
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr[:400])
            return proc.stdout

        make_lnks = f"""
$sh = New-Object -ComObject WScript.Shell
function Make-Lnk($path, $target, $arguments) {{
  $s = $sh.CreateShortcut($path)
  $s.TargetPath = $target
  $s.Arguments = $arguments
  $s.Save()
}}
Make-Lnk {ps_quote(str(desktop / "Codex.lnk"))} {ps_quote(str(exe))} ''
Make-Lnk {ps_quote(str(start / "ChatGPT.lnk"))} {ps_quote(str(exe))} ''
Make-Lnk {ps_quote(str(start / "Notepad.lnk"))} {ps_quote(str(notepad))} ''
Make-Lnk {ps_quote(str(desktop / "Notepad.lnk"))} {ps_quote(str(notepad))} ''
Make-Lnk {ps_quote(str(start / "CodexUpdate.lnk"))} {ps_quote(str(sq_updater))} '--processStart Codex.exe'
"""
        run_ps(make_lnks)

        def read_lnk(path: Path) -> tuple[str, str, str, str]:
            out = run_ps(
                f"$sh = New-Object -ComObject WScript.Shell\n"
                f"$s = $sh.CreateShortcut({ps_quote(str(path))})\n"
                f"Write-Output ([string]$s.TargetPath + '|' + [string]$s.Arguments + '|' + [string]$s.IconLocation + '|' + [string]$s.WorkingDirectory)\n"
            )
            parts = out.strip().split("|")
            return (parts + ["", "", "", ""])[0:4]

        res = patcher.patch_shortcuts([str(exe)], str(launcher), search_dirs=[desktop, start], desktop=desktop)
        changed_lower = {Path(p).name.lower() for p in res["changed"]}
        check("patcher rewrites codex shortcuts", changed_lower == {"codex.lnk", "chatgpt.lnk", "codexupdate.lnk"}, str(res))
        check("patcher shortcut patch has no errors", not res["errors"], str(res["errors"]))
        check("patcher does not report created when desktop patched", not res["created"], str(res["created"]))
        tgt_u, args_u, _, _ = read_lnk(start / "CodexUpdate.lnk")
        check(
            "squirrel update shortcut points to launcher",
            Path(tgt_u).resolve() == launcher.resolve() and args_u == "--launch",
            f"{tgt_u}|{args_u}",
        )
        tgt, args, icon, work = read_lnk(desktop / "Codex.lnk")
        check(
            "patched shortcut points to launcher --launch",
            Path(tgt).resolve() == launcher.resolve() and args == "--launch" and Path(work).resolve() == launcher.parent.resolve(),
            f"{tgt}|{args}|{work}",
        )
        check("patched shortcut icon set", bool(icon) and icon.lower() not in (",0", ""), icon)
        tgt_np, args_np, _, _ = read_lnk(desktop / "Notepad.lnk")
        check("unrelated shortcut untouched", Path(tgt_np).name.lower() == "notepad.exe" and args_np == "")

        res2 = patcher.patch_shortcuts([str(exe)], str(launcher), search_dirs=[desktop, start], desktop=desktop)
        check("patcher shortcut patch idempotent", not res2["changed"] and not res2["created"] and not res2["errors"], str(res2))

        (desktop / "Codex.lnk").unlink()
        res3 = patcher.patch_shortcuts(
            [str(exe)], str(launcher), search_dirs=[desktop, start], desktop=desktop, create_desktop_shortcut=True
        )
        created_lower = {Path(p).name.lower() for p in res3["created"]}
        check("patcher creates desktop shortcut when missing", "codex.lnk" in created_lower, str(res3))
        tgt3, args3, _, _ = read_lnk(desktop / "Codex.lnk")
        check("created shortcut points to launcher", Path(tgt3).resolve() == launcher.resolve() and args3 == "--launch", f"{tgt3}|{args3}")

        (desktop / "Codex.lnk").unlink()
        res4 = patcher.patch_shortcuts([str(exe)], str(launcher), search_dirs=[start], desktop=desktop, create_desktop_shortcut=False)
        check("patcher no desktop create flag respected", not res4["created"] and not (desktop / "Codex.lnk").exists(), str(res4))

        patcher.install_self_copy = lambda dry_run=False: launcher
        patcher.find_codex_apps = lambda include_shortcuts=False: [app_root]
        patcher.patch_shortcuts = lambda exes, lnch, **kw: {"changed": [], "created": [], "errors": [], "targets": []}
        patcher.patch_run_entries = lambda apps, lnch, dry_run=False: []
        switcher_exe = tmp / "CodexAccountSwitcher.exe"
        switcher_exe.write_bytes(b"MZ")
        patcher.find_switcher_exe = lambda: switcher_exe
        patcher.ensure_switcher_autostart = lambda dry_run=False: f'"{switcher_exe}"'
        patcher._save_saved_roots = lambda apps, dry_run=False: None
        result = patcher.run_patcher()
        check(
            "patcher run orchestrates and reports ok",
            result.get("ok") is True
            and result.get("launcher") == str(launcher)
            and result.get("apps") == [str(app_root)]
            and result.get("switcher") == str(switcher_exe)
            and bool(result.get("switcher_autostart")),
            str(result),
        )

        import contextlib
        import io

        base_res = {
            "ok": True,
            "apps": [str(app_root)],
            "exes": [str(exe)],
            "launcher": str(launcher),
            "shortcuts_changed": [],
            "shortcuts_created": [],
            "run_changed": [],
            "shortcut_errors": [],
            "switcher": "",
            "switcher_autostart": "",
        }

        def run_main(args, fake_result):
            saved_rp = patcher.run_patcher
            saved_log = patcher.log
            patcher.run_patcher = lambda dry_run=False: fake_result
            patcher.log = lambda *a, **k: None
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = patcher.main(args)
            finally:
                patcher.run_patcher = saved_rp
                patcher.log = saved_log
            return rc, buf.getvalue()

        rc, out = run_main(["--no-ui"], dict(base_res))
        check(
            "patcher main refuses ready when switcher missing",
            rc == 1 and "не готово" in out and "CodexAccountSwitcher.exe не найден" in out,
            f"{rc} {out!r}",
        )
        rc, out = run_main(["--no-ui"], dict(base_res, switcher=str(switcher_exe)))
        check(
            "patcher main refuses ready when autostart missing",
            rc == 1 and "не готово" in out and "автозагрузк" in out,
            f"{rc} {out!r}",
        )
        rc, out = run_main(
            ["--no-ui"],
            dict(base_res, switcher=str(switcher_exe), switcher_autostart=f'"{switcher_exe}"'),
        )
        check("patcher main reports ready only when wired", rc == 0 and out.strip() == "готово", f"{rc} {out!r}")
    finally:
        patcher.find_codex_apps = saved_find
        patcher.discover_shortcut_targets = saved_shortcut_targets
        patcher.running_app_roots = saved_running
        patcher._load_saved_roots = saved_saved
        patcher.install_self_copy = saved_install
        patcher.patch_shortcuts = saved_patch_shortcuts
        patcher.patch_run_entries = saved_run_entries
        patcher.ensure_switcher_autostart = saved_autostart
        patcher.find_switcher_exe = saved_find_switcher
        patcher._save_saved_roots = saved_save_roots
        patcher._read_switcher_runtime = saved_rt
        patcher._app_processes = saved_app_procs
        patcher.cdp_alive = saved_cdp_alive
        patcher.ensure_switcher_running = saved_ensure_sw
        patcher.port_is_free = saved_port_free
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def test_patcher_launcher() -> None:
    import contextlib
    import io
    import shutil
    import types

    from app import patcher

    tmp = Path(tempfile.mkdtemp(prefix="dd-launchp-"))
    env_names = ("CODEX_PATCHER_HOME", "CODEX_SWITCHER_HOME")
    old_env = {k: os.environ.get(k) for k in env_names}
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")
    old_proxy_env = {k: os.environ.get(k) for k in proxy_keys}
    saved = {
        "find_codex_apps": patcher.find_codex_apps,
        "_read_switcher_runtime": patcher._read_switcher_runtime,
        "_app_processes": patcher._app_processes,
        "cdp_alive": patcher.cdp_alive,
        "port_is_free": patcher.port_is_free,
        "stop_codex_processes": patcher.stop_codex_processes,
        "_focus_codex_window": patcher._focus_codex_window,
        "ensure_switcher_running": patcher.ensure_switcher_running,
        "find_switcher_exe": patcher.find_switcher_exe,
        "ensure_switcher_autostart": patcher.ensure_switcher_autostart,
        "Popen": patcher.subprocess.Popen,
        "read_debug_port": patcher.read_debug_port,
        "read_upstream_proxy": patcher.read_upstream_proxy,
        "write_debug_port": patcher.write_debug_port,
        "launch_codex": patcher.launch_codex,
        "winreg": patcher.winreg,
    }
    try:
        home = tmp / "home"
        switcher = tmp / "switcher"
        (switcher / "data").mkdir(parents=True)
        os.environ["CODEX_PATCHER_HOME"] = str(home)
        os.environ["CODEX_SWITCHER_HOME"] = str(switcher)
        app_root = tmp / "Apps" / "Codex"
        exe = app_root / "Codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        (app_root / "resources").mkdir()
        (app_root / "resources" / "app.asar").write_bytes(b"asar")

        # Route flags and launcher env.
        check(
            "patcher tun route args",
            patcher.build_launcher_route_args(9333, {"route_mode": "tun", "proxy": ""})
            == ["--remote-debugging-port=9333", "--disable-quic", "--no-proxy-server"],
        )
        check(
            "patcher upstream route args",
            patcher.build_launcher_route_args(9333, {"route_mode": "upstream", "proxy": "http://127.0.0.1:10809"})
            == ["--remote-debugging-port=9333", "--disable-quic", "--proxy-server=http://127.0.0.1:10809"],
        )
        for k in proxy_keys:
            os.environ.pop(k, None)
        try:
            le = patcher._launcher_env({"route_mode": "upstream", "proxy": "http://127.0.0.1:10809"})
            check(
                "launcher upstream env sets proxy and loopback bypass",
                le.get("HTTP_PROXY") == "http://127.0.0.1:10809"
                and le.get("HTTPS_PROXY") == "http://127.0.0.1:10809"
                and all(x in (le.get("NO_PROXY") or "") for x in ("127.0.0.1", "localhost", "::1")),
                str({k: le.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")}),
            )
            lt = patcher._launcher_env({"route_mode": "tun", "proxy": ""})
            check(
                "launcher tun env clears proxy vars",
                all(not lt.get(k) for k in proxy_keys),
                str({k: lt.get(k) for k in proxy_keys}),
            )
        finally:
            for k in proxy_keys:
                os.environ.pop(k, None)
            for k, v in old_proxy_env.items():
                if v is not None:
                    os.environ[k] = v

        events: list[tuple] = []
        runtime_box = {"value": {"pid": os.getpid(), "port": 9444, "route_mode": "upstream", "proxy": "http://127.0.0.1:10809"}}
        patcher.find_codex_apps = lambda include_shortcuts=False: [app_root]
        patcher._read_switcher_runtime = lambda: dict(runtime_box["value"])
        patcher._focus_codex_window = lambda procs: False

        # 1) Existing Codex already serving CDP: reuse it, do not relaunch.
        patcher._app_processes = lambda: [{"pid": 10, "cmdline": f'"{exe}" --remote-debugging-port=9444'}]
        patcher.cdp_alive = lambda port, timeout=0.6: port == 9444
        patcher.stop_codex_processes = lambda graceful_wait=1.5: events.append(("stop",))
        patcher.subprocess.Popen = lambda *a, **k: events.append(("popen", a, k)) or types.SimpleNamespace(pid=1)
        patcher.ensure_switcher_running = lambda dry_run=False: events.append(("sw", dry_run)) or True
        res = patcher.launch_codex()
        check(
            "launcher reuses running CDP Codex",
            res.get("ok") is True and res.get("already_running") is True and res.get("port") == 9444 and res.get("cdp") is True,
            str(res),
        )
        check(
            "launcher reuse starts switcher and does not relaunch",
            any(e[0] == "sw" for e in events) and not any(e[0] in ("stop", "popen") for e in events),
            str(events),
        )

        # 2) Bare Codex running: start switcher first, stop bare instance, relaunch with flags.
        events.clear()
        runtime_box["value"] = {}

        def ensure_sw(dry_run=False):
            events.append(("sw", dry_run))
            if not runtime_box["value"]:
                runtime_box["value"] = {
                    "pid": os.getpid(),
                    "port": 9555,
                    "route_mode": "upstream",
                    "proxy": "http://127.0.0.1:10809",
                }
            return True

        patcher.ensure_switcher_running = ensure_sw
        procs_box = {"procs": [{"pid": 11, "cmdline": f'"{exe}"'}]}

        def fake_app_procs():
            return list(procs_box["procs"])

        def fake_stop(graceful_wait=1.5):
            events.append(("stop",))
            procs_box["procs"] = []

        patcher._app_processes = fake_app_procs
        patcher.stop_codex_processes = fake_stop
        state = {"cdp": False}
        patcher.cdp_alive = lambda port, timeout=0.6: bool(state["cdp"] and port == 9555)
        popens: list[tuple] = []

        def fake_popen(args, **kw):
            popens.append((args, kw))
            events.append(("popen", args))
            state["cdp"] = True
            return types.SimpleNamespace(pid=555)

        patcher.subprocess.Popen = fake_popen
        patcher.port_is_free = lambda port: True
        patcher.read_debug_port = lambda: 9555
        patcher.read_upstream_proxy = lambda: ""
        patcher.write_debug_port = lambda p: True
        res2 = patcher.launch_codex()
        check(
            "launcher starts switcher before bare relaunch",
            events and events[0][0] == "sw" and any(e[0] == "stop" for e in events) and len(popens) == 1,
            str(events),
        )
        args2, kw2 = popens[0]
        check(
            "launcher bare restart passes debug flags and route",
            args2[0] == str(exe)
            and "--remote-debugging-port=9555" in args2
            and "--disable-quic" in args2
            and "--proxy-server=http://127.0.0.1:10809" in args2,
            str(args2),
        )
        check(
            "launcher bare restart has loopback no_proxy env",
            "127.0.0.1" in kw2.get("env", {}).get("NO_PROXY", "")
            and kw2.get("env", {}).get("HTTP_PROXY") == "http://127.0.0.1:10809",
            str({k: kw2.get("env", {}).get(k) for k in ("NO_PROXY", "HTTP_PROXY")}),
        )
        check(
            "launcher bare restart reports cdp ok",
            res2.get("ok") is True and res2.get("cdp") is True and res2.get("port") == 9555 and res2.get("switcher") is True,
            str(res2),
        )

        # 3) Switcher autostart detection / registry write (fake winreg).
        switcher_exe = tmp / "CodexAccountSwitcher.exe"
        switcher_exe.write_bytes(b"MZ")
        patcher.find_switcher_exe = lambda: None
        check("autostart empty when switcher missing", patcher.ensure_switcher_autostart(dry_run=True) == "")

        class FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        fake_reg = types.SimpleNamespace(HKEY_CURRENT_USER=object(), REG_SZ=1, KEY_READ=1, KEY_SET_VALUE=2, values={})
        fake_reg.OpenKey = lambda root, path, reserved=0, access=0: FakeKey()
        fake_reg.QueryValueEx = lambda key, name: (fake_reg.values[name], 1) if name in fake_reg.values else (_ for _ in ()).throw(OSError())
        fake_reg.SetValueEx = lambda key, name, reserved, typ, val: fake_reg.values.__setitem__(name, val)
        patcher.winreg = fake_reg
        patcher.find_switcher_exe = lambda: switcher_exe
        cmd_dry = patcher.ensure_switcher_autostart(dry_run=True)
        check(
            "autostart dry-run reports planned command",
            cmd_dry == f'"{switcher_exe}"' and patcher.RUN_NAME not in fake_reg.values,
            f"{cmd_dry} {fake_reg.values}",
        )
        cmd_real = patcher.ensure_switcher_autostart(dry_run=False)
        check(
            "autostart writes switcher command",
            cmd_real == f'"{switcher_exe}"' and fake_reg.values.get(patcher.RUN_NAME) == cmd_real,
            f"{cmd_real} {fake_reg.values}",
        )

        # 4) Launcher main surfaces missing switcher / dead CDP instead of silent success.
        def run_launch_main(fake_res):
            saved_launch = patcher.launch_codex
            saved_log = patcher.log
            patcher.launch_codex = lambda dry_run=False: fake_res
            patcher.log = lambda *a, **k: None
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = patcher.main(["--launch", "--no-ui"])
            finally:
                patcher.launch_codex = saved_launch
                patcher.log = saved_log
            return rc, buf.getvalue()

        rc, out = run_launch_main({"ok": True, "switcher": False, "cdp": True, "port": 9555})
        check("launcher main errors when switcher missing", rc == 1 and "не найден" in out, f"{rc} {out!r}")
        rc, out = run_launch_main({"ok": False, "switcher": True, "cdp": False, "port": 9555})
        check("launcher main errors when cdp missing", rc == 1 and "не ответил" in out, f"{rc} {out!r}")
        rc, out = run_launch_main({"ok": True, "switcher": True, "cdp": True, "port": 9555})
        check("launcher main succeeds when wired", rc == 0, f"{rc} {out!r}")
    finally:
        for k, v in saved.items():
            if k == "Popen":
                patcher.subprocess.Popen = v
            elif k == "winreg":
                patcher.winreg = v
            elif k == "launch_codex":
                patcher.launch_codex = v
            else:
                setattr(patcher, k, v)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    # Keep the real manager log clean: silence log() in app modules while self-testing.
    import app.common as _common

    mods = [_common, store_mod, upstream, manager_mod]
    saved = [(m, m.log) for m in mods]
    for m, _ in saved:
        m.log = lambda *a, **k: None
    tests = [
        test_window_labels,
        test_usage_parsing,
        test_identity,
        test_dpapi,
        test_store,
        test_build_state,
        test_auto_switch,
        test_auto_continue,
        test_expired_guard,
        test_login_error_path,
        test_windowless_login,
        test_default_login_flow,
        test_local_network_bypass,
        test_network_errors,
        test_netfix_route,
        test_reconcile,
        test_tray_and_port,
        test_gui_state,
        test_project_paths,
        test_codex_discovery,
        test_codex_launch_and_guard,
        test_patcher,
        test_patcher_launcher,
    ]
    try:
        for t in tests:
            t()
    except AssertionError as e:
        print("FAIL:", e)
        return 1
    finally:
        for m, fn in saved:
            m.log = fn
    print(f"\nAll {PASS} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
