from __future__ import annotations

import json
import unittest
from collections import Counter
from pathlib import Path

GOLD = Path(__file__).with_name("gold.json")
ROOT = Path(__file__).resolve().parents[2]


class GoldSetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gold = json.loads(GOLD.read_text())
        cls.documents = cls.gold["documents"]
        cls.queries = cls.gold["queries"]

    def test_corpus_size(self) -> None:
        self.assertEqual(len(self.documents), 20)

    def test_document_ids_are_unique(self) -> None:
        ids = [document["id"] for document in self.documents]
        self.assertEqual(len(ids), len(set(ids)))

    def test_document_paths_exist(self) -> None:
        for document in self.documents:
            self.assertTrue((ROOT / document["path"]).is_file(), document["path"])

    def test_query_count_and_types(self) -> None:
        self.assertEqual(len(self.queries), 30)
        counts = Counter(query["type"] for query in self.queries)
        self.assertEqual(counts, {"keyword": 10, "paraphrase": 10, "multi": 10})

    def test_query_ids_are_unique(self) -> None:
        ids = [query["id"] for query in self.queries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_qrel_is_valid(self) -> None:
        document_ids = {document["id"] for document in self.documents}
        for query in self.queries:
            self.assertTrue(query["relevant"], query["id"])
            self.assertTrue(set(query["relevant"]) <= document_ids, query["id"])
            self.assertTrue(any(grade > 0 for grade in query["relevant"].values()), query["id"])
            self.assertTrue(all(grade in (1, 2) for grade in query["relevant"].values()), query["id"])

    def test_k_is_ten(self) -> None:
        self.assertEqual(self.gold["k"], 10)


if __name__ == "__main__":
    unittest.main()
