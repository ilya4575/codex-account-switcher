# Codex Account Switcher — shared helpers

# Language: Python 3.14, Windows 11
# Target: Codex desktop (Store package) account switcher manager

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any


def _resolve_dirs() -> tuple[Path, Path]:
    """Return (state_root, bundled_app_dir).

    Dev mode: project root and its app/ folder.
    Frozen (PyInstaller one-file): bundled resources live in _MEIPASS, while
    persistent state goes to %LOCALAPPDATA%\\CodexAccountSwitcher so the exe
    can be moved or sent to someone else without losing profiles.
    """
    if getattr(sys, "frozen", False):
        res = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        root = Path(os.environ.get("CODEX_SWITCHER_HOME") or (Path(local) / "CodexAccountSwitcher"))
        return root, res / "app"
    root = Path(__file__).resolve().parent.parent
    return root, root / "app"


ROOT, APP_DIR = _resolve_dirs()
DATA_DIR = ROOT / "data"
PROFILES_DIR = DATA_DIR / "profiles"
TMP_DIR = ROOT / "tmp"
LOG_DIR = ROOT / "logs"
BACKUP_DIR = ROOT / "backups"
CODEX_HOME = Path(os.path.expanduser("~/.codex"))
AUTH_PATH = CODEX_HOME / "auth.json"
CONFIG_PATH = CODEX_HOME / "config.toml"

DEBUG_PORT = 9333
APP_NAME = "ChatGPT.exe"
INSTANCE_LOCK = DATA_DIR / "manager.lock"
ASSETS_DIR = APP_DIR / "assets"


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

MAX_ACCOUNTS = 100

APP_VERSION = "1.2.0"
REPO_SLUG = "ilya4575/codex-account-switcher"

# How often (seconds) usage is refreshed.
ACTIVE_USAGE_INTERVAL = 10
OTHER_USAGE_INTERVAL = 120
USAGE_WORKERS = 6


def now() -> float:
    return time.time()


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ensure_dirs() -> None:
    for d in (DATA_DIR, PROFILES_DIR, TMP_DIR, LOG_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}")
    data = text.encode("utf-8")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def b64url_decode(part: str) -> bytes:
    part = part.strip()
    part += "=" * (-len(part) % 4)
    return base64.urlsafe_b64decode(part.encode("ascii"))


def jwt_payload(token: str | None) -> dict[str, Any]:
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = json.loads(b64url_decode(token.split(".")[1]).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def auth_identity(auth: dict[str, Any]) -> dict[str, Any]:
    """Extract account identity from an auth.json structure. Token signatures are not verified."""
    tokens = auth.get("tokens") or {}
    id_claims = jwt_payload(tokens.get("id_token"))
    at_claims = jwt_payload(tokens.get("access_token"))
    auth_claims = id_claims.get("https://api.openai.com/auth") or {}
    at_auth_claims = at_claims.get("https://api.openai.com/auth") or {}
    account_id = (
        tokens.get("account_id")
        or auth_claims.get("chatgpt_account_id")
        or at_auth_claims.get("chatgpt_account_id")
        or ""
    )
    user_id = (
        auth_claims.get("chatgpt_user_id")
        or auth_claims.get("user_id")
        or at_auth_claims.get("chatgpt_user_id")
        or at_auth_claims.get("user_id")
        or ""
    )
    email = id_claims.get("email") or ""
    name = id_claims.get("name") or ""
    plan = auth_claims.get("chatgpt_plan_type") or at_auth_claims.get("chatgpt_plan_type") or ""
    at_exp = at_claims.get("exp") if isinstance(at_claims.get("exp"), (int, float)) else 0
    id_exp = id_claims.get("exp") if isinstance(id_claims.get("exp"), (int, float)) else 0
    return {
        "account_id": str(account_id),
        "user_id": str(user_id),
        "email": email,
        "name": name,
        "plan": str(plan),
        "access_exp": int(at_exp or 0),
        "id_exp": int(id_exp or 0),
    }


def profile_id_for(identity: dict[str, Any], auth: dict[str, Any]) -> str:
    account_id = (identity.get("account_id") or "").strip()
    if account_id:
        return account_id
    # Legacy/edge case: API-key mode or token without account claim.
    tokens = auth.get("tokens") or {}
    seed = tokens.get("refresh_token") or identity.get("email") or tokens.get("access_token") or ""
    import hashlib

    return "local-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def is_chatgpt_auth(auth: Any) -> bool:
    if not isinstance(auth, dict):
        return False
    if auth.get("auth_mode") != "chatgpt":
        return False
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        return False
    return bool(tokens.get("access_token") and tokens.get("account_id"))


def read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def read_auth_file(path: Path = AUTH_PATH) -> dict[str, Any] | None:
    try:
        data = read_json(path)
        return data if is_chatgpt_auth(data) else None
    except Exception:
        return None


def log(msg: str) -> None:
    ensure_dirs()
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_DIR / "manager.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def rotate_log_if_large() -> None:
    p = LOG_DIR / "manager.log"
    try:
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            old = LOG_DIR / "manager.old.log"
            if old.exists():
                old.unlink()
            os.replace(p, old)
    except Exception:
        pass
