#!/usr/bin/env python3
"""Rescore saved rankings after a gold-label change.

Use this when relevance labels change but the search run is still valid. It
reads the per-query ranked documents, recomputes metrics with the current gold
file, and updates the summary. It costs no embedding calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import evaluate

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLD = Path("loadtests/retrieval/gold.json")
DEFAULT_RESULTS = Path("loadtests/retrieval/results.json")


def corpus_fingerprint(documents: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for document in sorted(documents, key=lambda item: item["id"]):
        digest.update(document["id"].encode("utf-8"))
        digest.update(b"\0")
        digest.update((ROOT / document["path"]).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def display_path(path: Path) -> str:
    """Show a path relative to the repository when possible, else as given."""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def git_state() -> tuple[str, bool]:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
            ).strip()
        )
        return commit, dirty
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", default=str(DEFAULT_GOLD))
    parser.add_argument("--results", default=str(DEFAULT_RESULTS))
    parser.add_argument("--out", default="", help="Output path. Defaults to the input results file.")
    args = parser.parse_args()

    gold_path = ROOT / args.gold
    results_path = ROOT / args.results
    out_path = ROOT / (args.out or args.results)
    gold = json.loads(gold_path.read_text())
    results = json.loads(results_path.read_text())
    queries = {query["id"]: query for query in gold["queries"]}
    documents = gold["documents"]
    k = int(gold.get("k", 10))

    seen: set[tuple[str, str]] = set()
    for row in results["results"]:
        query_id = row["query_id"]
        if query_id not in queries:
            raise SystemExit(f"result refers to unknown query {query_id}")
        key = (query_id, row["mode"])
        if key in seen:
            raise SystemExit(f"duplicate query/mode row for {query_id}/{row['mode']}")
        seen.add(key)
        unknown = set(row["ranked_documents"]) - {document["id"] for document in documents}
        if unknown:
            raise SystemExit(f"{query_id} has unknown ranked documents: {sorted(unknown)}")
        row["metrics"] = evaluate.score_query(
            row["ranked_documents"], queries[query_id]["relevant"], k
        )

    for query in queries.values():
        for mode in evaluate.MODES:
            if (query["id"], mode) not in seen:
                raise SystemExit(f"missing result row for {query['id']}/{mode}")

    results["k"] = k
    results["summary"] = evaluate.summarize(results["results"])
    results["rescored_at"] = datetime.now(timezone.utc).isoformat()
    results.setdefault("git_commit", git_state()[0])
    results.setdefault("git_dirty", git_state()[1])
    results.setdefault("corpus_sha256", corpus_fingerprint(documents))
    results["results_file"] = display_path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2) + "\n")

    print(f"rescored {len(results['results'])} rows from {display_path(results_path)}")
    print(f"wrote {display_path(out_path)}")
    for mode in evaluate.MODES:
        row = results["summary"]["overall"][mode]
        print(
            f"{mode:6} hit@10={row['hit@10']:.1%} mrr@10={row['mrr@10']:.3f} "
            f"ndcg@10={row['ndcg@10']:.3f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
