"""Copy the memory store into a new Qdrant collection embedded with another model.

Runs inside the lessons container (it has the Qdrant key, the Ollama address and embedfmt.py):

    docker exec -i <lessons container> python - --target lessons_eg2 --model embeddinggemma-2:270m < tools/reembed.py

Every point keeps its id and payload; only the vector is new, framed for the model as the server frames it
(embedfmt.document). The source collection is never written, so switching back is only a matter of pointing
LESSONS_COLLECTION and EMBED_MODEL at it again. Run it once before the switch, then again with --catch-up right after:
that copies whatever was written to the source in between (new points, and points whose payload changed and is newer
than the copy). Points that exist only in the target are new writes after the switch and are left alone.
"""
import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.getcwd())
import embedfmt  # noqa: E402
from qdrant_client import QdrantClient, models  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--source", default="lessons")
ap.add_argument("--target", required=True)
ap.add_argument("--model", required=True)
ap.add_argument("--catch-up", action="store_true")
ap.add_argument("--batch", type=int, default=32)
a = ap.parse_args()
assert a.source != a.target, "source and target must differ"

qd = QdrantClient(host=os.environ.get("QDRANT_HOST", "qdrant"), port=int(os.environ.get("QDRANT_PORT", "6333")),
                  api_key=os.environ.get("QDRANT_API_KEY") or None, https=False)
ollama = os.environ.get("OLLAMA_URL", "http://ollama:11434")


def embed(texts):
    body = json.dumps({"model": a.model, "input": [embedfmt.document(t) if embedfmt.framed(a.model) else t
                                                   for t in texts], "truncate": True}).encode()
    req = urllib.request.Request(ollama + "/api/embed", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        out = json.load(r)["embeddings"]
    assert len(out) == len(texts) and all(v and v[0] == v[0] for v in out), "bad or NaN embeddings"
    return out


def scroll(name):
    off = None
    while True:
        pts, off = qd.scroll(name, limit=256, offset=off, with_payload=True, with_vectors=False)
        yield from pts
        if off is None:
            return


src = qd.get_collection(a.source)
dims = len(embed(["probe"])[0])
if not qd.collection_exists(a.target):
    if a.catch_up:
        sys.exit(f"{a.target} does not exist: run without --catch-up first")
    qd.create_collection(a.target, vectors_config=models.VectorParams(size=dims, distance=src.config.params.vectors.distance))
    for field, schema in (src.payload_schema or {}).items():
        qd.create_payload_index(a.target, field_name=field, field_schema=schema.data_type)
    print(f"created {a.target} ({dims} dims, {len(src.payload_schema or {})} payload indexes)", flush=True)

have = {}
if a.catch_up:
    have = {str(p.id): p.payload or {} for p in scroll(a.target)}

todo, skipped = [], 0
for p in scroll(a.source):
    payload = p.payload or {}
    if not payload.get("data"):
        skipped += 1
        continue
    old = have.get(str(p.id))
    if old is not None and (old == payload or str(old.get("updated_at") or "") > str(payload.get("updated_at") or "")):
        continue
    todo.append((p.id, payload))

for i in range(0, len(todo), a.batch):
    chunk = todo[i:i + a.batch]
    vecs = embed([pl["data"] for _, pl in chunk])
    qd.upsert(a.target, points=[models.PointStruct(id=pid, vector=v, payload=pl) for (pid, pl), v in zip(chunk, vecs)])
    print(f"{min(i + a.batch, len(todo))}/{len(todo)}", flush=True)

n_src = qd.count(a.source, exact=True).count
n_tgt = qd.count(a.target, exact=True).count
print(json.dumps({"copied": len(todo), "skipped_no_text": skipped, "source": n_src, "target": n_tgt,
                  "only_in_target": len(set(have) - {str(p.id) for p in scroll(a.source)}) if a.catch_up else 0}))
