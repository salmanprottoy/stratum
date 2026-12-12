"""Scoring helpers for the retrieval quality harness.

The harness judges relevance at document level. Search returns chunks, so the
caller must deduplicate chunk hits into a document ranking before it calls these
functions.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

MODES = ("text", "vector", "hybrid")


def dedupe_documents(chunk_hits: Iterable[dict[str, Any]]) -> list[str]:
    """Return document IDs in first-seen order, one per document."""
    seen: set[str] = set()
    ranked: list[str] = []
    for hit in chunk_hits:
        document_id = str(hit["document_id"])
        if document_id not in seen:
            seen.add(document_id)
            ranked.append(document_id)
    return ranked


def hit_at_k(ranked: list[str], relevant: dict[str, int], k: int = 10) -> float:
    """1.0 when any relevant document appears in the top k, else 0.0."""
    return 1.0 if any(doc in relevant and relevant[doc] > 0 for doc in ranked[:k]) else 0.0


def reciprocal_rank(ranked: list[str], relevant: dict[str, int], k: int = 10) -> float:
    """Reciprocal rank of the first relevant document in the top k."""
    for rank, doc in enumerate(ranked[:k], start=1):
        if relevant.get(doc, 0) > 0:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(ranked: list[str], relevant: dict[str, int], k: int = 10) -> float:
    """Graded nDCG with gain 2**grade - 1 and log2 rank discount."""
    dcg = 0.0
    for rank, doc in enumerate(ranked[:k], start=1):
        grade = relevant.get(doc, 0)
        if grade > 0:
            dcg += (2**grade - 1) / math.log2(rank + 1)
    ideal_grades = sorted((g for g in relevant.values() if g > 0), reverse=True)[:k]
    idcg = sum((2**grade - 1) / math.log2(rank + 1) for rank, grade in enumerate(ideal_grades, start=1))
    return dcg / idcg if idcg else 0.0


def score_query(ranked: list[str], relevant: dict[str, int], k: int = 10) -> dict[str, float]:
    return {
        "hit@1": hit_at_k(ranked, relevant, 1),
        "hit@3": hit_at_k(ranked, relevant, 3),
        "hit@10": hit_at_k(ranked, relevant, 10),
        "mrr@10": reciprocal_rank(ranked, relevant, 10),
        "ndcg@10": ndcg_at_k(ranked, relevant, 10),
    }


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile. Returns 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def summarize(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-query rows into overall and per-type tables."""
    rows = list(rows)
    summary: dict[str, Any] = {"overall": {}, "by_type": {}}
    for mode in MODES:
        mode_rows = [row for row in rows if row["mode"] == mode]
        summary["overall"][mode] = _aggregate(mode_rows)
        summary["by_type"][mode] = {
            query_type: _aggregate([row for row in mode_rows if row["type"] == query_type])
            for query_type in ("keyword", "paraphrase", "multi")
        }
    return summary


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {"count": 0}
    result: dict[str, Any] = {"count": count}
    for metric in ("hit@1", "hit@3", "hit@10", "mrr@10", "ndcg@10"):
        result[metric] = sum(row["metrics"][metric] for row in rows) / count
    latencies = [row["latency_ms"] for row in rows]
    result["p50_ms"] = round(percentile(latencies, 0.50), 1)
    result["p95_ms"] = round(percentile(latencies, 0.95), 1)
    return result
