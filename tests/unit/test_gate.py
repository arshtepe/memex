"""gate/gate.py: a caller who connects while the backend is being replaced is held, then served, never refused.

Runs on the host with free ports: the gate as a subprocess, a tiny HTTP backend that comes up late, and a plain
socket client that connects while nothing is listening behind the gate yet.
"""
import asyncio
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest

GATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "gate", "gate.py")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def lan_address() -> str:
    """This machine's address on its default route, or "" with no network. Not gethostbyname(gethostname()): on
    2026-12-18 the second Mac's own name did not resolve (gaierror), which failed the deploy's unit stage."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))     # TEST-NET-1; a UDP connect only picks the route, it sends nothing
            return s.getsockname()[0]
    except OSError:
        return ""


RESET_ON_CLOSE = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)   # SO_LINGER 0: close() sends a reset


def answers(port: int, within: float) -> bool:
    """Whether something accepts connections on the port, waiting up to `within` seconds for it."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def serve_once(port: int, body: bytes, ready: threading.Event) -> None:
    """A backend that answers one HTTP request with `body` and exits."""
    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
        await w.drain()
        w.close()
        stop.set()

    async def run():
        srv = await asyncio.start_server(handle, "127.0.0.1", port)
        ready.set()
        async with srv:
            await stop.wait()

    stop = asyncio.Event()
    asyncio.run(run())


def load_gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_under_test", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReadRequest(unittest.TestCase):
    """The handshake copy reads a request itself while the backend is down: its body size is bounded."""

    def read(self, data: bytes):
        gate = load_gate()

        async def run():
            r = asyncio.StreamReader()
            r.feed_data(data)
            r.feed_eof()
            return await gate.read_request(r)
        return gate, asyncio.run(run())

    def test_a_body_over_the_limit_or_negative_is_refused_unread(self):
        for n in (8 * 1024 * 1024 + 1, -1):
            gate, got = self.read(b"POST /mcp HTTP/1.1\r\nContent-Length: %d\r\n\r\n{}" % n)
            self.assertEqual(got, gate.TOO_LARGE)

    def test_a_normal_body_is_read(self):
        _, got = self.read(b'POST /mcp HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}')
        self.assertEqual(got[1:], ("POST", "/mcp", {}))

    def test_it_binds_loopback_unless_told_otherwise_outside_a_container(self):
        env = {k: v for k, v in os.environ.items() if k != "GATE_LISTEN_HOST"}
        out = subprocess.run([sys.executable, "-c", "import importlib.util as u, sys; s = u.spec_from_file_location('g', sys.argv[1]); "
                              "m = u.module_from_spec(s); s.loader.exec_module(m); print(m.LISTEN_HOST)", GATE],
                             env=env, capture_output=True, text=True, timeout=30).stdout.strip()
        self.assertEqual(out, "0.0.0.0" if os.path.exists("/.dockerenv") else "127.0.0.1")


class Gate(unittest.TestCase):
    def setUp(self):
        self.listen, self.backend = free_port(), free_port()
        env = dict(os.environ, GATE_LISTEN=str(self.listen), GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(self.backend), GATE_HOLD_SECONDS="10")
        self.proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        for _ in range(50):                       # wait for the gate to listen
            try:
                socket.create_connection(("127.0.0.1", self.listen), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail("gate did not start listening")

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)

    def test_a_caller_during_the_restart_gap_is_held_then_served(self):
        # nothing listens on the backend port yet: this is the window a deploy opens
        c = socket.create_connection(("127.0.0.1", self.listen), timeout=15)
        c.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        t0 = time.time()
        ready = threading.Event()
        threading.Thread(target=serve_once, args=(self.backend, b"ok-after-restart", ready), daemon=True).start()
        time.sleep(1.5)                           # the backend appears 1.5s after the caller connected
        data = b""
        while b"ok-after-restart" not in data:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        c.close()
        self.assertIn(b"ok-after-restart", data, "the caller must get the backend's answer, not a refused connection")
        self.assertGreaterEqual(time.time() - t0, 1.0, "the answer can only have come after the backend appeared")

    def test_a_caller_is_refused_only_after_the_hold_runs_out(self):
        # a backend that never comes: the gate must eventually close instead of hanging forever
        env = dict(os.environ, GATE_LISTEN=str(free_port()), GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(free_port()), GATE_HOLD_SECONDS="1")
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            port = int(env["GATE_LISTEN"])
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            c = socket.create_connection(("127.0.0.1", port), timeout=10)
            c.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            t0 = time.time()
            self.assertEqual(c.recv(4096), b"", "closed without data once the hold is exhausted")
            self.assertGreaterEqual(time.time() - t0, 0.8)
            self.assertLess(time.time() - t0, 5.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()


class NativeGate(unittest.TestCase):
    """Run natively (tools/gate-native.cmd) the gate is the host's own socket on the no-token port, so it must be
    able to bind loopback only, and under pythonw it has no stderr, so it must be able to log to a file."""

    def test_it_binds_only_the_host_it_is_given_and_logs_to_a_file(self):
        import tempfile
        port = free_port()
        logf = os.path.join(tempfile.mkdtemp(), "gate.log")
        env = dict(os.environ, GATE_LISTEN=str(port), GATE_LISTEN_HOST="127.0.0.1", GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(free_port()), GATE_HOLD_SECONDS="1", GATE_LOG=logf)
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                if os.path.exists(logf) and "gate on 127.0.0.1:" in open(logf).read():
                    break
                time.sleep(0.1)
            else:
                self.fail("the gate never wrote its start line to GATE_LOG")
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            lan = lan_address()
            if lan and not lan.startswith("127."):
                with self.assertRaises(OSError):
                    socket.create_connection((lan, port), timeout=1).close()
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class AcceptsThenDrops(unittest.TestCase):
    """Docker Desktop's port proxy accepts a connection before the container behind it listens, then drops it.
    The gate must treat that as "not back yet" and replay the request, not hand the caller an empty reply."""

    def test_a_backend_that_closes_without_answering_is_retried_with_the_same_request(self):
        listen, backend = free_port(), free_port()
        seen = []

        def flaky():
            async def handle(r, w):
                seen.append(1)
                if len(seen) < 3:                       # the proxy: accept, say nothing, close
                    w.close()
                    return
                req = await r.readuntil(b"\r\n\r\n")
                body = b"got:" + req.split(b" ")[1]
                w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
                await w.drain()
                w.close()
                stop.set()

            async def run():
                srv = await asyncio.start_server(handle, "127.0.0.1", backend)
                ready.set()
                async with srv:
                    await stop.wait()

            stop = asyncio.Event()
            asyncio.run(run())

        ready = threading.Event()
        threading.Thread(target=flaky, daemon=True).start()
        ready.wait(5)
        env = dict(os.environ, GATE_LISTEN=str(listen), GATE_LISTEN_HOST="127.0.0.1", GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(backend), GATE_HOLD_SECONDS="10")
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                try:
                    c = socket.create_connection(("127.0.0.1", listen), timeout=0.2)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("gate did not start listening")
            c.settimeout(10)
            c.sendall(b"GET /replayed HTTP/1.1\r\nHost: x\r\n\r\n")
            data = b""
            while chunk := c.recv(65536):
                data += chunk
            c.close()
            self.assertIn(b"200 OK", data)
            self.assertIn(b"got:/replayed", data)
            self.assertGreaterEqual(len(seen), 3)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def mcp_backend(port: int, stop: threading.Event, ready: threading.Event, seen: list) -> None:
    """A stand-in MCP server: answers initialize, tools/list and tools/call the way the real one does (SSE)."""
    import json as _json

    async def handle(r, w):
        try:
            head = await r.readuntil(b"\r\n\r\n")
            n = int([l.split(b":")[1] for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")][0])
            doc = _json.loads(await r.readexactly(n))
        except Exception:
            w.close()
            return
        seen.append(doc.get("method"))
        result = {"initialize": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "lessons"}, "capabilities": {"tools": {}}},
                  "tools/list": {"tools": [{"name": "lessons_recall"}]},
                  "tools/call": {"content": [{"type": "text", "text": "real answer"}]}}.get(doc.get("method"))
        if result is None:
            body = b""
            w.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        else:
            body = ("event: message\r\ndata: " + _json.dumps({"jsonrpc": "2.0", "id": doc["id"], "result": result}) + "\r\n\r\n").encode()
            w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
        await w.drain()
        w.close()

    async def run():
        srv = await asyncio.start_server(handle, "127.0.0.1", port)
        ready.set()
        async with srv:
            while not stop.is_set():
                await asyncio.sleep(0.05)

    asyncio.run(run())


def post(port: int, doc: dict, timeout: float = 5.0) -> tuple[int, str]:
    import json as _json
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=_json.dumps(doc).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


class HandshakeWhileDown(unittest.TestCase):
    """2026-09-24: a PC session that connected while the server came back after a restart waited 22-27 s in the
    hold, Claude Code gave up on the connection and never retried, and the session had no memory tools. With a
    handshake copy the gate answers initialize and tools/list itself while the backend is down; real calls wait."""

    def test_a_session_connecting_while_the_backend_is_down_gets_its_tools(self):
        import json as _json
        import tempfile
        listen, backend = free_port(), free_port()
        cache = os.path.join(tempfile.mkdtemp(), "cache.json")
        stop, ready, seen = threading.Event(), threading.Event(), []
        t = threading.Thread(target=mcp_backend, args=(backend, stop, ready, seen), daemon=True)
        t.start()
        ready.wait(5)
        env = dict(os.environ, GATE_LISTEN=str(listen), GATE_LISTEN_HOST="127.0.0.1", GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(backend), GATE_HOLD_SECONDS="20", GATE_MCP_CACHE=cache, GATE_MCP_REFRESH="0.3")
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):                       # the gate learns the handshake while the backend is up
                if os.path.exists(cache):
                    break
                time.sleep(0.1)
            self.assertIn("tools/list", _json.load(open(cache)))
            stop.set()                                  # the backend goes away
            t.join(5)
            time.sleep(1.0)                             # past a refresh, so the gate knows
            code, body = post(listen, {"jsonrpc": "2.0", "id": 42, "method": "initialize",
                                       "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
                              timeout=3)
            self.assertEqual(code, 200)
            msg = _json.loads([l for l in body.splitlines() if l.startswith("data:")][0][5:])
            self.assertEqual(msg["id"], 42, "the caller's own request id")
            self.assertEqual(msg["result"]["serverInfo"]["name"], "lessons")
            self.assertEqual(post(listen, {"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=3)[0], 202)
            code, body = post(listen, {"jsonrpc": "2.0", "id": 43, "method": "tools/list"}, timeout=3)
            self.assertIn("lessons_recall", body)
            # a real call waits for the backend instead of being answered from the copy
            seen.clear()
            stop2, ready2 = threading.Event(), threading.Event()
            threading.Timer(1.5, lambda: threading.Thread(target=mcp_backend, args=(backend, stop2, ready2, seen), daemon=True).start()).start()
            t0 = time.time()
            code, body = post(listen, {"jsonrpc": "2.0", "id": 44, "method": "tools/call", "params": {"name": "lessons_recall"}}, timeout=15)
            self.assertEqual(code, 200)
            self.assertIn("real answer", body)
            self.assertGreater(time.time() - t0, 1.0, "held until the backend came back, never faked")
            self.assertIn("tools/call", seen)
            stop2.set()
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_without_a_cache_file_nothing_changes(self):
        listen, backend = free_port(), free_port()
        env = dict(os.environ, GATE_LISTEN=str(listen), GATE_LISTEN_HOST="127.0.0.1", GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(backend), GATE_HOLD_SECONDS="1")
        env.pop("GATE_MCP_CACHE", None)
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.5)
            code, _ = post(listen, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, timeout=5)
            self.fail(f"answered {code} with no backend and no copy")
        except OSError:
            pass                                        # held, then closed: the old behaviour
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class ReopensItsPort(unittest.TestCase):
    """2026-12-23 on the PC: a client reset its connection just before it was accepted, asyncio on Windows closed the
    listening socket, and the gate ran on for eight hours refusing every caller."""

    def test_clients_that_hang_up_before_they_are_accepted_do_not_cost_the_port(self):
        """The real failure: on Windows this kills the port of a gate without the fix; elsewhere it is harmless."""
        port, back = free_port(), free_port()
        env = dict(os.environ, GATE_LISTEN=str(port), GATE_LISTEN_HOST="127.0.0.1", GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(back), GATE_HOLD_SECONDS="1", GATE_LOG="", GATE_MCP_CACHE="", GATE_RECOVER_DIR="")
        gate = subprocess.Popen([sys.executable, GATE], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (gate.kill(), gate.wait()))
        self.assertTrue(answers(port, 10), "the gate never started")

        def hang_up():
            for _ in range(40):
                with socket.socket() as s:
                    s.settimeout(3)
                    try:
                        s.connect(("127.0.0.1", port))
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, RESET_ON_CLOSE)
                    except OSError:
                        pass
        crowd = [threading.Thread(target=hang_up) for _ in range(8)]
        for t in crowd:
            t.start()
        for t in crowd:
            t.join()
        self.assertTrue(answers(port, 5), "the port is gone and the gate did not open it again")
        self.assertIsNone(gate.poll(), "the gate must survive it, not be restarted: that drops the callers it holds")

    def closed_then(self, report: bool, wait_for_watch: bool = False) -> None:
        """Close the gate's listening socket under it, as asyncio does, and expect the port back with the connection
        that was already accepted still served."""
        gate = load_gate()
        port, back = free_port(), free_port()
        gate.LISTEN_HOST, gate.LISTEN_PORT, gate.BACKEND_HOST, gate.BACKEND_PORT = "127.0.0.1", port, "127.0.0.1", back
        gate.CACHE_FILE = gate.RECOVER_DIR = ""
        gate.HOLD, gate.WATCH_EVERY = 10, 0.2 if wait_for_watch else 60
        lines: list = []
        gate.log = lines.append

        async def backend(r, w):
            await r.readuntil(b"\r\n\r\n")
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await w.drain()
            w.close()

        async def scenario():
            running = asyncio.ensure_future(gate.main())
            await asyncio.sleep(0.2)
            r, w = await asyncio.open_connection("127.0.0.1", port)      # accepted before the port is lost, and held
            w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await w.drain()
            await asyncio.sleep(0.2)
            loop = asyncio.get_event_loop()
            sock = gate._listener["server"].sockets[0]
            if report:
                loop.call_exception_handler({"message": "Accept failed on a socket", "socket": sock,
                                             "exception": OSError("[WinError 64]")})
            loop._stop_serving(sock._sock)                                # closes the socket; the server is not told
            for _ in range(50):
                await asyncio.sleep(0.1)
                if any("again" in x and x.startswith("listening on") for x in lines):
                    break
            self.assertEqual(await loop.run_in_executor(None, gate.listening, "127.0.0.1", port), "ok", lines)
            srv = await asyncio.start_server(backend, "127.0.0.1", back)
            self.assertIn(b"200 OK", await asyncio.wait_for(r.read(), 5), "the held caller was dropped")
            w.close()
            srv.close()
            running.cancel()
        asyncio.run(scenario())

    def test_the_port_is_opened_again_at_once_and_held_callers_keep_their_connection(self):
        self.closed_then(report=True)

    def test_the_minute_check_opens_a_port_that_closed_without_a_word(self):
        self.closed_then(report=False, wait_for_watch=True)


class Installer(unittest.TestCase):
    """tools/install_gate.py: one layout on every machine; the Mac's launch agent must match the PC's task."""

    def test_the_launch_agent_runs_the_gate_on_loopback_with_the_handshake_copy(self):
        import plistlib
        sys.path.insert(0, os.path.join(os.path.dirname(GATE), "..", "tools"))
        import install_gate
        doc = plistlib.loads(install_gate.plist("/usr/bin/python3").encode())
        self.assertEqual(doc["ProgramArguments"][1], GATE)
        env = doc["EnvironmentVariables"]
        self.assertEqual((env["GATE_LISTEN"], env["GATE_LISTEN_HOST"], env["GATE_BACKEND_PORT"]), ("8765", "127.0.0.1", "8764"))
        self.assertTrue(env["GATE_MCP_CACHE"].endswith("gate-mcp-cache.json"))
        self.assertTrue(doc["RunAtLoad"] and doc["KeepAlive"])
        with open(os.path.join(os.path.dirname(GATE), "..", "tools", "gate-native.cmd")) as fh:
            cmd = fh.read()
        for k in ("GATE_LISTEN=8765", "GATE_LISTEN_HOST=127.0.0.1", "GATE_BACKEND_PORT=8764", "GATE_MCP_CACHE="):
            self.assertIn(k, cmd, "the PC's starter sets the same")


class Check(unittest.TestCase):
    """tools/gate_check.py: starts the gate's task when nothing listens on the port, and only then."""

    def run_check(self, port: int) -> tuple:
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location("gate_check", os.path.join(os.path.dirname(os.path.dirname(GATE)),
                                                                                 "tools", "gate_check.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        started: list = []
        mod.start = lambda task: started.append(task) or "started"
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "gate.log")
            mod.main(port, "SomeTask", log, gap=0.05)
            return started, open(log, encoding="utf-8").read() if os.path.exists(log) else ""

    def test_a_missing_gate_is_started_and_logged(self):
        port = free_port()
        started, log = self.run_check(port)
        self.assertEqual(started, ["SomeTask"])
        self.assertIn(f"nothing listens on 127.0.0.1:{port}", log)

    def test_a_gate_that_is_there_is_left_alone(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.assertEqual(self.run_check(s.getsockname()[1]), ([], ""))

    def test_a_second_supervisor_leaves(self):
        """The check may start the task while a supervisor lives (its gate is between two starts)."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            gate = load_gate()
            gate.LOG_FILE = os.path.join(tmp, "gate.log")
            first = gate.supervisor_lock()
            self.assertTrue(first)
            env = dict(os.environ, GATE_SUPERVISE="1", GATE_LOG=gate.LOG_FILE, GATE_LISTEN=str(free_port()),
                       GATE_LISTEN_HOST="127.0.0.1", GATE_MCP_CACHE="", GATE_RECOVER_DIR="")
            second = subprocess.run([sys.executable, GATE], env=env, timeout=60)
            self.assertEqual(second.returncode, 0)
            self.assertIn("another supervisor is running", open(gate.LOG_FILE).read())
            first.close()
            again = gate.supervisor_lock()
            self.assertTrue(again, "free again once the first one is gone")
            again.close()


@unittest.skipUnless(os.name == "nt", "process priority classes are a Windows thing")
class Priority(unittest.TestCase):
    """2026-12-23 on the PC: below normal, as Task Scheduler starts it, the gate got no processor time on a busy machine."""

    def test_the_starter_brings_the_gate_up_at_normal_priority(self):
        """The real tools/gate-native.cmd, started below normal like the task, with its own port and folder."""
        import ctypes
        import shutil
        import tempfile
        root = os.path.dirname(os.path.dirname(GATE))
        port, tmp = free_port(), tempfile.mkdtemp(prefix="gate-priority-")
        for d in ("gate", "tools", "logs"):
            os.mkdir(os.path.join(tmp, d))
        shutil.copy(GATE, os.path.join(tmp, "gate"))
        with open(os.path.join(root, "tools", "gate-native.cmd"), encoding="utf-8") as fh:
            lines = fh.read().replace("GATE_LISTEN=8765", f"GATE_LISTEN={port}").replace(
                "GATE_BACKEND_PORT=8764", f"GATE_BACKEND_PORT={free_port()}").splitlines()
        starter = os.path.join(tmp, "tools", "gate-native.cmd")
        with open(starter, "w", encoding="utf-8") as fh:
            fh.write("\n".join(x for x in lines if "GATE_RECOVER_DIR" not in x))   # no docker steps from a test

        def clean_up():
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine "
                            f"-like '*{os.path.basename(tmp)}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}"],
                           capture_output=True)
            shutil.rmtree(tmp, ignore_errors=True)
        self.addCleanup(clean_up)
        subprocess.run(["cmd", "/c", starter], creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS, timeout=90)
        self.assertTrue(answers(port, 45), "the gate never started")
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True).stdout
        pid = next(int(x.split()[4]) for x in out.splitlines() if f"127.0.0.1:{port} " in x and "LISTENING" in x)
        k = ctypes.windll.kernel32
        handle = k.OpenProcess(0x1000, False, pid)                       # PROCESS_QUERY_LIMITED_INFORMATION
        self.addCleanup(k.CloseHandle, handle)
        self.assertEqual(k.GetPriorityClass(handle), subprocess.NORMAL_PRIORITY_CLASS)


@unittest.skipIf(os.name == "nt", "finds the child with pgrep")
class Supervisor(unittest.TestCase):
    """GATE_SUPERVISE=1 (the Windows starter): a gate that dies is started again, so 8765 is not left refusing until the
    next logon. Claude Code never reconnects after a refused call."""

    def listening(self, port):
        import socket
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True
        except OSError:
            return False

    def test_a_killed_gate_comes_back(self):
        import signal
        listen = free_port()
        env = dict(os.environ, GATE_SUPERVISE="1", GATE_LISTEN=str(listen), GATE_LISTEN_HOST="127.0.0.1",
                   GATE_BACKEND_HOST="127.0.0.1", GATE_BACKEND_PORT=str(free_port()))
        sup = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                if self.listening(listen):
                    break
                time.sleep(0.1)
            self.assertTrue(self.listening(listen), "the supervised gate listens")
            time.sleep(6)                       # a gate that has been up a while, like a real one
            child = int(subprocess.run(["pgrep", "-P", str(sup.pid)], capture_output=True, text=True).stdout.split()[0])
            os.kill(child, signal.SIGKILL)
            t0 = time.time()
            while time.time() - t0 < 10 and not self.listening(listen):
                time.sleep(0.1)
            self.assertTrue(self.listening(listen), "started again after it was killed")
            self.assertLess(time.time() - t0, 4, "back within seconds, not after a crash back-off")
        finally:
            for pid in subprocess.run(["pgrep", "-P", str(sup.pid)], capture_output=True, text=True).stdout.split():
                os.kill(int(pid), signal.SIGKILL)
            sup.kill()
            sup.wait(timeout=5)
