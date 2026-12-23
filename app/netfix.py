# Language: Python 3.9+, file: app/netfix.py, target: Windows 11
# Local route manager for OpenAI domains:
#   * optional upstream chain (Windows system proxy / HTTP(S)_PROXY / SOCKS5 / manual override)
#   * raw UDP DNS (ignores a polluted hosts file) + direct TCP with fragmented TLS ClientHello
#     as a DPI-only fallback when no upstream proxy is configured.
#
# The local HTTP CONNECT proxy is the single endpoint handed to Codex, login browsers and our
# own HTTP client. It decides per connection whether to tunnel through the user's VPN/proxy
# (giving a supported egress country) or to dial directly with ClientHello fragmentation.
# Without an upstream (no VPN/proxy) OpenAI still rejects the home IP by region; DPI bypass
# alone cannot change the egress country.

from __future__ import annotations

import os
import random
import select
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from .common import TMP_DIR, ensure_dirs, log

DNS_SERVERS = ("1.1.1.1", "8.8.8.8")
_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}
_OFF_VALUES = {"off", "none", "direct", "disable", "disabled", "0", "false", "no"}


# --------------------------------------------------------------------------- raw DNS (bypasses hosts)


def _encode_name(name: str) -> bytes:
    parts = [p for p in name.rstrip(".").split(".") if p]
    return b"".join(bytes([len(p)]) + p.encode("ascii", "ignore") for p in parts) + b"\x00"


def _skip_name(data: bytes, idx: int) -> int:
    while idx < len(data):
        n = data[idx]
        if n == 0:
            return idx + 1
        if n & 0xC0 == 0xC0:
            return idx + 2
        idx += 1 + n
    return len(data)


def _dns_query(name: str, server: str, timeout: float = 2.0) -> list[str]:
    tid = random.randint(0, 0xFFFF)
    packet = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + _encode_name(name) + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(packet, (server, 53))
        data, _ = s.recvfrom(4096)
    finally:
        s.close()
    if len(data) < 12:
        return []
    _, flags, qd, an, _, _ = struct.unpack(">HHHHHH", data[:12])
    if flags & 0x000F:
        return []
    idx = 12
    for _ in range(qd):
        idx = _skip_name(data, idx) + 4
    out: list[str] = []
    for _ in range(an):
        idx = _skip_name(data, idx)
        if idx + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[idx:idx + 10])
        idx += 10
        if rtype == 1 and rdlen == 4 and idx + 4 <= len(data):
            out.append(socket.inet_ntoa(data[idx:idx + 4]))
        idx += rdlen
    return out


_dns_cache: dict[str, tuple[float, list[str]]] = {}
_dns_lock = threading.Lock()


def resolve_host(host: str, timeout: float = 2.0) -> list[str]:
    """Resolve A records via direct UDP DNS so polluted hosts entries are ignored."""
    host = host.strip("[]").lower()
    try:
        socket.inet_aton(host)
        return [host]
    except OSError:
        pass
    if host in _LOCAL_NAMES:
        return ["127.0.0.1"]
    now = time.time()
    with _dns_lock:
        cached = _dns_cache.get(host)
        if cached and cached[0] > now:
            return cached[1]
    ips: list[str] = []
    for server in DNS_SERVERS:
        try:
            ips = _dns_query(host, server, timeout)
        except Exception:
            ips = []
        if ips:
            break
    if not ips:
        try:
            ips = sorted({x[4][0] for x in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)})
        except Exception:
            ips = []
    if ips:
        with _dns_lock:
            _dns_cache[host] = (now + 60.0, ips)
    return ips


# --------------------------------------------------------------------------- upstream proxy chain


def _normalize_proxy_url(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        u = urlsplit(raw)
        scheme = (u.scheme or "").lower()
        if scheme not in ("http", "https", "socks5", "socks5h"):
            return None
        if not u.hostname or not u.port:
            return None
        host = u.hostname
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        auth = ""
        if u.username is not None:
            from urllib.parse import quote, unquote

            user = quote(unquote(u.username), safe="")
            pwd = quote(unquote(u.password or ""), safe="") if u.password is not None else ""
            auth = f"{user}:{pwd}@" if u.password is not None else f"{user}@"
        return f"{scheme}://{auth}{host}:{u.port}"
    except Exception:
        return None


def normalize_proxy_url(raw: Optional[str]) -> Optional[str]:
    """Public validator used by the GUI/settings path; returns a canonical URL or None."""
    return _normalize_proxy_url(raw)


def is_off_value(raw: Optional[str]) -> bool:
    return str(raw or "").strip().lower() in _OFF_VALUES


def _parse_proxy_url(url: str) -> tuple[str, str, int]:
    scheme, host, port, _user, _pwd = _parse_proxy_parts(url)
    return scheme, host, port


def _parse_proxy_parts(url: str) -> tuple[str, str, int, Optional[str], Optional[str]]:
    from urllib.parse import unquote

    u = urlsplit(url if "://" in url else "http://" + url)
    scheme = (u.scheme or "http").lower()
    host = (u.hostname or "127.0.0.1").strip("[]")
    port = int(u.port or (1080 if scheme.startswith("socks") else 8080))
    user = unquote(u.username) if u.username is not None else None
    pwd = unquote(u.password) if u.password is not None else None
    return scheme, host, port, user, pwd


def _read_system_proxy_url() -> Optional[str]:
    """Windows WinINET proxy (what the user enabled in Settings / VPN client)."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(k, "ProxyServer")
            server = str(server or "").strip()
            if not server:
                return None
            if "=" in server:
                parts: dict[str, str] = {}
                for chunk in server.split(";"):
                    if "=" in chunk:
                        proto, addr = chunk.split("=", 1)
                        parts[proto.strip().lower()] = addr.strip()
                addr = parts.get("https") or parts.get("http") or parts.get("socks") or next(iter(parts.values()), "")
            else:
                addr = server
            return _normalize_proxy_url(addr)
    except Exception:
        return None


def _env_proxy_url() -> Optional[str]:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key)
        if not val:
            continue
        url = _normalize_proxy_url(val)
        if url and not _is_self_proxy(url):
            return url
    return None


def _is_self_proxy(url: Optional[str]) -> bool:
    if not url or _proxy is None:
        return False
    try:
        _scheme, host, port = _parse_proxy_url(url)
        return port == _proxy.port and host.lower() in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


_upstream_lock = threading.Lock()
_upstream_pref: Optional[str] = None  # None = auto, "" = force direct, url = explicit proxy


def set_upstream_preference(raw: Optional[str]) -> None:
    """None/empty = auto (system proxy, then env proxy); 'off'/'direct' = DPI bypass only; URL = explicit proxy."""
    global _upstream_pref
    text = str(raw or "").strip()
    if not text:
        with _upstream_lock:
            _upstream_pref = None
        clear_route_cache()
        return
    if text.lower() in _OFF_VALUES:
        with _upstream_lock:
            _upstream_pref = ""
        clear_route_cache()
        return
    norm = _normalize_proxy_url(text)
    with _upstream_lock:
        _upstream_pref = norm  # invalid value falls back to auto
    clear_route_cache()


def get_upstream_preference() -> str:
    with _upstream_lock:
        return _upstream_pref or ""


def upstream_proxy() -> Optional[str]:
    """Return the current upstream proxy URL (VPN/system proxy) or None for direct DPI bypass."""
    env_raw = os.environ.get("CODEX_SWITCHER_UPSTREAM_PROXY")
    if env_raw is not None and str(env_raw).strip() != "":
        val = str(env_raw).strip()
        if val.lower() in _OFF_VALUES:
            return None
        norm = _normalize_proxy_url(val)
        if norm:
            return norm
    with _upstream_lock:
        pref = _upstream_pref
    if pref == "":
        return None
    if pref:
        return pref
    for url in (_read_system_proxy_url(), _env_proxy_url()):
        if url and not _is_self_proxy(url):
            return url
    return None


_ROUTE_LOCK = threading.Lock()
_ROUTE_CACHE = {"at": 0.0, "route": None}
_ROUTE_TTL = 8.0
_TUN_CACHE = {"at": 0.0, "value": False}
_TUN_KEYWORDS = (
    "tun", "wintun", "tap", "wireguard", "vpn", "clash", "mihomo",
    "sing-box", "singbox", "xray", "v2ray", "outline", "tgws", "proxy",
)
_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def clear_route_cache() -> None:
    with _ROUTE_LOCK:
        _ROUTE_CACHE["at"] = 0.0
        _ROUTE_CACHE["route"] = None
        _TUN_CACHE["at"] = 0.0


def _proxy_reachable(url: str, timeout: float = 0.5) -> bool:
    try:
        _scheme, host, port, _user, _pwd = _parse_proxy_parts(url)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _tun_adapter_active(force: bool = False) -> bool:
    """True when the default IPv4 route goes through a TUN/TAP/VPN adapter."""
    now = time.time()
    with _ROUTE_LOCK:
        if not force and now - float(_TUN_CACHE["at"] or 0.0) < 8.0:
            return bool(_TUN_CACHE["value"])
    value = False
    try:
        script = (
            "$r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue "
            "| Sort-Object @{Expression={$_.RouteMetric + $_.InterfaceMetric}} | Select-Object -First 1; "
            "if ($r) { $a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex -ErrorAction SilentlyContinue; "
            "if ($a) { $a.Name + '|' + $a.InterfaceDescription } }"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip().lower()
        value = bool(out) and any(k in out for k in _TUN_KEYWORDS)
    except Exception:
        value = False
    with _ROUTE_LOCK:
        _TUN_CACHE["at"] = now
        _TUN_CACHE["value"] = value
    return value


def _route_label(mode: str, proxy: str) -> str:
    if mode == "upstream":
        try:
            _scheme, host, port = _parse_proxy_url(proxy)
            return f"VPN/прокси {host}:{port} (напрямую, без netfix)"
        except Exception:
            return "VPN/прокси (напрямую, без netfix)"
    if mode == "tun":
        return "VPN TUN (напрямую, без netfix)"
    return "Обход DPI (netfix) — VPN/прокси не найден"


def resolve_route(force: bool = False) -> dict:
    """Pick the egress path for Codex and our own HTTP calls.

    upstream - VPN/proxy is up: use the proxy URL directly (native Chromium/requests), no netfix.
    tun      - VPN TUN mode: no proxy at all, OS routes traffic, no netfix.
    direct   - no VPN: local netfix DPI-bypass proxy as the last resort.
    """
    global _ROUTE_CACHE
    now = time.time()
    with _ROUTE_LOCK:
        cached = _ROUTE_CACHE.get("route")
        if not force and cached and now - float(_ROUTE_CACHE.get("at") or 0.0) < _ROUTE_TTL:
            return dict(cached)
    env_raw = os.environ.get("CODEX_SWITCHER_UPSTREAM_PROXY")
    with _upstream_lock:
        pref = _upstream_pref
    mode = None
    proxy = ""
    if env_raw is not None and str(env_raw).strip() != "":
        val = str(env_raw).strip()
        if val.lower() in _OFF_VALUES:
            mode = "direct"
        else:
            norm = _normalize_proxy_url(val)
            if norm:
                mode, proxy = "upstream", norm
    if mode is None:
        if pref == "":
            mode = "direct"
        elif pref:
            mode, proxy = "upstream", pref
        else:
            cand = None
            for url in (_read_system_proxy_url(), _env_proxy_url()):
                if url and not _is_self_proxy(url):
                    cand = url
                    break
            if cand and _proxy_reachable(cand):
                mode, proxy = "upstream", cand
            elif _tun_adapter_active():
                mode = "tun"
            else:
                mode = "direct"
    route = {
        "mode": mode,
        "proxy": proxy,
        "use_netfix": mode == "direct",
        "label": _route_label(mode, proxy),
    }
    with _ROUTE_LOCK:
        _ROUTE_CACHE = {"at": now, "route": dict(route)}
    return route


def route_info() -> dict:
    """Human-readable description of the current egress route (for GUI / logs / diagnostics)."""
    r = resolve_route()
    local = _proxy.url if (_proxy is not None and _proxy.is_alive()) else ""
    return {
        "mode": r["mode"],
        "upstream": r["proxy"],
        "local": local,
        "label": r["label"],
        "use_netfix": bool(r["use_netfix"]),
    }


def requests_proxies(force: bool = False):
    """requests/urllib3 proxies: direct VPN proxy, none for TUN, netfix as fallback."""
    r = resolve_route(force)
    if r["mode"] == "upstream":
        return {"http": r["proxy"], "https": r["proxy"]}
    if r["mode"] == "tun":
        return None
    return request_proxies()


def browser_proxy_url(force: bool = False) -> str:
    """--proxy-server value for child Chromium processes: '' means no proxy flag at all."""
    r = resolve_route(force)
    if r["mode"] == "upstream":
        return r["proxy"]
    if r["mode"] == "tun":
        return ""
    try:
        return ensure_proxy().url
    except Exception:
        return ""


_log_lock = threading.Lock()
_log_times: dict[str, float] = {}


def _log_throttled(key: str, msg: str, interval: float = 20.0) -> None:
    now = time.time()
    with _log_lock:
        if now - _log_times.get(key, 0.0) < interval:
            return
        _log_times[key] = now
        if len(_log_times) > 512:
            _log_times.clear()
    try:
        log(msg)
    except Exception:
        pass


# --------------------------------------------------------------------------- TLS ClientHello fragmentation


def _send_fragmented(upstream: socket.socket, data: bytes) -> None:
    """Send a TLS record in tiny TCP segments; DPI needs the whole SNI, the server does not."""
    try:
        upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    i = 0
    n = len(data)
    while i < n:
        step = 1 if i < 5 else 2
        upstream.sendall(data[i:i + step])
        i += step
        if i % 7 == 0:
            time.sleep(0.002)


def _recv_exact(sock: socket.socket, need: int, initial: bytes = b"") -> bytes:
    buf = bytearray(initial)
    while len(buf) < need:
        try:
            chunk = sock.recv(need - len(buf))
        except socket.timeout:
            break
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _recv_until(sock: socket.socket, marker: bytes, limit: int = 65536) -> bytes:
    buf = bytearray()
    while marker not in buf and len(buf) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _bridge(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    try:
        while True:
            r, _, _ = select.select(socks, [], [], 60.0)
            if not r:
                continue
            for s in r:
                other = b if s is a else a
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    try:
                        other.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    return
                try:
                    other.sendall(data)
                except OSError:
                    return
    except Exception:
        return


def _relay_tls(client: socket.socket, upstream: socket.socket, initial: bytes) -> None:
    # Pull the first TLS record (ClientHello); fragment only that one, then raw splice.
    try:
        client.settimeout(8.0)
        buf = bytearray(initial)
        while len(buf) < 5:
            chunk = client.recv(5 - len(buf))
            if not chunk:
                return
            buf.extend(chunk)
        if buf[0] == 0x16 and buf[1] == 0x03:
            length = int.from_bytes(buf[3:5], "big")
            total = 5 + length
            while len(buf) < total:
                chunk = client.recv(total - len(buf))
                if not chunk:
                    return
                buf.extend(chunk)
            _send_fragmented(upstream, bytes(buf[:total]))
            if len(buf) > total:
                upstream.sendall(bytes(buf[total:]))
            client.settimeout(None)
            upstream.settimeout(None)
            _bridge(client, upstream)
            return
        # Not TLS: pass bytes straight through.
        if buf:
            upstream.sendall(bytes(buf))
        client.settimeout(None)
        upstream.settimeout(None)
        _bridge(client, upstream)
    except Exception:
        return


# --------------------------------------------------------------------------- upstream tunnel builders


def _socks5_tunnel(
    proxy_host: str,
    proxy_port: int,
    host: str,
    port: int,
    timeout: float,
    user: Optional[str] = None,
    password: Optional[str] = None,
) -> socket.socket:
    s = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        s.settimeout(timeout)
        methods = b"\x02\x00" if user is not None else b"\x00"
        s.sendall(b"\x05" + bytes([len(methods)]) + methods)
        rep = _recv_exact(s, 2)
        if len(rep) < 2 or rep[0] != 5:
            raise OSError("SOCKS5 bad greeting")
        if rep[1] == 0x02:
            if user is None:
                raise OSError("SOCKS5 requires authentication (use socks5://user:pass@host:port)")
            ub = user.encode("utf-8")[:255]
            pb = (password or "").encode("utf-8")[:255]
            s.sendall(b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb)
            ar = _recv_exact(s, 2)
            if len(ar) < 2 or ar[1] != 0:
                raise OSError("SOCKS5 authentication failed")
        elif rep[1] != 0x00:
            raise OSError("SOCKS5 method rejected")
        try:
            addr = b"\x01" + socket.inet_aton(host)
        except OSError:
            hb = host.encode("idna")[:255]
            addr = b"\x03" + bytes([len(hb)]) + hb
        s.sendall(b"\x05\x01\x00" + addr + struct.pack(">H", port))
        head = _recv_exact(s, 4)
        if len(head) < 4 or head[0] != 5 or head[1] != 0:
            code = head[1] if len(head) > 1 else "?"
            raise OSError(f"SOCKS5 connect failed ({code})")
        atyp = head[3]
        if atyp == 1:
            _recv_exact(s, 6)
        elif atyp == 4:
            _recv_exact(s, 18)
        elif atyp == 3:
            ln = _recv_exact(s, 1)
            if not ln:
                raise OSError("SOCKS5 short reply")
            _recv_exact(s, ln[0] + 2)
        else:
            raise OSError("SOCKS5 bad address type")
        s.settimeout(None)
        return s
    except Exception:
        try:
            s.close()
        except OSError:
            pass
        raise


def _http_proxy_tunnel(
    proxy_host: str,
    proxy_port: int,
    host: str,
    port: int,
    timeout: float,
    user: Optional[str] = None,
    password: Optional[str] = None,
) -> socket.socket:
    s = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        s.settimeout(timeout)
        target = f"{host}:{port}"
        req = (
            f"CONNECT {target} HTTP/1.1\r\n"
            f"Host: {target}\r\n"
            "Proxy-Connection: Keep-Alive\r\n"
        )
        if user is not None:
            import base64

            token = base64.b64encode(f"{user}:{password or ''}".encode("utf-8")).decode("ascii")
            req += f"Proxy-Authorization: Basic {token}\r\n"
        req += "\r\n"
        s.sendall(req.encode("latin-1", "replace"))
        head = _recv_until(s, b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace").strip()
        parts = first.split()
        if len(parts) < 2 or parts[1] != "200":
            raise OSError(f"upstream CONNECT rejected: {first[:80] or 'no response'}")
        s.settimeout(None)
        return s
    except Exception:
        try:
            s.close()
        except OSError:
            pass
        raise


def _direct_connect(host: str, port: int, timeout: float = 4.0) -> socket.socket:
    ips = resolve_host(host)
    if not ips:
        raise OSError(f"DNS: {host} not resolved")
    last_err: Optional[Exception] = None
    for ip in ips:
        try:
            s = socket.create_connection((ip, port), timeout=timeout)
            s.settimeout(None)
            return s
        except Exception as e:
            last_err = e
    raise OSError(f"connect {host}:{port} failed: {last_err}")


def _open_target(host: str, port: int, timeout: float = 6.0) -> tuple[socket.socket, str]:
    """Connect to host:port through the configured upstream proxy, else directly (DPI bypass)."""
    host = host.strip("[]")
    if host.lower() in _LOCAL_NAMES:
        return _direct_connect("127.0.0.1", port, timeout=timeout), "local"
    route = resolve_route()
    if route["mode"] in ("direct", "tun"):
        return _direct_connect(host, port, timeout=timeout), "direct"
    up = route["proxy"] or upstream_proxy()
    if up:
        scheme, phost, pport, puser, ppwd = _parse_proxy_parts(up)
        try:
            if scheme.startswith("socks"):
                return _socks5_tunnel(phost, pport, host, port, timeout, puser, ppwd), "upstream:" + up
            return _http_proxy_tunnel(phost, pport, host, port, timeout, puser, ppwd), "upstream:" + up
        except Exception as e:
            # A stale system proxy setting (VPN app closed, registry not reset) must not break
            # direct/TUN connectivity; keep the old direct DPI-bypass fallback.
            safe_up = up.split("@")[-1]
            _log_throttled(
                "upstream-fail:" + safe_up,
                f"netfix: upstream {safe_up} unavailable for {host}:{port} ({e}); fallback to direct DPI bypass",
            )
    return _direct_connect(host, port, timeout=timeout), "direct"


# --------------------------------------------------------------------------- HTTP CONNECT proxy


class BypassProxy(threading.Thread):
    def __init__(self, host: str = "127.0.0.1"):
        super().__init__(daemon=True, name="bypass-proxy")
        self.host = host
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, 0))
        self._srv.listen(64)
        self.port = int(self._srv.getsockname()[1])
        self._stop = threading.Event()
        self.connections = 0
        self.upstream_connections = 0
        self.direct_connections = 0

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def run(self) -> None:
        self._srv.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _addr = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass

    def _handle(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(15.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            if not lines:
                return
            parts = lines[0].decode("latin-1", "replace").split()
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                if ":" in target:
                    host, port_s = target.rsplit(":", 1)
                    try:
                        port = int(port_s)
                    except ValueError:
                        port = 443
                else:
                    host, port = target, 443
                host = host.strip("[]")
                try:
                    upstream, route = _open_target(host, port)
                except Exception as e:
                    _log_throttled(f"connect-fail:{host}:{port}", f"netfix: CONNECT {host}:{port} failed: {e}")
                    try:
                        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    except OSError:
                        pass
                    return
                if route.startswith("upstream"):
                    self.upstream_connections += 1
                elif route == "direct":
                    self.direct_connections += 1
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _relay_tls(client, upstream, rest)
            else:
                # Plain HTTP via proxy: rewrite absolute URI to origin-form and splice.
                u = urlsplit(target)
                host = u.hostname or ""
                port = u.port or 80
                path = (u.path or "/") + (("?" + u.query) if u.query else "")
                try:
                    upstream, _route = _open_target(host, port)
                except Exception as e:
                    _log_throttled(f"http-fail:{host}:{port}", f"netfix: HTTP {host}:{port} failed: {e}")
                    try:
                        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    except OSError:
                        pass
                    return
                new_lines = [f"{parts[0]} {path} {parts[2] if len(parts) > 2 else 'HTTP/1.1'}".encode("latin-1", "replace")]
                new_lines.extend(lines[1:])
                upstream.sendall(b"\r\n".join(new_lines) + b"\r\n\r\n" + rest)
                client.settimeout(None)
                upstream.settimeout(None)
                _bridge(client, upstream)
        except Exception as e:
            _log_throttled(
                "proxy-error:" + type(e).__name__,
                f"netfix: proxy error: {type(e).__name__}: {e}",
            )
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


_proxy: Optional[BypassProxy] = None
_proxy_lock = threading.Lock()


def ensure_proxy() -> BypassProxy:
    global _proxy
    with _proxy_lock:
        if _proxy is None or not _proxy.is_alive():
            _proxy = BypassProxy()
            _proxy.start()
            info = route_info()
            log(f"netfix: local bypass proxy on {_proxy.url}; route -> {info['label']}")
        return _proxy


def proxy_url() -> Optional[str]:
    try:
        return ensure_proxy().url
    except Exception:
        return None


def proxy_env() -> dict[str, str]:
    """Environment variables for child processes (codex.exe, Electron) to route via the local proxy."""
    url = proxy_url()
    if not url:
        return {}
    return {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "ALL_PROXY": url,
        "all_proxy": url,
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
    }


_LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")


def ensure_local_no_proxy(env: dict[str, str] | None = None) -> None:
    """Make sure loopback hosts bypass any system/user proxy in this process.

    requests/urllib merge the Windows registry proxy even when the user env has no
    NO_PROXY, turning CDP probes to 127.0.0.1:<port> into proxied requests.
    """
    target = os.environ if env is None else env
    for key in ("NO_PROXY", "no_proxy"):
        parts = [p.strip() for p in str(target.get(key) or "").split(",") if p.strip()]
        seen = {p.lower() for p in parts}
        for host in _LOOPBACK_NO_PROXY:
            if host.lower() not in seen:
                parts.append(host)
                seen.add(host.lower())
        target[key] = ",".join(parts)


def apply_env(env: dict[str, str]) -> dict[str, str]:
    r = resolve_route()
    if r["mode"] == "upstream":
        url = r["proxy"]
        for k in _PROXY_ENV_KEYS:
            env[k] = url
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
        return env
    if r["mode"] == "tun":
        for k in _PROXY_ENV_KEYS:
            env.pop(k, None)
        return env
    env.update(proxy_env())
    return env


def request_proxies() -> Optional[dict[str, str]]:
    url = proxy_url()
    return {"http": url, "https": url} if url else None


def open_login_browser(url: str) -> bool:
    """Open the OAuth URL in Edge/Chrome: native via VPN/TUN, or through netfix when no VPN."""
    r = resolve_route(force=True)
    tun_mode = False
    if r["mode"] == "upstream":
        proxy_arg = r["proxy"]
        route_label = r["label"]
    elif r["mode"] == "tun":
        proxy_arg = ""
        route_label = r["label"]
        tun_mode = True
    else:
        proxy_arg = ensure_proxy().url
        route_label = route_info()["label"]
    profile = TMP_DIR / "login-browser"
    try:
        ensure_dirs()
        profile.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    candidates = [
        shutil.which("msedge.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if not cand or not Path(cand).exists():
            continue
        args = [str(cand)]
        if tun_mode:
            args.append("--no-proxy-server")
        elif proxy_arg:
            args.append(f"--proxy-server={proxy_arg}")
            # OAuth returns to http://127.0.0.1:1455 — never send loopback through the proxy.
            args.append("--proxy-bypass-list=127.0.0.1;localhost;[::1]")
        args += [
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-quic",
            url,
        ]
        try:
            subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            log(f"netfix: opened login page in {Path(cand).name} via {proxy_arg or 'system/TUN'} (route: {route_label})")
            return True
        except Exception as e:
            log(f"netfix: browser launch failed: {e}")
    try:
        import webbrowser
        return bool(webbrowser.open_new_tab(url))
    except Exception:
        return False
