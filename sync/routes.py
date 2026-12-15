"""The /sync/* HTTP routes. Pairing codes, status and peer management answer only on the trusted (loopback) port;
a peer reaches /sync/pair/hello, /sync/pair, signed /sync/ops, /sync/pq and /sync/select on the sync port (which routes a
port serves is the application's auth middleware's job)."""
from __future__ import annotations

import asyncio
import json

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import engine, transport, worker


def register(mcp, materialize, *, trusted, failed, emit, select=None) -> None:
    """mcp: the app to add routes to (FastMCP.custom_route). trusted(request) -> bool: came in on the loopback port.
    failed(ip): count a failed attempt toward blocking the address. emit(event, **fields): the event log.
    select(body) -> {"ids": [...] or None}: memory selection for a paired peer that shares this server's model box."""

    async def signed_sender(request: Request, body: bytes) -> str | Response:
        """The paired peer that signed this request, "local" on the loopback port, or the 401 to return."""
        if trusted(request):
            return "local"
        ip = request.client.host if request.client else "?"
        headers = {k.decode().lower(): v.decode() for k, v in request.scope.get("headers") or []}
        qs = request.scope.get("query_string") or b""
        path = request.scope["path"] + ("?" + qs.decode() if qs else "")
        try:
            return await asyncio.to_thread(transport.verify_request, request.method, path, headers, body)
        except transport.AuthError as e:
            failed(ip)
            emit("sync.refused", ip=ip, reason=str(e))
            return JSONResponse({"error": str(e)}, status_code=401)

    def local_only() -> Response:
        return JSONResponse({"error": "only from this machine (the loopback port)"}, status_code=403)

    async def body_json(request: Request) -> dict:
        try:
            return await request.json()
        except Exception:  # noqa: BLE001
            return {}

    def sync_off() -> Response:
        return JSONResponse({"error": "sync is off on this machine: set LESSONS_SYNC=on in .env, then run "
                                      "python3 tools/install_gate.py (docs/two-servers.md)"}, status_code=409)

    @mcp.custom_route("/sync/code", methods=["GET"])
    async def sync_code(request: Request) -> Response:
        """The pairing code to type on the other machine (60 seconds, one use)."""
        if not trusted(request):
            return local_only()
        if not transport.ENABLED:
            return sync_off()
        try:
            return JSONResponse(await asyncio.to_thread(transport.current_code))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=423)

    @mcp.custom_route("/sync/connect", methods=["POST"])
    async def sync_connect(request: Request) -> Response:
        """Pair with another server using the code it shows: {url, my_url, code}."""
        if not trusted(request):
            return local_only()
        if not transport.ENABLED:
            return sync_off()
        b = await body_json(request)

        def post(url, path, body):
            return transport.https(url, None, "POST", path, body, sign=False)
        try:
            r = await asyncio.to_thread(transport.pair_with, b.get("url") or "", b.get("my_url") or "", b.get("code") or "", post)
            emit("sync.connect", peer=r["peer"], url=r["url"])
            return JSONResponse(r)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:300]
            emit("sync.connect", url=b.get("url"), error=msg[:200])
            return JSONResponse({"error": msg}, status_code=400)

    @mcp.custom_route("/sync/pair/hello", methods=["POST"])
    async def sync_pair_hello(request: Request) -> Response:
        """Lets the other side see this server's certificate before it proves the code."""
        return JSONResponse({"node": engine.NODE})

    @mcp.custom_route("/sync/pair", methods=["POST"])
    async def sync_pair(request: Request) -> Response:
        b = await body_json(request)
        ip = request.client.host if request.client else "?"
        try:
            r = await asyncio.to_thread(transport.accept_pairing, b)
            emit("sync.paired", ip=ip, peer=str(b.get("name"))[:40])
            return JSONResponse(r)
        except (transport.AuthError, ValueError) as e:
            failed(ip)
            emit("sync.pair_refused", ip=ip, name=str(b.get("name"))[:40], reason=str(e)[:120])
            return JSONResponse({"error": str(e)}, status_code=401)

    @mcp.custom_route("/sync/ops", methods=["GET", "POST"])
    async def sync_ops(request: Request) -> Response:
        """Operations for a paired peer (signed request), or for this machine on the loopback port."""
        body = await request.body()
        sender = await signed_sender(request, body)
        if isinstance(sender, Response):
            return sender
        if request.method == "GET":
            q = request.query_params
            ops = await asyncio.to_thread(engine.ops_after, int(q.get("after") or 0), min(int(q.get("limit") or 500), 500))
            return JSONResponse({"node": engine.NODE, "ops": ops})
        try:
            incoming = json.loads(body or b"{}").get("ops") or []
        except ValueError:
            return JSONResponse({"error": "bad json"}, status_code=400)
        good = [o for o in incoming[:1000] if engine.valid_op(o) is None]
        r = await asyncio.to_thread(engine.apply, good, materialize)
        r["refused"] = len(incoming) - len(good)
        if r["applied"] or r["refused"]:
            emit("sync.received", sender=sender, **r)
        return JSONResponse(r)

    @mcp.custom_route("/sync/pq", methods=["POST"])
    async def sync_pq(request: Request) -> Response:
        """A paired peer announces its ML-DSA key and certificate (signed like /sync/ops); the reply is ours.
        From then on each side requires the other's ML-DSA signature and certificate (sync/transport.py)."""
        body = await request.body()
        sender = await signed_sender(request, body)
        if isinstance(sender, Response):
            return sender
        if sender == "local":
            return JSONResponse({"error": "only from a paired peer"}, status_code=400)
        try:
            b = json.loads(body or b"{}")
            new = await asyncio.to_thread(transport.store_announcement, sender, b if isinstance(b, dict) else {})
        except (ValueError, transport.AuthError) as e:
            emit("sync.pq_refused", peer=sender, reason=str(e)[:120])
            return JSONResponse({"error": str(e)}, status_code=409)
        if new:
            emit("sync.pq", peer=sender, side="responder")
        return JSONResponse(await asyncio.to_thread(transport.announcement))

    @mcp.custom_route("/sync/select", methods=["POST"])
    async def sync_select(request: Request) -> Response:
        """Pick memories for a paired peer's session with this server's selector, so two servers that share one model
        box share one cached index (selector.VIA). Signed like /sync/ops; the text arrives already redacted."""
        body = await request.body()
        sender = await signed_sender(request, body)
        if isinstance(sender, Response):
            return sender
        if select is None:
            return JSONResponse({"error": "selection is not served here"}, status_code=404)
        try:
            b = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse({"error": "bad json"}, status_code=400)
        return JSONResponse(await asyncio.to_thread(select, b if isinstance(b, dict) else {}))

    @mcp.custom_route("/sync/status", methods=["GET"])
    async def sync_status(request: Request) -> Response:
        if not trusted(request):
            return local_only()

        def build():
            me = transport.ensure_identity()
            return {"node": engine.NODE, "fingerprint": me["fingerprint"], "pq_fingerprint": me["pq_fingerprint"],
                    "ops": engine.count(), "paused": worker.paused,
                    "peers": [{"name": p["name"], "url": p["url"], "fingerprint": p["fingerprint"][:16],
                               "post_quantum": bool(p.get("pq_pubkey")),
                               "cursors": dict(zip(("in", "out"), worker.cursors(p["name"]))),
                               **worker.status["peers"].get(p["name"], {})} for p in transport.peers()]}
        return JSONResponse(await asyncio.to_thread(build))

    @mcp.custom_route("/sync/peers/remove", methods=["POST"])
    async def sync_remove(request: Request) -> Response:
        if not trusted(request):
            return local_only()
        b = await body_json(request)
        return JSONResponse({"removed": await asyncio.to_thread(transport.remove_peer, b.get("name") or "")})

    @mcp.custom_route("/sync/pause", methods=["POST"])
    async def sync_pause(request: Request) -> Response:
        if not trusted(request):
            return local_only()
        worker.paused = bool((await body_json(request)).get("paused"))
        return JSONResponse({"paused": worker.paused})

    @mcp.custom_route("/sync/now", methods=["POST"])
    async def sync_now(request: Request) -> Response:
        """Run one sync round with every peer now and return how it went."""
        if not trusted(request):
            return local_only()
        await asyncio.to_thread(worker.run_once, materialize, emit, True)     # tries peers whose breaker is open too
        return JSONResponse({"peers": worker.status["peers"]})
