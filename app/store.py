# Codex Account Switcher — encrypted profile store

# Language: Python 3.14, Windows 11
# Target: per-account auth.json blobs protected with Windows DPAPI (current user)

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from . import dpapi
from .common import (
    AUTH_PATH,
    DATA_DIR,
    MAX_ACCOUNTS,
    PROFILES_DIR,
    atomic_write_bytes,
    atomic_write_text,
    auth_identity,
    ensure_dirs,
    is_chatgpt_auth,
    iso_now,
    log,
    now,
    profile_id_for,
    read_auth_file,
)

STORE_PATH = DATA_DIR / "profiles.json"


class StoreError(Exception):
    pass


class ProfileStore:
    def __init__(self, path: Path = STORE_PATH):
        ensure_dirs()
        self.path = path
        self._lock = threading.RLock()
        self.data: dict[str, Any] = {}
        self._load_or_bootstrap()

    # ------------------------------------------------------------------ load/save
    def _default(self) -> dict[str, Any]:
        return {
            "version": 1,
            "active_id": None,
            "auto_switch": True,
            "auto_continue": True,
            "continue_text": "Продолжай",
            "launch_app_on_start": True,
            "show_pill": True,
            "debug_port": 0,
            "cdp_port_mode": "auto",
            "profiles": [],
            "created_at": iso_now(),
        }

    def _load_or_bootstrap(self) -> None:
        with self._lock:
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("profiles"), list):
                        base = self._default()
                        base.update(raw)
                        self.data = base
                        # Repair missing fields on old records.
                        for p in self.data["profiles"]:
                            p.setdefault("usage", None)
                            p.setdefault("usage_at", 0)
                            p.setdefault("usage_error", None)
                            p.setdefault("added_at", now())
                        known = {x.get("id") for x in self.data["profiles"]}
                        if self.data.get("active_id") not in known:
                            self.data["active_id"] = self.data["profiles"][0]["id"] if self.data["profiles"] else None
                        return
                except Exception as e:
                    log(f"store: failed to read profiles.json: {e}; restoring from backup copy")
                    bak = self.path.with_suffix(".corrupt.json")
                    try:
                        os.replace(self.path, bak)
                    except Exception:
                        pass
            self.data = self._default()
            self._bootstrap_first_profile()
            self._save()

    def _bootstrap_first_profile(self) -> None:
        auth = read_auth_file(AUTH_PATH)
        if not auth:
            log("store: no original auth.json found; starting with empty profile list")
            return
        try:
            pid = self._upsert_locked(auth, source="original")
            self.data["active_id"] = pid
            log(f"store: imported first account {auth_identity(auth).get('email')} ({pid})")
        except Exception as e:
            log(f"store: bootstrap failed: {e}")

    def _save(self) -> None:
        with self._lock:
            atomic_write_text(self.path, json.dumps(self.data, ensure_ascii=False, indent=1))

    # ------------------------------------------------------------------ crypto blobs
    def _blob_path(self, pid: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in pid)
        return PROFILES_DIR / f"{safe}.bin"

    def _write_blob(self, pid: str, auth: dict[str, Any]) -> None:
        plain = json.dumps(auth, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        enc = dpapi.protect(plain)
        atomic_write_bytes(self._blob_path(pid), enc)

    def _read_blob(self, pid: str) -> dict[str, Any] | None:
        path = self._blob_path(pid)
        if not path.exists():
            return None
        try:
            raw = dpapi.unprotect(path.read_bytes())
            auth = json.loads(raw.decode("utf-8"))
            return auth if is_chatgpt_auth(auth) else None
        except Exception as e:
            log(f"store: could not decrypt profile {pid}: {e}")
            return None

    # ------------------------------------------------------------------ public API
    @property
    def active_id(self) -> str | None:
        with self._lock:
            return self.data.get("active_id")

    @property
    def auto_switch(self) -> bool:
        with self._lock:
            return bool(self.data.get("auto_switch", True))

    def set_auto_switch(self, value: bool) -> None:
        with self._lock:
            self.data["auto_switch"] = bool(value)
            self._save()

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.data.get(key, default)

    def update_settings(self, **fields: Any) -> None:
        with self._lock:
            self.data.update(fields)
            self._save()

    def profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.data["profiles"])

    def get_profile(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            for p in self.data["profiles"]:
                if p["id"] == pid:
                    return copy.deepcopy(p)
        return None

    def find_by_account(self, account_id: str) -> dict[str, Any] | None:
        with self._lock:
            for p in self.data["profiles"]:
                if p.get("account_id") == account_id or p.get("id") == account_id:
                    return copy.deepcopy(p)
        return None

    def get_auth(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read_blob(pid)

    def upsert_auth(self, auth: dict[str, Any], source: str = "oauth", make_active: bool = False) -> str:
        with self._lock:
            pid = self._upsert_locked(auth, source=source)
            if make_active or not self.data.get("active_id"):
                self.data["active_id"] = pid
            self._save()
            return pid

    def _upsert_locked(self, auth: dict[str, Any], source: str) -> str:
        ident = auth_identity(auth)
        pid = profile_id_for(ident, auth)
        existing = None
        for p in self.data["profiles"]:
            if p["id"] == pid:
                existing = p
                break
        ts = now()
        if existing is None:
            if len(self.data["profiles"]) >= MAX_ACCOUNTS:
                raise StoreError(f"account limit reached ({MAX_ACCOUNTS})")
            existing = {
                "id": pid,
                "email": ident.get("email") or "",
                "name": ident.get("name") or "",
                "account_id": ident.get("account_id") or "",
                "user_id": ident.get("user_id") or "",
                "plan": ident.get("plan") or "",
                "source": source,
                "added_at": ts,
                "updated_at": ts,
                "last_used_at": 0.0,
                "access_exp": ident.get("access_exp") or 0,
                "usage": None,
                "usage_at": 0.0,
                "usage_error": None,
            }
            self.data["profiles"].append(existing)
            log(f"store: added profile {existing.get('email') or pid} ({pid}) via {source}")
        else:
            # Preserve known contact fields if the token omits them.
            for key in ("email", "name", "account_id", "user_id"):
                if ident.get(key):
                    existing[key] = ident[key]
            if ident.get("plan"):
                existing["plan"] = ident["plan"]
            existing["updated_at"] = ts
            existing["access_exp"] = ident.get("access_exp") or existing.get("access_exp") or 0
            existing["source"] = source if not existing.get("source") else existing["source"]
            # Token refresh/rotation must not blank the last known usage; errors are stale now.
            existing["usage_error"] = None
            log(f"store: updated tokens for {existing.get('email') or pid} ({pid})")
        self._write_blob(pid, auth)
        return pid

    def update_meta(self, pid: str, **fields: Any) -> None:
        with self._lock:
            for p in self.data["profiles"]:
                if p["id"] == pid:
                    p.update(fields)
                    break
            else:
                return
            self._save()

    def update_usage(self, pid: str, usage: dict[str, Any] | None, error: str | None = None) -> None:
        with self._lock:
            for p in self.data["profiles"]:
                if p["id"] == pid:
                    if usage is not None:
                        p["usage"] = usage
                        p["usage_at"] = now()
                        p["usage_error"] = None
                        plan = usage.get("plan")
                        if plan:
                            p["plan"] = plan
                    else:
                        p["usage_at"] = now()
                        p["usage_error"] = error or "нет данных"
                    break
            self._save()

    def set_active(self, pid: str) -> None:
        with self._lock:
            if not any(p["id"] == pid for p in self.data["profiles"]):
                raise StoreError("profile not found")
            self.data["active_id"] = pid
            for p in self.data["profiles"]:
                if p["id"] == pid:
                    p["last_used_at"] = now()
            self._save()

    def delete_profile(self, pid: str) -> None:
        with self._lock:
            self.data["profiles"] = [p for p in self.data["profiles"] if p["id"] != pid]
            if self.data.get("active_id") == pid:
                self.data["active_id"] = self.data["profiles"][0]["id"] if self.data["profiles"] else None
            try:
                self._blob_path(pid).unlink(missing_ok=True)
            except Exception:
                pass
            self._save()
