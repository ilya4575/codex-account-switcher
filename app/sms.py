# Codex Account Switcher — SMS-activation providers for in-app phone verification.

# Language: Python 3.9+, file: app/sms.py, target: Windows 11
# Used only when a login/registration step asks for a phone number. Wraps two
# real activation services behind one interface. Provider catalogs change often:
# a product/country may be unavailable — the caller surfaces that as an error.

from __future__ import annotations

import time
from typing import Any, Optional

import requests


class SmsError(RuntimeError):
    pass


class SmsProvider:
    """get_number() -> (activation_id, phone_e164); wait_code(id) -> code."""

    def get_number(self) -> tuple[str, str]:
        raise NotImplementedError

    def wait_code(self, activation_id: str, timeout: float = 180.0) -> str:
        raise NotImplementedError

    def finish(self, activation_id: str) -> None:
        pass

    def cancel(self, activation_id: str) -> None:
        pass


class FiveSim(SmsProvider):
    """5sim.net v1 API. product default 'openai', country default 'russia'."""

    BASE = "https://5sim.net/v1"

    def __init__(self, api_key: str, product: str = "openai", country: str = "russia", operator: str = "any"):
        self.api_key = api_key
        self.product = product
        self.country = country
        self.operator = operator
        self._s = requests.Session()
        self._s.headers.update({"Authorization": f"Bearer {api_key}", "Accept": "application/json"})

    def get_number(self) -> tuple[str, str]:
        url = f"{self.BASE}/user/buy/activation/{self.country}/{self.operator}/{self.product}"
        r = self._s.get(url, timeout=30)
        if r.status_code != 200:
            raise SmsError(f"5sim buy HTTP {r.status_code}: {r.text[:160]}")
        d = r.json()
        aid = str(d.get("id") or "")
        phone = str(d.get("phone") or "")
        if not aid or not phone:
            raise SmsError(f"5sim: пустой ответ на buy: {d}")
        if not phone.startswith("+"):
            phone = "+" + phone
        return aid, phone

    def wait_code(self, activation_id: str, timeout: float = 180.0) -> str:
        end = time.time() + timeout
        while time.time() < end:
            r = self._s.get(f"{self.BASE}/user/check/{activation_id}", timeout=20)
            if r.status_code == 200:
                d = r.json()
                for sms in d.get("sms") or []:
                    code = (sms.get("code") or "").strip()
                    if code:
                        return code
                if d.get("status") in ("canceled", "banned", "finished"):
                    raise SmsError(f"5sim: активация в статусе {d.get('status')}")
            time.sleep(3)
        raise SmsError("5sim: код не пришёл за отведённое время")

    def finish(self, activation_id: str) -> None:
        try:
            self._s.get(f"{self.BASE}/user/finish/{activation_id}", timeout=20)
        except Exception:
            pass

    def cancel(self, activation_id: str) -> None:
        try:
            self._s.get(f"{self.BASE}/user/cancel/{activation_id}", timeout=20)
        except Exception:
            pass


class SmsActivate(SmsProvider):
    """sms-activate.org API. service default 'dr' (OpenAI/other); set your own."""

    BASE = "https://api.sms-activate.org/stubs/handler_api.php"

    def __init__(self, api_key: str, service: str = "dr", country: int = 0):
        self.api_key = api_key
        self.service = service
        self.country = country
        self._s = requests.Session()

    def _call(self, **params: Any) -> str:
        params.update({"api_key": self.api_key})
        r = self._s.get(self.BASE, params=params, timeout=30)
        if r.status_code != 200:
            raise SmsError(f"sms-activate HTTP {r.status_code}")
        return (r.text or "").strip()

    def get_number(self) -> tuple[str, str]:
        out = self._call(action="getNumber", service=self.service, country=self.country)
        if not out.startswith("ACCESS_NUMBER"):
            raise SmsError(f"sms-activate: {out[:160]}")
        _, aid, phone = out.split(":")
        if not phone.startswith("+"):
            phone = "+" + phone
        return aid, phone

    def wait_code(self, activation_id: str, timeout: float = 180.0) -> str:
        end = time.time() + timeout
        while time.time() < end:
            out = self._call(action="getStatus", id=activation_id)
            if out.startswith("STATUS_OK"):
                return out.split(":")[1].strip()
            if out in ("STATUS_CANCEL",):
                raise SmsError("sms-activate: активация отменена")
            time.sleep(3)
        raise SmsError("sms-activate: код не пришёл за отведённое время")

    def finish(self, activation_id: str) -> None:
        try:
            self._call(action="setStatus", status=6, id=activation_id)
        except Exception:
            pass

    def cancel(self, activation_id: str) -> None:
        try:
            self._call(action="setStatus", status=8, id=activation_id)
        except Exception:
            pass


def make_provider(creds: dict[str, Any]) -> Optional[SmsProvider]:
    """Build a provider from login credentials, or None when phone is manual."""
    prov = str(creds.get("sms_provider") or "manual").lower()
    key = str(creds.get("sms_api_key") or "").strip()
    if prov == "manual" or not key:
        return None
    if prov == "5sim":
        return FiveSim(key, product=str(creds.get("sms_product") or "openai"),
                       country=str(creds.get("sms_country") or "russia"))
    if prov in ("smsactivate", "sms-activate", "sms_activate"):
        return SmsActivate(key, service=str(creds.get("sms_product") or "dr"),
                           country=int(creds.get("sms_country") or 0))
    raise SmsError(f"неизвестный SMS-провайдер: {prov}")
