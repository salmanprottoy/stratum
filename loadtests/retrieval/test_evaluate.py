from __future__ import annotations

import unittest

import evaluate


class DedupeTests(unittest.TestCase):
    def test_keeps_first_seen_order(self) -> None:
        hits = [
            {"document_id": "a"},
            {"document_id": "b"},
            {"document_id": "a"},
            {"document_id": "c"},
        ]
        self.assertEqual(evaluate.dedupe_documents(hits), ["a", "b", "c"])


class MetricTests(unittest.TestCase):
    def test_hit_at_k(self) -> None:
        self.assertEqual(evaluate.hit_at_k(["x", "a"], {"a": 1}, 2), 1.0)
        self.assertEqual(evaluate.hit_at_k(["x", "a"], {"a": 1}, 1), 0.0)

    def test_reciprocal_rank(self) -> None:
        self.assertEqual(evaluate.reciprocal_rank(["x", "a"], {"a": 1}), 0.5)
        self.assertEqual(evaluate.reciprocal_rank(["x"], {"a": 1}), 0.0)

    def test_ndcg_prefers_higher_grade(self) -> None:
        relevant = {"high": 2, "low": 1}
        high_first = evaluate.ndcg_at_k(["high", "low"], relevant)
        low_first = evaluate.ndcg_at_k(["low", "high"], relevant)
        self.assertEqual(high_first, 1.0)
        self.assertLess(low_first, high_first)

    def test_ndcg_ignores_unjudged_documents(self) -> None:
        self.assertAlmostEqual(evaluate.ndcg_at_k(["x", "a"], {"a": 1}), 1.0 / 1.5849625007211563)


class SummaryTests(unittest.TestCase):
    def test_groups_by_mode_and_type(self) -> None:
        rows = [
            {
                "mode": "text",
                "type": "keyword",
                "latency_ms": 10.0,
                "metrics": {"hit@1": 1.0, "hit@3": 1.0, "hit@10": 1.0, "mrr@10": 1.0, "ndcg@10": 1.0},
            },
            {
                "mode": "vector",
                "type": "paraphrase",
                "latency_ms": 20.0,
                "metrics": {"hit@1": 0.0, "hit@3": 1.0, "hit@10": 1.0, "mrr@10": 0.5, "ndcg@10": 0.5},
            },
        ]
        summary = evaluate.summarize(rows)
        self.assertEqual(summary["overall"]["text"]["count"], 1)
        self.assertEqual(summary["overall"]["vector"]["hit@1"], 0.0)
        self.assertEqual(summary["by_type"]["text"]["keyword"]["hit@10"], 1.0)
        self.assertEqual(summary["by_type"]["text"]["paraphrase"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
