# Language: Python 3.9+, file: app/netfix.py, target: Windows 11
# Local no-VPN bypass for OpenAI domains: DNS over raw UDP (ignores the polluted hosts file)
# + HTTP CONNECT proxy that fragments the TLS ClientHello so DPI cannot match the SNI.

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

from .common import TMP_DIR, ensure_dirs, log

DNS_SERVERS = ("1.1.1.1", "8.8.8.8")
_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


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
        chunk = sock.recv(need - len(buf))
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
                    port = int(port_s)
                else:
                    host, port = target, 443
                host = host.strip("[]")
                ips = resolve_host(host)
                if not ips:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    return
                last_err: Optional[Exception] = None
                for ip in ips:
                    try:
                        upstream = socket.create_connection((ip, port), timeout=5.0)
                        break
                    except Exception as e:
                        last_err = e
                        upstream = None
                if upstream is None:
                    log(f"netfix: CONNECT {host}:{port} failed: {last_err}")
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    return
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _relay_tls(client, upstream, rest)
            else:
                # Plain HTTP via proxy: rewrite absolute URI to origin-form and splice.
                from urllib.parse import urlsplit
                u = urlsplit(target)
                host = u.hostname or ""
                port = u.port or 80
                path = (u.path or "/") + (("?" + u.query) if u.query else "")
                ips = resolve_host(host)
                if not ips:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    return
                upstream = socket.create_connection((ips[0], port), timeout=5.0)
                new_lines = [f"{parts[0]} {path} {parts[2] if len(parts) > 2 else 'HTTP/1.1'}".encode("latin-1", "replace")]
                new_lines.extend(lines[1:])
                upstream.sendall(b"\r\n".join(new_lines) + b"\r\n\r\n" + rest)
                client.settimeout(None)
                upstream.settimeout(None)
                _bridge(client, upstream)
        except Exception as e:
            try:
                log(f"netfix: proxy error: {type(e).__name__}: {e}")
            except Exception:
                pass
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
            log(f"netfix: local bypass proxy on {_proxy.url}")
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


def apply_env(env: dict[str, str]) -> dict[str, str]:
    env.update(proxy_env())
    return env


def request_proxies() -> Optional[dict[str, str]]:
    url = proxy_url()
    return {"http": url, "https": url} if url else None


def open_login_browser(url: str) -> bool:
    """Open the OAuth URL in Edge/Chrome forced through the fragmenting proxy."""
    proxy = ensure_proxy()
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
        args = [
            str(cand),
            f"--proxy-server={proxy.url}",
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
            log(f"netfix: opened login page in {Path(cand).name} via {proxy.url}")
            return True
        except Exception as e:
            log(f"netfix: browser launch failed: {e}")
    try:
        import webbrowser
        return bool(webbrowser.open_new_tab(url))
    except Exception:
        return False
