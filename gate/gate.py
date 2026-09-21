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
import asyncio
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
    log(f"gate on {LISTEN_HOST}:{LISTEN_PORT} -> {BACKEND_HOST}:{BACKEND_PORT}, holding up to {HOLD:.0f}s while it restarts")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
