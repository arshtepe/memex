import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import embedfmt  # noqa: E402

MEM = "[preference]\nWHEN: Pushing to a public repo\nDO: Use the noreply author.\nmore detail"


class EmbedFmt(unittest.TestCase):
    def test_framed_models(self):
        assert embedfmt.framed("embeddinggemma-2:270m")
        assert embedfmt.framed("embeddinggemma:300m")
        assert not embedfmt.framed("nomic-embed-text")
        assert not embedfmt.framed("")

    def test_document_takes_when_as_title(self):
        assert embedfmt.document(MEM) == ("title: Pushing to a public repo | text: [preference]\n"
                                          "DO: Use the noreply author.\nmore detail")
        assert embedfmt.document("plain text") == "title: none | text: plain text"
        assert embedfmt.document("[note]\nWHEN: \nx").startswith("title: none | text: [note]")

    def test_query_prefix_and_memory_as_query(self):
        assert embedfmt.query("why does the push fail") == "task: search result | query: why does the push fail"
        # the duplicate checks search with a memory's own text: framed as a document, like with like
        assert embedfmt.query(MEM) == embedfmt.document(MEM)

    def test_wrap_frames_by_action_and_skips_bare_models(self):
        class E:
            def __init__(self):
                self.seen = []

            def embed(self, text, memory_action=None):
                self.seen.append((text, memory_action))
                return [1.0]

            def embed_batch(self, texts, memory_action="add"):
                self.seen.extend((t, memory_action) for t in texts)
                return [[1.0] for _ in texts]

        bare = E()
        assert embedfmt.wrap(bare, "nomic-embed-text") is bare
        bare.embed("q", "search")
        assert bare.seen == [("q", "search")]

        e = embedfmt.wrap(E(), "embeddinggemma-2:270m")
        embedfmt.wrap(e, "embeddinggemma-2:270m")              # wrapping twice must not frame twice
        e.embed("q", "search")
        e.embed(MEM, "add")
        e.embed(MEM, "update")
        e.embed_batch(["a"], "add")
        assert e.seen == [("task: search result | query: q", "search"),
                          (embedfmt.document(MEM), "add"), (embedfmt.document(MEM), "update"),
                          ("title: none | text: a", "add")]
