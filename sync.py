"""Replication between memory servers: each device writes to its own store first, then servers exchange operations.

Every write that reaches the store (memory.add / update / delete, see SyncedMemory in server.py) becomes an
operation in a local SQLite log, stamped with a hybrid logical clock (wall ms, counter, node), so ordering holds
across machines whose clocks disagree a little. A sync worker trades operations with each peer in both directions
(pull what it has not seen, push what the peer has not seen), so one-way reachability is enough and a device that
was off catches up on its own. Applying an operation twice does nothing.

How concurrent writes merge, per field of a memory:
  counters and confidence   increments: two "helped" on two machines count twice (an absolute write resets the base)
  evidence                  appended chunks, ordered by clock (an absolute write resets the base)
  every other field         last writer wins, by clock
  deletion                  a tombstone; nothing older resurrects the memory
  concurrent supersede      the later successor wins superseded_by; the old memory is flagged needs_review listing both

Only memories replicate. Locks, presence, resources, hook state and logs stay per device.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid

DB = os.environ.get("LESSONS_SYNC_DB", "/data/sync.sqlite")
NODE = os.environ.get("LESSONS_NODE_ID") or os.environ.get("LESSONS_DEVICE_NAME", "this-mac")
SYNC_EVERY = float(os.environ.get("LESSONS_SYNC_EVERY", "10"))
BATCH = 500

COUNTERS = {"times_recalled", "times_helped", "times_contradicted", "times_unused",
            "judge_helped", "judge_misfit", "judge_checked", "judge_contradicted"}
DELTAS = COUNTERS | {"confidence"}
APPENDS = {"evidence"}
NOT_REPLICATED = {"user_id"}                 # rewritten to the receiving server's own owner id

_mu = threading.RLock()
_clock = [0, 0]
_conn: sqlite3.Connection | None = None
_wake = threading.Event()
paused = False
status: dict = {"peers": {}}


# ---- clock -------------------------------------------------------------------
def _parse(h: str) -> tuple[int, int]:
    ms, ctr, _ = h.split(".", 2)
    return int(ms), int(ctr)


def tick(observed: str | None = None) -> str:
    """Hybrid logical clock: never goes backwards, stays ahead of every clock value seen from a peer."""
    with _mu:
        now = int(time.time() * 1000)
        l, c = _clock
        if observed:
            om, oc = _parse(observed)
            new_l = max(l, now, om)
            c = (max(c, oc) + 1) if new_l == l == om else (c + 1 if new_l == l else (oc + 1 if new_l == om else 0))
            l = new_l
        else:
            if now > l:
                l, c = now, 0
            else:
                c += 1
        _clock[:] = [l, c]
        return f"{l:013d}.{c:05d}.{NODE}"


# ---- storage -----------------------------------------------------------------
def db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
        _conn = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript("""
            CREATE TABLE IF NOT EXISTS ops (seq INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT UNIQUE NOT NULL,
                hlc TEXT NOT NULL, origin TEXT NOT NULL, mem TEXT NOT NULL, type TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS state (mem TEXT PRIMARY KEY, doc TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS peers (name TEXT PRIMARY KEY, cursor_in INTEGER DEFAULT 0, cursor_out INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS peer_links (name TEXT PRIMARY KEY, url TEXT, pubkey TEXT NOT NULL, fingerprint TEXT NOT NULL,
                added_at REAL);
        """)
        # all tables are made here, once: executescript COMMITs any open transaction on this shared connection, and
        # running it later from another thread ended a transaction mid-write (2026-09-14, the genesis thread)
    return _conn


def _doc(mem: str) -> dict:
    row = db().execute("SELECT doc FROM state WHERE mem=?", (mem,)).fetchone()
    return json.loads(row[0]) if row else {"lww": {}, "delta": {}, "chunks": {}, "deleted": None, "sup": []}


def _save(mem: str, doc: dict) -> None:
    db().execute("INSERT INTO state(mem, doc) VALUES(?, ?) ON CONFLICT(mem) DO UPDATE SET doc=excluded.doc",
                 (mem, json.dumps(doc)))


# ---- merge (pure) --------------------------------------------------------------
def fold(doc: dict, op: dict) -> dict:
    """Apply one operation to a memory's replica state. Pure given (doc, op); order of arrival does not matter."""
    h, t, body = op["hlc"], op["type"], op["body"]
    if t == "delete":
        doc["deleted"] = max(doc["deleted"] or "", h)
        return doc
    if t == "set":
        for f, v in body["fields"].items():
            if f in NOT_REPLICATED:
                continue
            cur = doc["lww"].get(f)
            if cur is None or h > cur[0]:
                doc["lww"][f] = [h, v]
            if f == "superseded_by" and v and v not in doc["sup"]:
                doc["sup"].append(v)
    elif t == "delta":
        doc["delta"].setdefault(body["field"], {})[op["op_id"]] = [h, body["delta"]]
    elif t == "append":
        doc["chunks"][op["op_id"]] = [h, body["text"]]
    return doc


def view(doc: dict) -> dict:
    """The memory's fields as they should be stored, from its replica state."""
    out = {f: v for f, (_, v) in doc["lww"].items()}
    for f, ds in doc["delta"].items():
        base_h, base = doc["lww"].get(f, ["", None])
        if base is None:
            base = 0.5 if f == "confidence" else 0
        total = float(base) + sum(d for h, d in ds.values() if h > base_h)
        out[f] = round(min(1.0, max(0.0, total)), 4) if f == "confidence" else int(round(total))
    if doc["chunks"]:
        base_h, base = doc["lww"].get("evidence", ["", ""])
        out["evidence"] = (base or "") + "".join(t for h, t in sorted(doc["chunks"].values()) if h > base_h)
    if len(doc["sup"]) > 1:
        note = f"concurrent supersede on two servers: successors {', '.join(sorted(doc['sup']))}; keep one, supersede the other"
        prev = out.get("needs_review") or ""
        out["needs_review"] = note if not prev or note in prev else f"{prev}; {note}"
    return out


# ---- local writes --------------------------------------------------------------
def record(mem: str, type_: str, body: dict) -> dict:
    with _mu:
        op = {"op_id": uuid.uuid4().hex, "hlc": tick(), "origin": NODE, "mem": mem, "type": type_, "body": body}
        c = db()
        c.execute("BEGIN")
        c.execute("INSERT INTO ops(op_id, hlc, origin, mem, type, body) VALUES(?,?,?,?,?,?)",
                  (op["op_id"], op["hlc"], NODE, mem, type_, json.dumps(body)))
        _save(mem, fold(_doc(mem), op))
        c.execute("COMMIT")
    _wake.set()
    return op


def record_put(mem: str, payload: dict) -> None:
    record(mem, "set", {"fields": {k: v for k, v in payload.items() if k not in NOT_REPLICATED}})


def record_update(mem: str, fields: dict) -> None:
    """Turn an update the server just made into operations: increments for counters, chunks for appended evidence,
    last-writer-wins for the rest. Compared against the replica, which matches the store."""
    with _mu:
        cur = view(_doc(mem))
        sets = {}
        for f, v in fields.items():
            if f in NOT_REPLICATED or cur.get(f) == v:
                continue
            old = cur.get(f)
            if f in DELTAS and isinstance(v, (int, float)) and isinstance(old, (int, float)):
                record(mem, "delta", {"field": f, "delta": v - old})
            elif f in APPENDS and isinstance(v, str) and isinstance(old, str) and v.startswith(old) and len(v) > len(old):
                record(mem, "append", {"field": f, "text": v[len(old):]})
            else:
                sets[f] = v
        if sets:
            record(mem, "set", {"fields": sets})


def record_delete(mem: str) -> None:
    record(mem, "delete", {})


# ---- remote writes ---------------------------------------------------------------
def apply(ops: list[dict], materialize) -> dict:
    """Apply a peer's operations. materialize(mem, view|None) writes the result to the store (None = deleted)."""
    applied = skipped = 0
    touched = set()
    with _mu:
        c = db()
        for op in ops:
            if c.execute("SELECT 1 FROM ops WHERE op_id=?", (op["op_id"],)).fetchone():
                skipped += 1
                continue
            tick(op["hlc"])
            c.execute("BEGIN")
            c.execute("INSERT INTO ops(op_id, hlc, origin, mem, type, body) VALUES(?,?,?,?,?,?)",
                      (op["op_id"], op["hlc"], op["origin"], op["mem"], op["type"], json.dumps(op["body"])))
            _save(op["mem"], fold(_doc(op["mem"]), op))
            c.execute("COMMIT")
            touched.add(op["mem"])
            applied += 1
        for mem in touched:
            doc = _doc(mem)
            materialize(mem, None if doc["deleted"] and not any(h > doc["deleted"] for h, _ in doc["lww"].values()) else view(doc))
    return {"applied": applied, "skipped": skipped, "memories": len(touched)}


def ops_after(seq: int, limit: int = BATCH, exclude_origin: str | None = None) -> list[dict]:
    q = "SELECT seq, op_id, hlc, origin, mem, type, body FROM ops WHERE seq > ?"
    args: list = [seq]
    if exclude_origin:
        q += " AND origin != ?"
        args.append(exclude_origin)
    rows = db().execute(q + " ORDER BY seq LIMIT ?", (*args, limit)).fetchall()
    return [{"seq": r[0], "op_id": r[1], "hlc": r[2], "origin": r[3], "mem": r[4], "type": r[5], "body": json.loads(r[6])}
            for r in rows]


def count() -> int:
    return db().execute("SELECT COUNT(*) FROM ops").fetchone()[0]


def needs_genesis() -> bool:
    return db().execute("SELECT v FROM meta WHERE k='genesis'").fetchone() is None


def mark_genesis(n: int) -> None:
    db().execute("INSERT OR REPLACE INTO meta(k, v) VALUES('genesis', ?)", (json.dumps({"at": time.time(), "memories": n}),))


# ---- identity, pairing, transport -------------------------------------------------------
# No shared secrets between servers. Each server has an Ed25519 identity key and a self-signed TLS certificate in its
# private data volume. To pair, one machine shows a short code (valid 60 seconds, single use) and it is typed on the
# other; both sides prove knowledge of it over HTTPS while exchanging public keys, with the TLS certificate each saw
# bound into the proof, so nobody in between can take part. Wrong codes burn the code and lock pairing after a few.
# Afterwards every sync request is signed with the sender's key and the peer's certificate is pinned.
import base64
import http.client
import secrets as _secrets
import ssl
from urllib.parse import urlparse

TLS_DIR = os.environ.get("LESSONS_TLS_DIR", "/data/tls")
CODE_TTL = float(os.environ.get("LESSONS_PAIR_CODE_TTL_S", "60"))
MAX_FAILS = int(os.environ.get("LESSONS_PAIR_MAX_FAILS", "5"))
LOCK_WINDOW_S = float(os.environ.get("LESSONS_PAIR_LOCK_S", "600"))
PBKDF2_ROUNDS = int(os.environ.get("LESSONS_PAIR_PBKDF2_ROUNDS", "300000"))
MAX_SKEW_S = 300
MAX_OP_BYTES = 256_000
OP_TYPES = {"set", "delta", "append", "delete"}
CODE_ALNUM = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz"     # no 0 O o 1 I l
CODE_SPECIAL = "#$%*+=?@"
_seen_sigs: dict[str, float] = {}


class PinError(Exception):
    pass


class AuthError(Exception):
    pass


def _pair_tables() -> None:
    db()                                              # tables are created when the connection opens


def ensure_identity() -> dict:
    """{"node", "pubkey" (Ed25519 raw, b64), "fingerprint" (sha256 of the TLS cert), "cert", "key"}; made once."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    from cryptography.x509.oid import NameOID
    import datetime as dt
    os.makedirs(TLS_DIR, mode=0o700, exist_ok=True)
    cert_p, key_p, id_p = (os.path.join(TLS_DIR, n) for n in ("cert.pem", "key.pem", "identity.pem"))

    def write_private(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    if not os.path.exists(id_p):
        write_private(id_p, ed25519.Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    if not (os.path.exists(cert_p) and os.path.exists(key_p)):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"lessons-{NODE}")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=3650)).sign(key, hashes.SHA256()))
        write_private(key_p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        with open(cert_p, "wb") as fh:
            fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(id_p, "rb") as fh:
        priv = serialization.load_pem_private_key(fh.read(), password=None)
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    with open(cert_p, "rb") as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read().decode())
    return {"node": NODE, "pubkey": base64.b64encode(pub).decode(), "fingerprint": hashlib.sha256(der).hexdigest(),
            "cert": cert_p, "key": key_p, "_priv": priv}


# ---- pairing code: shown on one machine, typed on the other --------------------------------
_code = {"value": None, "until": 0.0}
_fails: list[float] = []
_locked_until = [0.0]


def new_code() -> str:
    """6 characters: exactly one special, the rest letters and digits without look-alikes."""
    chars = [_secrets.choice(CODE_ALNUM) for _ in range(5)]
    chars.insert(_secrets.randbelow(6), _secrets.choice(CODE_SPECIAL))
    return "".join(chars)


def current_code() -> dict:
    """The code to type on the other machine and how long it lasts. A fresh one every CODE_TTL seconds."""
    with _mu:
        if time.time() < _locked_until[0]:
            raise ValueError(f"pairing is locked for {int(_locked_until[0] - time.time())}s after repeated wrong codes")
        if not _code["value"] or time.time() >= _code["until"]:
            _code.update(value=new_code(), until=time.time() + CODE_TTL)
        return {"code": _code["value"], "expires_in_s": max(1, int(_code["until"] - time.time())), "node": NODE}


def _proof_key(code: str, salt: str) -> bytes:
    # slow on purpose: a captured exchange cannot be brute-forced offline in any useful time
    return hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), PBKDF2_ROUNDS)


def _proof(key: bytes, label: str, parts: list[str]) -> str:
    import hmac
    return hmac.new(key, "|".join([label] + parts).encode(), hashlib.sha256).hexdigest()


def _transcript(req: dict) -> list[str]:
    return [req["name"], req["url"], req["pubkey"], req["fingerprint"], req["nonce"], req["peer_fingerprint"]]


def _clean_name(name: str) -> str:
    if not (isinstance(name, str) and 0 < len(name) <= 40 and all(c.isalnum() or c in "-_." for c in name)):
        raise ValueError("node name: 1-40 letters, digits, - _ .")
    if name == NODE:
        raise ValueError("the peer has this server's own node name; give each server its own LESSONS_NODE_ID")
    return name


def _https_url(url: str) -> str:
    u = urlparse(url or "")
    if u.scheme != "https" or not u.hostname or not u.port:
        raise ValueError("url must be https://host:port")
    return f"https://{u.hostname}:{u.port}"


def _add_link(name: str, url: str, pubkey: str, fingerprint: str) -> None:
    _pair_tables()
    db().execute("INSERT INTO peer_links(name, url, pubkey, fingerprint, added_at) VALUES(?,?,?,?,?) ON CONFLICT(name) "
                 "DO UPDATE SET url=excluded.url, pubkey=excluded.pubkey, fingerprint=excluded.fingerprint, added_at=excluded.added_at",
                 (name, url, pubkey, fingerprint, time.time()))


def accept_pairing(req: dict) -> dict:
    """The machine showing the code. Refuses and rotates the code on any failure; locks after MAX_FAILS."""
    with _mu:
        now = time.time()
        if now < _locked_until[0]:
            raise AuthError("pairing is locked after repeated wrong codes; try again later")
        me = ensure_identity()
        try:
            name, url = _clean_name(req.get("name")), _https_url(req.get("url"))
            for k in ("pubkey", "fingerprint", "nonce", "peer_fingerprint", "proof"):
                if not isinstance(req.get(k), str):
                    raise ValueError(f"missing {k}")
            if len(base64.b64decode(req["pubkey"])) != 32 or len(req["fingerprint"]) != 64 or len(req["nonce"]) < 32:
                raise ValueError("bad key material")
            if not _secrets.compare_digest(req["peer_fingerprint"], me["fingerprint"]):
                raise AuthError("the other side saw a different certificate (someone in between?)")
            code = _code["value"]
            if not code or now >= _code["until"]:
                raise AuthError("no valid pairing code (show a fresh one and retry within 60 seconds)")
            key = _proof_key(code, req["nonce"] + me["fingerprint"])
            if not _secrets.compare_digest(_proof(key, "initiator", _transcript(req)), req["proof"]):
                raise AuthError("wrong pairing code")
        except (AuthError, ValueError):
            _fails[:] = [t for t in _fails if now - t < LOCK_WINDOW_S] + [now]
            _code.update(value=None, until=0.0)                  # every failure burns the code
            if len(_fails) >= MAX_FAILS:
                _locked_until[0], _fails[:] = now + LOCK_WINDOW_S, []
            raise
        _code.update(value=None, until=0.0)                      # single use
        _fails.clear()
        _add_link(name, url, req["pubkey"], req["fingerprint"])
        reply = {"name": NODE, "pubkey": me["pubkey"], "fingerprint": me["fingerprint"]}
        reply["proof"] = _proof(key, "responder", _transcript(req) + [reply["name"], reply["pubkey"]])
    _wake.set()
    return reply


def pair_with(peer_url: str, my_url: str, code: str, post) -> dict:
    """The machine where the code is typed. post(url, path, body) -> (json, certificate fingerprint seen)."""
    peer_url, my_url = _https_url(peer_url), _https_url(my_url)
    me = ensure_identity()
    probe, seen_fp = post(peer_url, "/sync/pair/hello", {})
    req = {"name": NODE, "url": my_url, "pubkey": me["pubkey"], "fingerprint": me["fingerprint"],
           "nonce": _secrets.token_hex(32), "peer_fingerprint": seen_fp}
    key = _proof_key(code.strip(), req["nonce"] + seen_fp)
    req["proof"] = _proof(key, "initiator", _transcript(req))
    reply, seen2 = post(peer_url, "/sync/pair", req)
    if seen2 != seen_fp or reply.get("fingerprint") != seen_fp:
        raise PinError("the other server's certificate changed during pairing")
    if not _secrets.compare_digest(_proof(key, "responder", _transcript(req) + [reply.get("name", ""), reply.get("pubkey", "")]),
                                   reply.get("proof", "")):
        raise AuthError("the other server could not prove it knows the code")
    name = _clean_name(reply["name"])
    _add_link(name, peer_url, reply["pubkey"], seen_fp)
    _wake.set()
    return {"peer": name, "url": peer_url}


def remove_peer(name: str) -> bool:
    _pair_tables()
    with _mu:
        a = db().execute("DELETE FROM peer_links WHERE name=?", (name,)).rowcount
        db().execute("DELETE FROM peers WHERE name=?", (name,))
    return bool(a)


def peers() -> list[dict]:
    _pair_tables()
    rows = db().execute("SELECT name, url, pubkey, fingerprint, added_at FROM peer_links ORDER BY name").fetchall()
    return [{"name": r[0], "url": r[1], "pubkey": r[2], "fingerprint": r[3], "added_at": r[4]} for r in rows]


# signed requests
def _message(method: str, path: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join([method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest()]).encode()


def sign_headers(method: str, path: str, body: bytes) -> dict:
    me = ensure_identity()
    ts = str(int(time.time()))
    # Ed25519 is deterministic: without a nonce two identical requests in one second would look like a replay
    nonce = _secrets.token_hex(12)
    sig = me["_priv"].sign(_message(method, path, ts, nonce, body))
    return {"X-Lessons-Node": NODE, "X-Lessons-Time": ts, "X-Lessons-Nonce": nonce,
            "X-Lessons-Signature": base64.b64encode(sig).decode()}


def verify_request(method: str, path: str, headers: dict, body: bytes) -> str:
    """The paired peer that signed this request, or AuthError. Checks the key, the clock window and replays."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    node, ts, sig = headers.get("x-lessons-node"), headers.get("x-lessons-time") or "", headers.get("x-lessons-signature") or ""
    nonce = headers.get("x-lessons-nonce") or ""
    peer = next((p for p in peers() if p["name"] == node), None)
    if not peer:
        raise AuthError("not a paired peer")
    try:
        if not 16 <= len(nonce) <= 64:
            raise ValueError("missing nonce")
        if abs(time.time() - int(ts)) > MAX_SKEW_S:
            raise AuthError("request time outside the allowed window")
        Ed25519PublicKey.from_public_bytes(base64.b64decode(peer["pubkey"])).verify(base64.b64decode(sig), _message(method, path, ts, nonce, body))
    except (ValueError, InvalidSignature):
        raise AuthError("bad signature") from None
    with _mu:
        now = time.time()
        for k in [k for k, t in _seen_sigs.items() if now - t > 2 * MAX_SKEW_S]:
            del _seen_sigs[k]
        if sig in _seen_sigs:
            raise AuthError("replayed request")
        _seen_sigs[sig] = now
    return node


def https(url: str, fingerprint: str | None, method: str, path: str, body: dict | None = None, sign: bool = True,
          timeout: float = 30) -> tuple[dict, str]:
    """HTTPS to a peer. With a fingerprint, nothing is sent unless the certificate matches it. Returns (json, seen fp)."""
    u = urlparse(url)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # trust comes from the pinned fingerprint, not from a CA
    conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout, context=ctx)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        seen = hashlib.sha256(der).hexdigest() if der else ""
        if fingerprint is not None and not _secrets.compare_digest(seen, fingerprint):
            raise PinError(f"certificate of {u.hostname}:{u.port} does not match the pinned fingerprint")
        data = json.dumps(body).encode() if body is not None else b""
        headers = {"Content-Type": "application/json"}
        if sign:
            headers.update(sign_headers(method, path, data))
        conn.request(method, path, body=data if body is not None else None, headers=headers)
        r = conn.getresponse()
        raw = r.read().decode()
        if r.status >= 400:
            raise RuntimeError(f"{method} {path} -> HTTP {r.status}: {raw[:200]}")
        return (json.loads(raw) if raw else {}), seen
    finally:
        conn.close()


def call(p: dict, method: str, path: str, body: dict | None = None) -> dict:
    return https(p["url"], p["fingerprint"], method, path, body, sign=True)[0]


def valid_op(op: dict, sender: str) -> str | None:
    """Why a peer's operation is refused, or None. A peer may forward others' operations but never forge ours."""
    if not isinstance(op, dict):
        return "not an object"
    for k, t in (("op_id", str), ("hlc", str), ("origin", str), ("mem", str), ("type", str), ("body", dict)):
        if not isinstance(op.get(k), t):
            return f"missing or bad {k}"
    if op["type"] not in OP_TYPES:
        return "unknown type"
    if op["origin"] == NODE:
        return "claims to be this server's own write"
    try:
        ms, _ = _parse(op["hlc"])
    except (ValueError, IndexError):
        return "bad clock"
    if ms > time.time() * 1000 + 24 * 3600 * 1000:
        return "clock more than a day in the future"
    if len(json.dumps(op["body"])) > MAX_OP_BYTES:
        return "too large"
    if op["type"] == "set" and not isinstance(op["body"].get("fields"), dict):
        return "set without fields"
    if op["type"] == "delta" and not (op["body"].get("field") in DELTAS and isinstance(op["body"].get("delta"), (int, float))):
        return "bad delta"
    if op["type"] == "append" and not (op["body"].get("field") in APPENDS and isinstance(op["body"].get("text"), str)):
        return "bad append"
    return None


def _cursors(name: str) -> tuple[int, int]:
    row = db().execute("SELECT cursor_in, cursor_out FROM peers WHERE name=?", (name,)).fetchone()
    return (row[0], row[1]) if row else (0, 0)


def _set_cursor(name: str, col: str, v: int) -> None:
    db().execute(f"INSERT INTO peers(name, {col}) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET {col}=excluded.{col}", (name, v))


def sync_peer(p: dict, materialize) -> dict:
    name, got, sent = p["name"], 0, 0
    cin, cout = _cursors(name)
    while True:                                                    # pull what the peer has that we have not seen
        r = call(p, "GET", f"/sync/ops?after={cin}&limit={BATCH}")
        batch = r.get("ops", [])
        ok = [o for o in batch if o.get("origin") != NODE and valid_op(o, name) is None]
        if ok:
            got += apply(ok, materialize)["applied"]
        if batch:
            cin = batch[-1]["seq"]
            _set_cursor(name, "cursor_in", cin)
        if len(batch) < BATCH:
            break
    while True:                                                    # push what the peer has not seen
        ops = ops_after(cout, BATCH, exclude_origin=name)
        if not ops:
            break
        call(p, "POST", "/sync/ops", {"ops": ops})
        cout = ops[-1]["seq"]
        _set_cursor(name, "cursor_out", cout)
        sent += len(ops)
    return {"pulled": got, "pushed": sent}


_round = threading.Lock()


def run_once(materialize, emit=lambda *a, **k: None) -> None:
    with _round:                                                   # the worker and /sync/now never interleave
        _run_once(materialize, emit)


def _run_once(materialize, emit) -> None:
    for p in peers():
        st = status["peers"].setdefault(p["name"], {})
        try:
            r = sync_peer(p, materialize)
            st.update(ok_at=time.time(), error=None, **r)
            if r["pulled"] or r["pushed"]:
                emit("sync.peer", peer=p["name"], **r)
        except Exception as e:  # noqa: BLE001  a peer being away is normal; it is retried
            msg = f"{type(e).__name__}: {e}"[:200]
            if st.get("error") != msg:
                emit("sync.peer", peer=p["name"], ok=False, error=msg)
            st.update(error=msg, error_at=time.time())


def wake() -> None:
    _wake.set()


def start(materialize, emit=lambda *a, **k: None) -> None:
    def loop():
        while True:
            _wake.wait(timeout=SYNC_EVERY)
            _wake.clear()
            if not paused:
                run_once(materialize, emit)
    threading.Thread(target=loop, name="sync", daemon=True).start()
