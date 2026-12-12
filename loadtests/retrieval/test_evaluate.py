from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import evaluate
import run
import score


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


class HarnessRequestTests(unittest.TestCase):
    def test_request_json_wraps_socket_timeout(self) -> None:
        with mock.patch.object(
            run.urllib.request, "urlopen", side_effect=TimeoutError("timed out")
        ):
            with self.assertRaises(run.HarnessError) as caught:
                run.request_json("GET", "http://example.invalid/x", None, {})
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)


class HarnessRankTests(unittest.TestCase):
    def test_retained_ranks_keep_ten_ranks_for_fixed_metrics(self) -> None:
        ranked = [f"doc{i}" for i in range(12)]
        self.assertEqual(run.retained_ranks(ranked, 5), ranked[:10])
        self.assertEqual(run.retained_ranks(ranked, 10), ranked[:10])
        self.assertEqual(run.retained_ranks(ranked, 12), ranked)


class HarnessReportTests(unittest.TestCase):
    def test_report_does_not_hardcode_an_embedding_model(self) -> None:
        row = {
            "hit@1": 1.0,
            "hit@3": 1.0,
            "hit@10": 1.0,
            "mrr@10": 1.0,
            "ndcg@10": 1.0,
            "p50_ms": 1.0,
            "p95_ms": 2.0,
        }
        results = {
            "run_at": "2026-12-13T00:00:00+00:00",
            "git_commit": "abc",
            "git_dirty": False,
            "corpus_sha256": "hash",
            "corpus": "test",
            "document_count": 1,
            "query_count": 0,
            "provider_label": "a configured provider",
            "api_url": "http://localhost",
            "limit": 10,
            "summary": {
                "overall": {mode: row for mode in evaluate.MODES},
                "by_type": {
                    mode: {kind: row for kind in ("keyword", "paraphrase", "multi")}
                    for mode in evaluate.MODES
                },
            },
            "results": [],
        }
        report = run.build_report(results, Path("docs/benchmarks/test.md"))
        self.assertNotIn("text-embedding-3-small", report)
        self.assertIn("Results depend on the embedding model", report)


class ScoreOutputTests(unittest.TestCase):
    def test_display_path_handles_paths_outside_the_repository(self) -> None:
        self.assertEqual(
            score.display_path(score.ROOT / "loadtests/retrieval/results.json"),
            "loadtests/retrieval/results.json",
        )
        self.assertEqual(score.display_path(Path("/tmp/rescored.json")), "/tmp/rescored.json")

    def test_out_path_updates_results_file_and_prints_external_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            gold = Path(directory) / "gold.json"
            results_in = Path(directory) / "results.json"
            out = Path(directory) / "rescored.json"
            gold.write_text((score.ROOT / "loadtests/retrieval/gold.json").read_text())
            results_in.write_text((score.ROOT / "loadtests/retrieval/results.json").read_text())
            argv = [
                "score",
                "--gold",
                str(gold),
                "--results",
                str(results_in),
                "--out",
                str(out),
            ]
            with mock.patch.object(sys, "argv", argv):
                self.assertEqual(score.main(), 0)
            self.assertEqual(json.loads(out.read_text())["results_file"], str(out))


if __name__ == "__main__":
    unittest.main()
