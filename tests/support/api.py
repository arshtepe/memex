"""Helpers for the API integration tests: the test server's address, HTTP and MCP calls, a reset."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BASE = os.environ.get("LESSONS_TEST_SERVER", "http://127.0.0.1:18765")
LAN = "http://127.0.0.1:18766"                     # the test server's token-required port
TOKENS = {"dev-a": "test-token-dev-a-not-a-secret-0000000000000000", "dev-b": "test-token-dev-b-not-a-secret-1111111111111111"}
QDRANT = os.environ.get("LESSONS_QDRANT", "http://127.0.0.1:6333")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools"))
import qdrant_key  # noqa: E402
QDRANT_HEADERS = qdrant_key.headers({"Content-Type": "application/json"})
COLLECTION = "lessons_test"


def container_of(service: str) -> str:
    """The running container of a compose service. Compose names it project_service_1 (Docker Desktop 20.10) or
    project-service-1 (Docker 29, Windows), so look it up by its labels; the old name if docker cannot say."""
    project = os.environ.get("COMPOSE_PROJECT_NAME", "lessons-mem0")
    try:
        out = subprocess.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
                              "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"],
                             capture_output=True, text=True, timeout=20).stdout.split()
    except (OSError, subprocess.SubprocessError):
        out = []
    return out[0] if out else f"{project}_{service}_1"


CONTAINER = container_of("lessons-test")
# the second test server, for replication tests (tests/integration/test_sync.py)
BASE_B = "http://127.0.0.1:18865"
COLLECTION_B = "lessons_test_b"
CONTAINER_B = container_of("lessons-test-b")


def sid(tag: str = "") -> str:
    """A fresh session id per test, so tests never see each other's claims, holds or presence."""
    return ("TSTAPI" + tag + uuid.uuid4().hex)[:12]


def http(method: str, path: str, body: dict | None = None, timeout: float = 30, base: str = BASE) -> tuple[int, object]:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            code = r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read().decode(), e.code
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, raw


def get(path: str, **kw):
    return http("GET", path, **kw)


def post(path: str, body: dict, **kw):
    return http("POST", path, body, **kw)


def mcp(tool: str, args: dict, timeout: float = 60, base: str = BASE) -> str:
    """Call one MCP tool over streamable HTTP; returns the text of the result (or the error text)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def rpc(b, s=None):
        h = dict(headers, **({"mcp-session-id": s} if s else {}))
        with urllib.request.urlopen(urllib.request.Request(base + "/mcp", data=json.dumps(b).encode(), headers=h), timeout=timeout) as r:
            s = r.headers.get("mcp-session-id") or s
            raw = r.read().decode()
        d = [json.loads(l[5:]) for l in raw.splitlines() if l.startswith("data:")] or ([json.loads(raw)] if raw.strip().startswith("{") else [])
        return s, (d[-1] if d else {})

    s, _ = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "tests", "version": "0"}}})
    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, s)
    _, r = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, s)
    if "error" in r:
        return "RPC-ERROR: " + json.dumps(r["error"])
    return " ".join(c.get("text", "") for c in r.get("result", {}).get("content", []))


def healthy(timeout: float = 60, base: str = BASE) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            code, body = get("/health", timeout=3, base=base)
            if code == 200 and isinstance(body, dict) and body.get("ok"):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return False


def reset_store(collection: str = COLLECTION, container: str = CONTAINER, base: str = BASE) -> None:
    """Empty the test collection (never the real one) and the test server's state files, including its sync log and
    peers (its key stays), then restart it so no in-memory state survives."""
    assert collection != "lessons"
    body = json.dumps({"filter": {"must": [{"is_empty": {"key": "__never_set__"}}]}}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(f"{QDRANT}/collections/{collection}/points/delete?wait=true",
                                                      data=body, headers=QDRANT_HEADERS), timeout=20).read()
    except urllib.error.HTTPError as e:
        if e.code != 404:                         # no collection yet is fine: the server creates it
            raise
    subprocess.run(["docker", "exec", container, "sh", "-c", "rm -f /data/*.json /data/*.tmp /data/sync.sqlite*"], check=False,
                   capture_output=True)
    subprocess.run(["docker", "restart", container], check=True, capture_output=True)
    if not healthy(90, base=base):
        raise RuntimeError("test server did not come back after reset")


def count_points(collection: str = COLLECTION) -> int:
    body = json.dumps({"exact": True}).encode()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(f"{QDRANT}/collections/{collection}/points/count", data=body,
                                                                headers=QDRANT_HEADERS), timeout=10).read())
    return r["result"]["count"]


def point(mem: str, collection: str = COLLECTION) -> dict | None:
    """One memory's stored payload, straight from Qdrant, or None."""
    body = json.dumps({"ids": [mem], "with_payload": True}).encode()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(f"{QDRANT}/collections/{collection}/points", data=body,
                                                                headers=QDRANT_HEADERS), timeout=10).read())
    return r["result"][0]["payload"] if r["result"] else None
