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
import shutil
import subprocess
import sys
import time

LISTEN_PORT = int(os.environ.get("GATE_LISTEN", "8765"))
# 8765 is the trusted no-token port, so the gate binds loopback unless told otherwise: run natively
# (tools/gate-native.cmd, tools/install_gate.py) it IS the host's socket. In its container it must listen on every
# interface (compose publishes it to the host's loopback only): docker-compose.yml sets GATE_LISTEN_HOST=0.0.0.0. A gate
# container created before that line existed restarts with the new gate.py but the old environment, so inside a
# container the default stays every interface; still only reachable through the loopback port compose publishes.
LISTEN_HOST = os.environ.get("GATE_LISTEN_HOST") or ("0.0.0.0" if os.path.exists("/.dockerenv") else "127.0.0.1")
MAX_BODY = 8 * 1024 * 1024                                    # largest request body read_request takes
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
# Recovery, native gate only (GATE_RECOVER_DIR = the repo holding docker-compose.yml; unset in the container gate).
# On 2026-10-01 a Microsoft Store update of WSL restarted Docker's engine on the PC; the containers came back but
# Docker's port forwarding did not: 8764 accepted every connection and answered nothing, so every session timed out
# on memory for three hours while the server ran fine inside its container. `docker compose up --force-recreate gate
# lessons` fixed it. This gate probes /health through the backend every RECOVER_EVERY seconds and, after
# RECOVER_AFTER seconds of failure, takes the first step that applies: start Docker Desktop when its engine does not
# answer, `compose up` when the containers are not running, recreate gate and lessons when they run but the port
# does not answer. Each step is rate-limited, and the state goes to GATE_RECOVER_STATUS for the server to show.
RECOVER_DIR = os.path.abspath(os.environ["GATE_RECOVER_DIR"]) if os.environ.get("GATE_RECOVER_DIR") else ""
RECOVER_EVERY = float(os.environ.get("GATE_RECOVER_EVERY", "60"))
RECOVER_AFTER = float(os.environ.get("GATE_RECOVER_AFTER", "180"))
STEP_GAP = {"start_docker": float(os.environ.get("GATE_RECOVER_DOCKER_GAP", "600")),
            "compose_up": float(os.environ.get("GATE_RECOVER_UP_GAP", "300")),
            "recreate": float(os.environ.get("GATE_RECOVER_RECREATE_GAP", "900")),
            "restart_docker": float(os.environ.get("GATE_RECOVER_RESTART_GAP", "900"))}
RECOVER_STATUS = os.environ.get("GATE_RECOVER_STATUS", "") or (
    os.path.join(RECOVER_DIR, "logs", "gate-recovery.json") if RECOVER_DIR else "")
# pinned (COMPOSE_PROJECT_NAME in .env), not the folder name: the repo moved to ~/.memex/memex on 2026-10-01 and the
# containers and the memory volume kept the old project name
COMPOSE_PROJECT = os.environ.get("GATE_COMPOSE_PROJECT") or os.environ.get("COMPOSE_PROJECT_NAME") or "lessons-mem0"
# The gate's own calls (handshake copy, health probe) carry this machine's token like any other local caller; callers'
# requests pass through with their own headers untouched. Unset in the container gate, which only forwards.
TOKEN_FILE = os.environ.get("GATE_TOKEN_FILE", "")


def auth_header() -> str:
    if not TOKEN_FILE:
        return ""
    try:
        with open(TOKEN_FILE) as fh:
            token = fh.read().strip()
    except OSError:
        return ""
    return f"Authorization: Bearer {token}\r\n" if token else ""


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


# Instrumentation only (2026-10-13): on the PC the gate's process stayed alive and kept logging recovery while its own
# port refused connections (a fresh gate bound 8765 at 20:17:23 without a conflict), and nothing said why. These
# counters, the self-probe in watch(), the asyncio exception handler and the child's stderr file are there to show
# what happens next time.
STATS = {"active": 0, "held": 0, "handled": 0, "errors": 0}
# They showed it on 2026-12-23. When a client resets its connection just before it is accepted, asyncio on Windows
# (proactor_events._start_serving) logs "Accept failed on a socket" (WinError 64) and closes the LISTENING socket. The
# server object still says is_serving(), so the process lived on for eight hours and refused every caller. "lost" is set
# when that happens, and serve() opens the port again; connections already accepted are not touched.
_listener: dict = {"server": None, "lost": None}
WATCH_EVERY = 60.0


async def connect_backend():
    """Dial the backend, retrying while it is down. Resolves the name on every attempt: after a recreate the
    container has a new address and the old one must not be cached."""
    deadline = time.monotonic() + HOLD
    waited = False
    try:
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
                    STATS["held"] += 1
                await asyncio.sleep(RETRY)
    finally:
        if waited:
            STATS["held"] -= 1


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
    head = (f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n{auth_header()}Content-Type: application/json\r\n"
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


async def probe_health(timeout: float = 8.0) -> str:
    """"ok" when GET /health through the backend answers ok, "refused" when nothing listens, "silent" when the port
    accepts but no healthy answer comes (the 2026-10-01 failure: Docker's port proxy alive, nothing behind it)."""
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(BACKEND_HOST, BACKEND_PORT), 5)
    except (OSError, asyncio.TimeoutError):
        return "refused"
    try:
        w.write(f"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n{auth_header()}Connection: close\r\n\r\n".encode())
        await w.drain()
        raw = await asyncio.wait_for(r.read(4096), timeout)
    except (OSError, asyncio.TimeoutError):
        raw = b""
    finally:
        try:
            w.close()
        except OSError:
            pass
    body = raw.replace(b" ", b"")
    return "ok" if raw.startswith(b"HTTP/1.1 200") and b'"ok":true' in body else "silent"


def decide(now: float, failing_since: float | None, docker_up: bool, containers_up: bool, last: dict) -> str | None:
    """The recovery step to take now, or None: nothing has failed long enough, or that step ran too recently."""
    if failing_since is None or now - failing_since < RECOVER_AFTER:
        return None
    if not docker_up:
        # Starting Docker Desktop does nothing when it is already running with a hung engine: on 2026-10-13 the PC's
        # engine stopped answering at 19:19 and five start_docker runs "succeeded" over 50 minutes while memory stayed
        # down. If a start during this failure did not bring the engine back, force-restart it.
        step = "restart_docker" if last.get("start_docker", 0.0) >= failing_since else "start_docker"
    else:
        step = "compose_up" if not containers_up else "recreate"
    return step if now - last.get(step, 0.0) >= STEP_GAP[step] else None


def docker_bin() -> str:
    found = shutil.which("docker")
    if found:
        return found
    for p in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker", "/Applications/Docker.app/Contents/Resources/bin/docker",
              r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"):
        if os.path.exists(p):
            return p
    return "docker"


def run(cmd: list, timeout: float) -> tuple:
    """(returncode, last line of output) for a blocking command; never raises. No console window on Windows."""
    flags = 0x08000000 if os.name == "nt" else 0          # CREATE_NO_WINDOW: the native gate runs under pythonw
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=RECOVER_DIR or None,
                           creationflags=flags)
        out = (p.stdout + p.stderr).strip().splitlines()
        return p.returncode, (out[-1] if out else "")[:200]
    except (OSError, subprocess.SubprocessError) as e:
        return -1, f"{type(e).__name__}: {e}"[:200]


def docker_state() -> tuple:
    """(engine answers, gate and lessons containers both running)."""
    d = docker_bin()
    if run([d, "info", "--format", "{{.ServerVersion}}"], 30)[0] != 0:
        return False, False
    names = []
    for svc in ("gate", "lessons"):
        rc, out = run([d, "ps", "--filter", f"label=com.docker.compose.project={COMPOSE_PROJECT}",
                       "--filter", f"label=com.docker.compose.service={svc}", "--format", "{{.Names}}"], 30)
        names.append(rc == 0 and bool(out))
    return True, all(names)


def take_step(step: str) -> tuple:
    d = docker_bin()
    if step == "restart_docker":
        if sys.platform == "darwin":
            run(["osascript", "-e", 'quit app "Docker"'], 60)
        else:                                 # Docker Desktop's own CLI; a graceful stop hangs on a wedged engine
            run([d, "desktop", "stop", "--force", "--timeout", "120"], 150)
        time.sleep(10)
        step = "start_docker"
    if step == "start_docker":
        if sys.platform == "darwin":
            return run(["open", "-a", "Docker"], 30)
        if os.name == "nt":
            exe = r"C:\Program Files\Docker\Docker\Docker Desktop.exe"
            try:
                subprocess.Popen([exe], creationflags=0x00000008 | 0x00000200)   # DETACHED_PROCESS | NEW_PROCESS_GROUP
                return 0, "started Docker Desktop"
            except OSError as e:
                return -1, f"{type(e).__name__}: {e}"[:200]
        return -1, "no way to start Docker on this platform"
    # No --no-build: the Mac's Compose 2.0.0-beta.4 rejects `up --no-build` for a service that has only `build:`
    # ("invalid service lessons. Must specify either image or build", 2026-10-01). Without it, Compose builds only
    # when the image is missing, which beats staying down.
    if step == "compose_up":
        return run([d, "compose", "up", "-d"], 600)
    return run([d, "compose", "up", "-d", "--force-recreate", "gate", "lessons"], 600)


def write_status(doc: dict) -> None:
    if not RECOVER_STATUS:
        return
    try:
        tmp = RECOVER_STATUS + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(doc, fh)
        os.replace(tmp, RECOVER_STATUS)
    except OSError:
        pass


async def recoverer() -> None:
    loop = asyncio.get_event_loop()
    failing_since = None
    last: dict = {}
    status: dict = {"state": "starting"}
    while True:
        kind = await probe_health()
        now = time.time()
        if kind == "ok":
            if failing_since is not None:
                log(f"recovery: healthy again after {now - failing_since:.0f}s")
            failing_since = None
            status = {"state": "ok", "since": status.get("since") if status.get("state") == "ok" else now,
                      "last_step": status.get("last_step"), "last_step_at": status.get("last_step_at")}
        else:
            if failing_since is None:
                failing_since = now
                log(f"recovery: /health through {BACKEND_HOST}:{BACKEND_PORT} failed ({kind})")
            step = None
            if now - failing_since >= RECOVER_AFTER:
                docker_up, containers_up = await loop.run_in_executor(None, docker_state)
                step = decide(now, failing_since, docker_up, containers_up, last)
            status = {"state": "failing", "since": failing_since, "kind": kind,
                      "last_step": status.get("last_step"), "last_step_at": status.get("last_step_at")}
            if step:
                last[step] = now
                log(f"recovery: {kind} for {now - failing_since:.0f}s, running {step}")
                rc, out = await loop.run_in_executor(None, take_step, step)
                log(f"recovery: {step} -> rc={rc} {out}")
                status.update(last_step=step, last_step_at=now, last_step_rc=rc)
        status["updated"] = now
        write_status(status)
        await asyncio.sleep(RECOVER_EVERY)


TOO_LARGE = "too large"
REPLY_413 = b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


async def read_request(r: asyncio.StreamReader):
    """(raw bytes, http method, path, json body or None) of the next HTTP request, None on a short read, or TOO_LARGE
    when its Content-Length is negative or over MAX_BODY (nothing of the body is read then)."""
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
            if not 0 <= length <= MAX_BODY:
                return TOO_LARGE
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
    """Counts and logs around _handle (instrumentation). An exception escaping a connection handler is otherwise
    reported only to asyncio's default handler, i.e. stderr, which pythonw throws away."""
    STATS["active"] += 1
    STATS["handled"] += 1
    try:
        await _handle(client_r, client_w)
    except Exception as e:  # noqa: BLE001  logged and dropped, as asyncio would have
        STATS["errors"] += 1
        log(f"handler error: {type(e).__name__}: {e}"[:300])
    finally:
        STATS["active"] -= 1


def listening(host: str, port: int) -> str:
    """'ok' if something accepts TCP on host:port, else the error name."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=3):
            return "ok"
    except OSError as e:
        return type(e).__name__


def port_lost(why: str) -> None:
    """The listening socket is gone: have serve() open it again."""
    lost = _listener["lost"]
    if lost is not None and not lost.is_set():
        log(f"{why}: opening {LISTEN_HOST}:{LISTEN_PORT} again")
        lost.set()


async def watch() -> None:
    """Once a minute, check that this gate's own port still accepts connections, and log the counters when that changes
    and every 10 minutes. A listening socket found closed is opened again, whatever closed it. A refusal alone is only
    logged: Windows also refuses when the queue of a healthy socket is full."""
    loop = asyncio.get_event_loop()
    last, n = None, 0
    while True:
        await asyncio.sleep(WATCH_EVERY)
        n += 1
        own = await loop.run_in_executor(None, listening, LISTEN_HOST, LISTEN_PORT)
        socks = _listener["server"].sockets
        is_open = bool(socks) and all(s.fileno() != -1 for s in socks)
        line = (f"own port {LISTEN_HOST}:{LISTEN_PORT} {own}, listener={'open' if is_open else 'closed'}, active={STATS['active']}, "
                f"held={STATS['held']}, handled={STATS['handled']}, errors={STATS['errors']}, "
                f"tasks={len(asyncio.all_tasks())}")
        if own != last or n % 10 == 0:
            log(("WATCH ALERT: " if own != "ok" else "watch: ") + line)
        last = own
        if not is_open:
            port_lost("the listening socket is closed")


async def _handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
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
        if req == TOO_LARGE:
            try:
                client_w.write(REPLY_413)
                await client_w.drain()
            except OSError:
                pass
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


def on_loop_error(loop, ctx: dict) -> None:
    exc = ctx.get("exception")
    log(f"asyncio error: {ctx.get('message')}" + (f": {type(exc).__name__}: {exc}" if exc else ""))
    sock = ctx.get("socket")
    if ctx.get("message") == "Accept failed on a socket" and sock is not None:
        # asyncio closes the socket right after this call, so look once it has
        loop.call_soon(lambda: port_lost("the listening socket was closed") if sock.fileno() == -1 else None)


async def open_port() -> None:
    _listener["lost"] = asyncio.Event()
    _listener["server"] = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)


async def serve() -> None:
    """Keep the port open for as long as the gate runs. main() has opened it once already."""
    while True:
        await _listener["lost"].wait()
        try:
            _listener["server"].close()      # what is left of the old one; its accepted connections carry on
        except (OSError, ValueError):        # its socket is closed already, and a selector loop objects to that
            pass
        while True:
            try:
                await open_port()
                log(f"listening on {LISTEN_HOST}:{LISTEN_PORT} again")
                break
            except OSError as e:
                log(f"could not open {LISTEN_HOST}:{LISTEN_PORT} again ({type(e).__name__}: {e}); trying once a second")
                await asyncio.sleep(1)


async def main() -> None:
    asyncio.get_event_loop().set_exception_handler(on_loop_error)
    await open_port()
    log(f"gate on {LISTEN_HOST}:{LISTEN_PORT} -> {BACKEND_HOST}:{BACKEND_PORT}, holding up to {HOLD:.0f}s while it restarts"
        + (f"; MCP handshake copy in {CACHE_FILE}" if CACHE_FILE else ""))
    if CACHE_FILE:
        load_cache()
        asyncio.ensure_future(refresher())
    if RECOVER_DIR:
        log(f"recovery on: probing /health every {RECOVER_EVERY:.0f}s, acting after {RECOVER_AFTER:.0f}s of failure "
            f"(compose project {COMPOSE_PROJECT} in {RECOVER_DIR})")
        asyncio.ensure_future(recoverer())
    asyncio.ensure_future(watch())
    try:
        await serve()
    finally:
        log(f"gate ended (active={STATS['active']}, held={STATS['held']})")


def supervisor_lock():
    """The open, locked file that makes this the only supervisor, None when another one holds it. The system lets go of
    it when the process dies, however it dies. Without a log file (tests) there is nothing to lock."""
    if not LOG_FILE:
        return True
    fh = open(os.path.join(os.path.dirname(LOG_FILE), "gate-native.lock"), "a")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def supervise() -> None:
    """GATE_SUPERVISE=1 (the Windows starter, tools/gate-native.cmd): run the gate as a child and start it again whenever
    it exits, as launchd's KeepAlive does on the Mac. A gate that is not listening is the one failure sessions never get
    over: Claude Code does not reconnect after a refused call, so before this a crashed PC gate stayed down until the
    next logon and every session that called meanwhile lost its memory tools for good. When the supervisor itself goes,
    tools/gate_check.py starts it again within 5 minutes."""
    lock = supervisor_lock()
    if lock is None:
        log("another supervisor is running: leaving the gate to it")
        return
    env = {k: v for k, v in os.environ.items() if k != "GATE_SUPERVISE"}
    # Normal priority, said outright: Task Scheduler runs its tasks below normal and children inherit that. With every
    # core busy (2026-12-23) a gate below normal did not get to open its port in 45 s, at normal it took 2.6 s;
    # a running one kept callers waiting until they hung up.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)
    while True:
        started = time.time()
        # the child's stderr goes to a file: pythonw drops it, and a traceback that kills the gate lands there
        err_path = (LOG_FILE[:-4] if LOG_FILE.endswith(".log") else LOG_FILE) + ".err" if LOG_FILE else os.devnull
        with open(err_path, "a") as err:
            code = subprocess.call([sys.executable, os.path.abspath(__file__)], env=env, creationflags=flags, stderr=err)
        ran = time.time() - started
        log(f"gate exited (code {code}) after {ran:.0f}s; starting it again")
        time.sleep(0.5 if ran > 5 else 10)       # a gate that dies at once (port taken) is not retried in a tight loop


if __name__ == "__main__":
    if os.environ.get("GATE_SUPERVISE") == "1":
        supervise()
    else:
        asyncio.run(main())
