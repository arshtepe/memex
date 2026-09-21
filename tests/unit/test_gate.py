"""gate/gate.py: a caller who connects while the backend is being replaced is held, then served, never refused.

Runs on the host with free ports: the gate as a subprocess, a tiny HTTP backend that comes up late, and a plain
socket client that connects while nothing is listening behind the gate yet.
"""
import asyncio
import os
import socket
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


class Gate(unittest.TestCase):
    def setUp(self):
        self.listen, self.backend = free_port(), free_port()
        env = dict(os.environ, GATE_LISTEN=str(self.listen), GATE_BACKEND_HOST="127.0.0.1",
                   GATE_BACKEND_PORT=str(self.backend), GATE_HOLD_SECONDS="10")
        self.proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.PIPE)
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
        self.proc.stderr.close()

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
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.PIPE)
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
        proc = subprocess.Popen([sys.executable, GATE], env=env, stderr=subprocess.PIPE)
        try:
            for _ in range(50):
                if os.path.exists(logf) and "gate on 127.0.0.1:" in open(logf).read():
                    break
                time.sleep(0.1)
            else:
                self.fail("the gate never wrote its start line to GATE_LOG")
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            lan = socket.gethostbyname(socket.gethostname())
            if not lan.startswith("127."):
                with self.assertRaises(OSError):
                    socket.create_connection((lan, port), timeout=1).close()
        finally:
            proc.terminate()
            proc.wait(timeout=5)
