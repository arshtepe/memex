"""Device tokens for the memory server, so other machines on the network can use it and nobody else can.

Each device gets its own random 256-bit token (tools/tokens.py). The server keeps only SHA-256 hashes, in a file
mounted read-only (LESSONS_TOKENS_FILE), re-read when it changes, and compares in constant time. A 256-bit token
cannot be guessed; on top of that an address that fails LESSONS_AUTH_MAX_FAILS times within the window is refused
outright for LESSONS_AUTH_BLOCK_S, so even trying costs the caller.

Two listening ports. The TRUSTED port (8765) is reached only from this machine (the native gate on loopback). Since
2026-10-01 it also takes a token: the machine's own one in ~/.memex/token, a device token like any other, sent by the
hooks, the tools and Claude Code's MCP connection (tools/mcp_headers.py). LESSONS_LOCAL_TOKEN=optional lets calls
without it through and logs them (auth.local_no_token), so sessions started before the change keep working;
LESSONS_LOCAL_TOKEN=required refuses them. Either way the trusted port refuses what only a web browser sends: a Host
that is not this machine, or any Origin header. The 2026-10-01 audit got a 200 from a page-style cross-site POST and
from a foreign Host (DNS rebinding), which would let any web page reach the memories. Every other port (the LAN port, 8766)
requires a valid token for everything, WebSockets included. /health answers on every port so a monitor can tell
"down" from "refused", but says nothing beyond {"ok": true} to an unauthenticated caller on the LAN port.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time

TRUSTED_PORTS = {int(p) for p in os.environ.get("LESSONS_TRUSTED_PORTS", "8765").split(",") if p.strip()}
MODE = "trusted-port " + ",".join(map(str, sorted(TRUSTED_PORTS)))
TOKENS_FILE = os.environ.get("LESSONS_TOKENS_FILE", "/run/secrets/lessons_tokens.json")
MAX_FAILS = int(os.environ.get("LESSONS_AUTH_MAX_FAILS", "10"))
WINDOW_S = float(os.environ.get("LESSONS_AUTH_WINDOW_S", "600"))
BLOCK_S = float(os.environ.get("LESSONS_AUTH_BLOCK_S", "900"))
OPEN_PATHS = ("/health",)
SYNC_PORT = int(os.environ.get("LESSONS_SYNC_PORT", "8767"))
SYNC_PATHS = ("/sync/pair/hello", "/sync/pair", "/sync/ops", "/sync/select")
LOCAL_TOKEN = os.environ.get("LESSONS_LOCAL_TOKEN", "optional").strip().lower()      # optional | required
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", "lessons", "gate", "host.docker.internal"}
_noted: dict[str, float] = {}

_mu = threading.Lock()
_tokens: dict[str, str] = {}            # sha256 hex -> device name
_mtime = -1.0
_fails: dict[str, list[float]] = {}
_blocked: dict[str, float] = {}


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _reload() -> None:
    global _mtime, _tokens
    try:
        m = os.path.getmtime(TOKENS_FILE)
    except OSError:
        _tokens, _mtime = {}, -1.0
        return
    if m == _mtime:
        return
    try:
        with open(TOKENS_FILE) as fh:
            data = json.load(fh)
        _tokens = {d["sha256"]: d["name"] for d in data.get("devices", []) if not d.get("revoked")}
        _mtime = m
    except (OSError, ValueError, KeyError):
        pass


def device_for(token: str | None) -> str | None:
    """The device a token belongs to, or None. Constant-time against every stored hash."""
    if not token:
        return None
    with _mu:
        _reload()
        want = digest(token)
        found = None
        for h, name in _tokens.items():
            if hmac.compare_digest(h, want):
                found = name
        return found


def blocked(ip: str) -> float:
    """Seconds this address is still refused for (0 when it is not)."""
    with _mu:
        until = _blocked.get(ip, 0.0)
        return max(0.0, until - time.time())


def failed(ip: str) -> bool:
    """Count a failure; True when this one tips the address into a block."""
    now = time.time()
    with _mu:
        recent = [t for t in _fails.get(ip, []) if now - t < WINDOW_S] + [now]
        _fails[ip] = recent
        if len(recent) >= MAX_FAILS:
            _blocked[ip] = now + BLOCK_S
            _fails[ip] = []
            return True
        return False


def header(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    for k, v in headers:
        if k.decode("latin-1").lower() == name:
            return v.decode("latin-1")
    return None


def browser_like(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Why a request to the trusted port looks like it came from a web page, or None. Claude Code, the hooks and the
    tools send no Origin and address the machine itself; a page sends an Origin on every cross-site request and, after
    DNS rebinding, its own host name in Host."""
    if header(headers, "origin") is not None:
        return "origin"
    host = (header(headers, "host") or "").strip().lower()
    name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
    return None if name in LOCAL_HOSTS else "host"


def token_from(headers: list[tuple[bytes, bytes]]) -> str | None:
    for k, v in headers:
        key = k.decode("latin-1").lower()
        if key == "authorization":
            val = v.decode("latin-1")
            if val.lower().startswith("bearer "):
                return val[7:].strip()
        if key == "x-lessons-token":
            return v.decode("latin-1").strip()
    return None


class TokenAuth:
    """ASGI middleware in front of the whole app: MCP at /mcp and every hook route."""

    def __init__(self, app, emit=None):
        self.app, self.emit = app, emit or (lambda *a, **k: None)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)              # lifespan
        ip = (scope.get("client") or ("?", 0))[0]
        path = scope.get("path") or ""
        port = (scope.get("server") or ("", 0))[1]
        state = scope.setdefault("state", {})
        if port == SYNC_PORT:
            # server-to-server: only the sync routes exist here; they check signatures and pairing proofs themselves
            state["device"], state["trusted"] = None, False
            if scope["type"] != "http" or path not in SYNC_PATHS:
                return await self._refuse(send, 404, "not found", {})
            wait = blocked(ip)
            if wait:
                return await self._refuse(send, 429, f"too many failed attempts; retry in {int(wait)}s", {"retry-after": str(int(wait))})
            return await self.app(scope, receive, send)
        if path.startswith("/sync/") and port not in TRUSTED_PORTS:
            return await self._refuse(send, 404, "not found", {})       # sync is never reachable on the device port
        headers = scope.get("headers") or []
        device = device_for(token_from(headers))
        state["device"], state["trusted"] = device, port in TRUSTED_PORTS
        if port in TRUSTED_PORTS:
            why = browser_like(headers)
            if why:
                self.emit("auth.browser_refused", path=path, why=why)
                return await self._refuse(send, 403, "requests from web pages are not accepted", {})
            if device or LOCAL_TOKEN != "required":
                if not device and time.time() - _noted.get(path, 0.0) > 60:     # at most one line a minute per route
                    _noted[path] = time.time()
                    self.emit("auth.local_no_token", path=path)
                return await self.app(scope, receive, send)
            if path in OPEN_PATHS:
                return await self._refuse(send, 200, None, {})
            # no failure count here: every local caller shares the gate's address, and blocking it would cut off them all
            return await self._refuse(send, 401, "this machine's token is required (~/.memex/token)", {"www-authenticate": "Bearer"})
        if device:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            failed(ip)
            return await send({"type": "websocket.close", "code": 1008})
        if path in OPEN_PATHS:
            return await self._refuse(send, 200, None, {})
        wait = blocked(ip)
        if wait:
            return await self._refuse(send, 429, f"too many failed attempts; retry in {int(wait)}s", {"retry-after": str(int(wait))})
        tipped = failed(ip)
        self.emit("auth.denied", ip=ip, path=path, blocked=tipped or None)
        return await self._refuse(send, 401, "a valid device token is required (Authorization: Bearer <token>)",
                                  {"www-authenticate": "Bearer"})

    @staticmethod
    async def _refuse(send, status: int, message: str | None, extra: dict) -> None:
        body = json.dumps({"error": message} if message else {"ok": True}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        headers += [(k.encode(), v.encode()) for k, v in extra.items()]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
