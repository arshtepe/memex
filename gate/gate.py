"""The front door for port 8765: a proxy that never restarts, in front of a server that sometimes must.

Claude Code connects to the memory server over Streamable HTTP and does not reconnect once a call fails with a
refused connection: the session simply loses lesson_record, lesson_feedback and recall for the rest of its life.
Every deploy that changes server.py recreates the lessons container, and for the few seconds it is down port
8765 refuses connections, so any session whose hook or tool call lands in that window is broken until a human
reconnects it. On 2026-09-19 four such deploys did that to several sessions.

This process owns 8765 instead. It is a stock python image with this file mounted, so nothing in a deploy ever
rebuilds or recreates it. Each incoming connection is forwarded to the lessons container over the compose
network; while that container is being replaced, the connect is retried for up to HOLD seconds before giving up,
so a caller sees a slow answer rather than a refused one. Stdlib only, one file, no dependencies to drift.

The container gate cannot cover Docker itself being down: on 2026-09-21 the PC booted at 10:12 UTC, Docker Desktop
only came up at 11:02 after login, and a session that called in between was refused and lost its tools. So on a
machine where that matters the same file also runs natively at logon (tools/gate-native.cmd): it owns 8765 on
loopback before Docker exists and forwards to the container gate, which moves to GATE_HOST_PORT (.env).
"""
from __future__ import annotations  # the Mac's launchd runs it with /usr/bin/python3 (3.9)

import asyncio
import json
import os
import sys
import time

LISTEN_PORT = int(os.environ.get("GATE_LISTEN", "8765"))
# In its container the gate must listen on every interface (compose publishes it to loopback only). Run natively
# (tools/gate-native.cmd) it IS the host's socket, and 8765 is the trusted no-token port, so bind loopback there.
LISTEN_HOST = os.environ.get("GATE_LISTEN_HOST", "0.0.0.0")
LOG_FILE = os.environ.get("GATE_LOG", "")                     # pythonw has no stderr; a native gate logs here
BACKEND_HOST = os.environ.get("GATE_BACKEND_HOST", "lessons")
BACKEND_PORT = int(os.environ.get("GATE_BACKEND_PORT", "8765"))
HOLD = float(os.environ.get("GATE_HOLD_SECONDS", "120"))      # longer than any recreate + start seen so far (~15s)
RETRY = 0.25
# The MCP handshake, answered here while the backend is down. The hold above covers a session that is already
# connected, but not one that CONNECTS during an outage: Claude Code gives up on a new MCP connection long before
# HOLD and never retries, so on 2026-09-24 a PC session that started while Docker came back up after a restart
# (held 22-27 s) had no memory tools for the rest of its life. The server is stateless (no Mcp-Session-Id), so the
# handshake carries no state: this gate refreshes a copy of the server's answers to initialize and tools/list every
# REFRESH seconds while the backend is up, keeps it on disk (a reboot starts the gate before Docker), and replays it
# with the caller's request id while the backend is down. Every real call (tools/call) still waits in the hold.
# Off unless GATE_MCP_CACHE names the file.
CACHE_FILE = os.environ.get("GATE_MCP_CACHE", "")
REFRESH = float(os.environ.get("GATE_MCP_REFRESH", "30"))
CACHED_METHODS = ("initialize", "tools/list", "prompts/list", "resources/list", "resources/templates/list")
_cache: dict = {}
_backend = {"up": False}


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
    elif sys.stderr is not None:
        print(line, file=sys.stderr, flush=True)


async def connect_backend():
    """Dial the backend, retrying while it is down. Resolves the name on every attempt: after a recreate the
    container has a new address and the old one must not be cached."""
    deadline = time.monotonic() + HOLD
    waited = False
    while True:
        try:
            r, w = await asyncio.open_connection(BACKEND_HOST, BACKEND_PORT)
            if waited:
                log("backend is back")
            return r, w
        except OSError as e:
            if time.monotonic() >= deadline:
                raise
            if not waited:
                log(f"backend down ({type(e).__name__}); holding callers up to {HOLD:.0f}s")
                waited = True
            await asyncio.sleep(RETRY)


def load_cache() -> None:
    if not CACHE_FILE:
        return
    try:
        with open(CACHE_FILE) as fh:
            _cache.update(json.load(fh))
        log(f"MCP handshake cache loaded: {', '.join(sorted(_cache))}")
    except (OSError, ValueError):
        pass


def save_cache() -> None:
    try:
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(_cache, fh)
        os.replace(tmp, CACHE_FILE)
    except OSError as e:
        log(f"could not write the handshake cache: {e}")


async def backend_call(method: str, params: dict | None = None) -> dict | None:
    """One MCP request straight to the backend; its `result`, or None if the backend did not answer it."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    head = (f"POST /mcp HTTP/1.1\r\nHost: gate\r\nContent-Type: application/json\r\n"
            f"Accept: application/json, text/event-stream\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n")
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(BACKEND_HOST, BACKEND_PORT), 5)
        w.write(head.encode() + body)
        await w.drain()
        raw = await asyncio.wait_for(r.read(-1), 15)
        w.close()
    except (OSError, asyncio.TimeoutError):
        return None
    if not raw.startswith(b"HTTP/1.1 200"):
        return None
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("data:") or line.startswith("{"):
            try:
                msg = json.loads(line[5:] if line.startswith("data:") else line)
            except ValueError:
                continue
            if isinstance(msg, dict) and "result" in msg:
                return msg["result"]
    return None


async def refresher() -> None:
    """While the backend is up, keep the handshake copy current; the answer to initialize also says it is up."""
    while True:
        init = await backend_call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "lessons-gate", "version": "1"}})
        was = _backend["up"]
        _backend["up"] = init is not None
        if was != _backend["up"]:
            log("backend answers MCP" if _backend["up"] else "backend does not answer MCP; the handshake comes from the copy")
        if init is not None:
            fresh = {"initialize": init}
            for m in CACHED_METHODS[1:]:
                got = await backend_call(m)
                if got is not None:
                    fresh[m] = got
            if fresh != _cache:
                _cache.clear()
                _cache.update(fresh)
                save_cache()
        await asyncio.sleep(REFRESH)


async def read_request(r: asyncio.StreamReader):
    """(raw bytes, http method, path, json body or None) of the next HTTP request, or None on a short read."""
    try:
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 15)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
        return None
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        return head, "", "", None
    length = 0
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        if k.strip().lower() == "content-length":
            try:
                length = int(v.strip())
            except ValueError:
                return head, parts[0], parts[1], None
    try:
        body = await asyncio.wait_for(r.readexactly(length), 15) if length else b""
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
        return None
    try:
        doc = json.loads(body) if body else None
    except ValueError:
        doc = None
    return head + body, parts[0], parts[1], doc


def cached_answer(http_method: str, path: str, doc) -> bytes | None:
    """The reply the server would give to a handshake request, from the copy; None for anything else."""
    if not path.startswith("/mcp"):
        return None
    if http_method == "GET":                   # the optional server stream: allowed to be absent (MCP spec)
        return b"HTTP/1.1 405 Method Not Allowed\r\nAllow: POST\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    if http_method != "POST" or not isinstance(doc, dict):
        return None
    method = doc.get("method") or ""
    if "id" not in doc:                        # a notification (notifications/initialized): accepted, no body
        return b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" if method.startswith("notifications/") else None
    if method == "ping":
        result = {}
    elif method in _cache:
        result = _cache[method]
    else:
        return None
    event = ("event: message\r\ndata: " + json.dumps({"jsonrpc": "2.0", "id": doc["id"], "result": result}) + "\r\n\r\n").encode()
    return (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache, no-transform\r\n"
            + f"Content-Length: {len(event)}\r\nConnection: close\r\n\r\n".encode() + event)


async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except (OSError, RuntimeError):
            pass


async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    """Forward one client connection. A backend that accepts and then closes without sending a byte is not back
    yet: Docker Desktop's port proxy accepts a connection moments before the container behind it listens, then
    drops it (2026-09-21 on the PC: a held caller got "closed connection without response" instead of an answer).
    So what the client sent is kept until the backend's first byte arrives, and replayed on a fresh connection if
    it never does. Nothing reached a server that answered nothing, so the replay cannot run a request twice."""
    deadline = time.monotonic() + HOLD
    sent: list[bytes] = []                  # the client's bytes so far, kept only until the backend answers
    state: dict = {"w": None, "answered": False, "eof": False}
    if CACHE_FILE and _cache.get("initialize") and not _backend["up"]:
        req = await read_request(client_r)
        if req is None:
            client_w.close()
            return
        raw, http_method, path, doc = req
        reply = cached_answer(http_method, path, doc)
        if reply is not None:
            log(f"backend down: answered {http_method} {(doc or {}).get('method') or path} from the handshake copy")
            try:
                client_w.write(reply)
                await client_w.drain()
            except OSError:
                pass
            client_w.close()
            return
        sent.append(raw)                    # a real call: it waits in the hold like any other

    async def from_client() -> None:
        try:
            while True:
                chunk = await client_r.read(65536)
                if not chunk:
                    break
                if not state["answered"]:
                    sent.append(chunk)
                if state["w"] is not None:
                    state["w"].write(chunk)
                    await state["w"].drain()
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            state["eof"] = True
            w = state["w"]
            try:
                if w is not None and state["answered"] and w.can_write_eof():
                    w.write_eof()
            except (OSError, RuntimeError):
                pass

    reader = asyncio.ensure_future(from_client())
    back_w = None
    try:
        while True:
            try:
                back_r, back_w = await connect_backend()
            except OSError as e:
                log(f"gave up after {HOLD:.0f}s: {type(e).__name__}")
                return
            for chunk in sent:              # no await between the replay and publishing the writer: nothing is lost
                back_w.write(chunk)
            state["w"] = back_w
            try:
                await back_w.drain()
                first = await back_r.read(65536)
            except (ConnectionError, OSError):
                first = b""
            if first:
                break
            state["w"] = None
            try:
                back_w.close()
            except OSError:
                pass
            if state["eof"] and not sent:   # the client left without sending anything: nothing to wait for
                return
            if time.monotonic() >= deadline:
                log("gave up: the backend accepts connections but answers nothing")
                return
            await asyncio.sleep(RETRY)
        state["answered"] = True
        sent.clear()
        client_w.write(first)
        await client_w.drain()
        if state["eof"] and back_w.can_write_eof():
            back_w.write_eof()
        await pump(back_r, client_w)
    finally:
        reader.cancel()
        for w in (client_w, back_w):
            try:
                if w is not None:
                    w.close()
            except OSError:
                pass


async def main() -> None:
    server = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
    log(f"gate on {LISTEN_HOST}:{LISTEN_PORT} -> {BACKEND_HOST}:{BACKEND_PORT}, holding up to {HOLD:.0f}s while it restarts"
        + (f"; MCP handshake copy in {CACHE_FILE}" if CACHE_FILE else ""))
    if CACHE_FILE:
        load_cache()
        asyncio.ensure_future(refresher())
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
