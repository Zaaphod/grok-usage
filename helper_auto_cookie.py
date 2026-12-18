#!/usr/bin/env python3
"""helper_auto_cookie.py - automatic grok.com cookie capture for Grok Usage (2026-12-18).

Used by the Grok Usage "Update cookie" button (grok_usage.py).

What it does:
  * Starts Google Chrome with its OWN profile folder
    (%LOCALAPPDATA%\\GrokUsage\\chrome-cookie-profile) and a local DevTools port
    on 127.0.0.1, opening https://grok.com/. your normal Chrome (default
    profile) is never started, touched, or closed.
  * Reads the grok.com cookies of that dedicated profile through the Chrome
    DevTools Protocol (Storage.getCookies) using a small stdlib-only WebSocket
    client (RFC 6455: 16/64-bit lengths, fragmented frames, ping/pong).
  * Checks the cookie against the same lightweight grok.com endpoint and headers
    the app/collector use (GET usage-status?scope=user) so an old expired cookie
    left in the dedicated profile does not count as signed in.
  * Closes ONLY the dedicated Chrome it started (Browser.close over CDP, then
    the launched process tree if it is still running).

Cookie values are never logged, printed, or written anywhere by this module.
Standard library only (plus the requests package Grok Usage already uses).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "GrokUsage" / "chrome-cookie-profile"
GROK_URL = "https://grok.com/"
AUTH_COOKIE_NAMES = ("sso", "sso-rw", "WorkosCursorSessionToken")
CREATE_NO_WINDOW = 0x08000000


class AutoCookieError(Exception):
    pass


# ------------------------------------------------------------------ Chrome
def find_chrome() -> str | None:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_file_info(profile: Path) -> tuple[int, str] | None:
    """Read <profile>\\DevToolsActivePort (port + browser path)."""
    try:
        lines = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
        port = int(lines[0].strip())
        path = lines[1].strip() if len(lines) > 1 else ""
        return port, path
    except (OSError, ValueError, IndexError):
        return None


def browser_ws_url(port: int, profile: Path | None = None, timeout: float = 2.0) -> str | None:
    """Browser-level WebSocket URL from http://127.0.0.1:<port>/json/version."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        url = data.get("webSocketDebuggerUrl")
        if url:
            return str(url)
    except Exception:
        pass
    if profile is not None:
        info = _port_file_info(profile)
        if info and info[0] == port and info[1]:
            return f"ws://127.0.0.1:{port}{info[1]}"
    return None


class DedicatedChrome:
    """The Chrome instance with the dedicated Grok Usage profile."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.profile = PROFILE_DIR
        self.attached_existing = False

    # -- discovery of an already-running dedicated Chrome (same profile) --
    def _existing_port(self) -> int | None:
        info = _port_file_info(self.profile)
        if not info:
            return None
        if browser_ws_url(info[0], self.profile, timeout=1.0):
            return info[0]
        return None

    def launch(self) -> None:
        self.profile.mkdir(parents=True, exist_ok=True)
        port = self._existing_port()
        if port is not None:
            # A dedicated window from an earlier click is still open: reuse it.
            self.port = port
            self.attached_existing = True
            return
        chrome = find_chrome()
        if not chrome:
            raise AutoCookieError("Google Chrome was not found on this PC.")
        self.port = free_port()
        args = [
            chrome,
            f"--user-data-dir={self.profile}",
            f"--remote-debugging-port={self.port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--new-window",
            GROK_URL,
        ]
        try:
            self.proc = subprocess.Popen(args, close_fds=True)
        except OSError as ex:
            raise AutoCookieError(f"Could not start Chrome ({type(ex).__name__}).")

    def wait_ready(self, timeout: float = 25.0, cancel=None) -> str:
        """Wait for the DevTools endpoint; returns the browser WebSocket URL."""
        end = time.time() + timeout
        while time.time() < end:
            if cancel is not None and cancel.is_set():
                raise AutoCookieError("cancelled")
            url = browser_ws_url(self.port, self.profile)
            if url:
                return url
            if self.proc is not None and self.proc.poll() is not None and not self.attached_existing:
                # Chrome handed off to an existing instance of this profile, or exited.
                port = self._existing_port()
                if port is not None:
                    self.port = port
                    self.attached_existing = True
                    continue
            time.sleep(0.4)
        raise AutoCookieError("The Grok sign-in window did not open its debugging connection.")

    def is_running(self) -> bool:
        if self.port is None:
            return False
        return browser_ws_url(self.port, self.profile, timeout=1.0) is not None

    def close(self) -> None:
        """Close ONLY the dedicated Chrome (never your normal Chrome)."""
        url = browser_ws_url(self.port, self.profile, timeout=1.0) if self.port else None
        if url:
            try:
                ws = WSClient(url, timeout=3.0)
                try:
                    ws.call("Browser.close", {}, timeout=3.0)
                finally:
                    ws.close()
            except Exception:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=6.0)
            except Exception:
                # Still running: end only the process tree we started.
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                        capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
        elif self.attached_existing and self.port:
            # Reused window: wait for it to go away; do not kill anything by name.
            end = time.time() + 6.0
            while time.time() < end and browser_ws_url(self.port, self.profile, timeout=1.0):
                time.sleep(0.3)


# ------------------------------------------------------- WebSocket (RFC 6455)
class WSClient:
    def __init__(self, url: str, timeout: float = 10.0) -> None:
        u = urlparse(url)
        if u.scheme != "ws":
            raise AutoCookieError("Unexpected DevTools URL.")
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""
        self._id = 0
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AutoCookieError("DevTools connection closed during handshake.")
            header += chunk
            if len(header) > 65536:
                raise AutoCookieError("DevTools handshake too large.")
        head, _, rest = header.partition(b"\r\n\r\n")
        if b" 101" not in head.split(b"\r\n", 1)[0]:
            raise AutoCookieError("DevTools refused the WebSocket connection.")
        self._buf = rest

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise AutoCookieError("DevTools connection closed.")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        """Next complete text message (joins fragmented frames; answers pings)."""
        parts: list[bytes] = []
        msg_op: int | None = None
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:
                raise AutoCookieError("DevTools connection closed.")
            if opcode in (0x1, 0x2):
                msg_op = opcode
                parts = [payload]
            elif opcode == 0x0:
                parts.append(payload)
            if fin and msg_op is not None:
                return b"".join(parts).decode("utf-8", "replace")

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        self._id += 1
        mid = self._id
        self.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            self.sock.settimeout(max(0.5, end - time.time()))
            msg = json.loads(self.recv_text())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise AutoCookieError(f"DevTools error on {method}.")
                return msg.get("result") or {}
        raise AutoCookieError(f"DevTools timed out on {method}.")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ------------------------------------------------------------------ cookies
def _domain_matches_grok(domain: str) -> bool:
    d = (domain or "").lstrip(".").lower()
    return d == "grok.com" or d.endswith(".grok.com")


def read_grok_cookies(ws_url: str) -> list[dict]:
    ws = WSClient(ws_url, timeout=8.0)
    try:
        try:
            res = ws.call("Storage.getCookies", {})
        except AutoCookieError:
            res = ws.call("Storage.getCookies", {"browserContextId": None})
        cookies = res.get("cookies") or []
    finally:
        ws.close()
    return [c for c in cookies if _domain_matches_grok(str(c.get("domain", "")))]


def build_cookie_header(cookies: list[dict]) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    # Host cookies and more specific paths first is not required; keep Chrome order.
    for c in cookies:
        name = str(c.get("name", ""))
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={c.get('value', '')}")
    return "; ".join(parts)


DASHBOARD_URL = "https://grok.com/dashboard/usage"
BILLING_COOKIE_NAME = "WorkosCursorSessionToken"


def has_billing_cookie(cookies: list[dict]) -> bool:
    """True when the grok.com dashboard (billing) session cookie is present."""
    return any(str(c.get("name", "")) == BILLING_COOKIE_NAME and str(c.get("value", "")) for c in cookies)


def open_dashboard_tab(ws_url: str) -> bool:
    """Open https://grok.com/dashboard/usage in a background tab of the dedicated Chrome.
    The dashboard sets the WorkosCursorSessionToken cookie that the usage endpoints need;
    signing in on https://grok.com/ alone does not set it. Returns True if a tab was opened."""
    ws = WSClient(ws_url, timeout=8.0)
    try:
        res = ws.call("Target.createTarget", {"url": DASHBOARD_URL, "background": True})
        return bool(res.get("targetId"))
    finally:
        ws.close()


def has_auth_cookies(cookies: list[dict]) -> bool:
    names = {str(c.get("name", "")) for c in cookies if str(c.get("value", ""))}
    return any(n in names for n in AUTH_COOKIE_NAMES)


def verify_cookie(header: str, headers_builder, status_url: str) -> tuple[bool, str]:
    """Check the cookie against grok.com usage-status with the app's own headers.
    Returns (authenticated, short reason). Never includes cookie values."""
    import requests
    try:
        r = requests.get(status_url, headers=headers_builder(header), params={"scope": "user"}, timeout=20)
    except requests.RequestException as ex:
        return False, f"network error ({type(ex).__name__})"
    ctype = (r.headers.get("content-type") or "").lower()
    if r.status_code == 200 and "json" in ctype:
        try:
            data = r.json()
        except ValueError:
            return False, "unexpected response"
        if isinstance(data, (dict, list)):
            return True, "ok"
        return False, "unexpected response"
    if r.status_code in (401, 403):
        return False, f"not signed in (HTTP {r.status_code})"
    if r.status_code == 429 or r.status_code >= 500:
        return False, f"temporary grok.com error (HTTP {r.status_code})"
    return False, f"not signed in (HTTP {r.status_code})"
