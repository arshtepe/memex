"""How text is framed for the embedding model.

nomic-embed-text is used bare, as it always was. EmbeddingGemma is trained with task prefixes and scores better with a
real title (model card v2: "Including titles significantly improves retrieval accuracy"), so for it a memory is
embedded as `title: <its WHEN line> | text: [kind] <the rest>` and a search as `task: search result | query: <text>`.
A search whose text is itself a memory (the duplicate and near-match checks) is framed as a document, so those
compare like with like.

Measured 2026-12-16 on 130 labelled cases (296 helpful memories, 1,240 memories): situation queries find 47% of the
helpful memories in the top 8 against nomic's 34.5% (+12.5, CI 8.2..16.9) and 26.7% against 21.3% in the top 3;
raw prompts are a tie. With `title: none` instead of the WHEN line it was 3.4 points worse at the top 3 and 8.
That gain did not hold: on 1,237 later cases never used for tuning (2026-12-18) situation queries tie, 28.2% against
27.3% in the top 8 (CI -1.4..3.2).
"""
import re

MEMORY = re.compile(r"^\[[a-z_]+\]\nWHEN:")
QUERY_PREFIX = "task: search result | query: "


def framed(model: str) -> bool:
    """True for models that need the task prefixes (EmbeddingGemma, v1 and v2)."""
    return (model or "").split("/")[-1].startswith("embeddinggemma")


def document(text: str) -> str:
    if not MEMORY.match(text or ""):
        return "title: none | text: " + (text or "")
    lines = text.split("\n")
    when = lines[1][len("WHEN:"):].strip() or "none"
    return f"title: {when} | text: " + "\n".join([lines[0]] + lines[2:])


def query(text: str) -> str:
    return document(text) if MEMORY.match(text or "") else QUERY_PREFIX + (text or "")


def frame(text: str, memory_action: str | None) -> str:
    return query(text) if memory_action == "search" else document(text)


def wrap(embedder, model: str):
    """Make a mem0 embedder frame every text for `model`. A no-op for models used bare."""
    if not framed(model) or getattr(embedder, "_framed", False):
        return embedder
    embed, embed_batch = embedder.embed, embedder.embed_batch

    def framed_embed(text, memory_action=None):
        return embed(frame(text, memory_action), memory_action)

    def framed_batch(texts, memory_action="add"):
        return embed_batch([frame(t, memory_action) for t in texts], memory_action)

    embedder.embed, embedder.embed_batch, embedder._framed = framed_embed, framed_batch, True
    return embedder
