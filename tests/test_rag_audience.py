import sys
import unittest
from pathlib import Path
from unittest import mock

import faiss
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import rag  # noqa: E402


def entry(name, collection, audience):
    return {"document": name, "source": f"documents/{collection}/{name}.md", "collection": collection,
            "audience": audience, "last_updated": None, "chunk_id": f"{name}#0", "text": name}


ENTRIES = [entry("offer", "employment", "hr"), entry("memo", "internal_memos", "all"),
           entry("promo", "manager_playbook", "manager"), entry("career", "handbook", "all")]


class AudienceFilterTests(unittest.TestCase):
    """The filter runs on the index query, before the top-k limit, with no embedding service involved."""

    def setUp(self):
        index = faiss.IndexFlatIP(2)
        index.add(np.array([[1, 0], [0.9, 0.1], [0.8, 0.2], [0.7, 0.3]], dtype="float32"))
        patches = [mock.patch.object(rag, "_index", lambda: (index, ENTRIES)),
                   mock.patch.object(rag, "embed_text", lambda text: [1.0, 0.0])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def sources(self, corpus, **flags):
        return {r["document"] for r in rag.search(corpus, "q", k=10, **flags)}

    def test_employment_is_tagged_hr_in_the_real_index_build(self):
        built = {e["collection"]: e["audience"] for e in rag._build_entries()}
        self.assertEqual((built["employment"], built["manager_playbook"], built["handbook"]), ("hr", "manager", "all"))

    def test_hr_documents_need_the_hr_flag(self):
        self.assertEqual(self.sources("hr_docs"), {"memo"})
        self.assertEqual(self.sources("hr_docs", is_hr=True), {"offer", "memo"})

    def test_manager_flag_does_not_open_hr_documents_and_hr_flag_does_not_open_the_playbook(self):
        self.assertNotIn("offer", self.sources("hr_docs", is_manager=True))
        self.assertNotIn("promo", self.sources("manager_playbook", is_hr=True))

    def test_the_all_corpus_never_leaks_restricted_audiences_by_default(self):
        self.assertEqual(self.sources("all"), {"memo", "career"})
        self.assertEqual(self.sources("all", is_manager=True, is_hr=True), {"offer", "memo", "promo", "career"})
