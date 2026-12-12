#!/usr/bin/env python3
"""Run the Stratum retrieval quality harness against a live stack.

The stack must use a real embedding provider for both the API and the worker.
The script uploads the gold corpus, waits for every document to reach INDEXED,
then runs every query in text, vector and hybrid mode.
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import evaluate

ROOT = Path(__file__).resolve().parents[2]
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")
DEFAULT_GOLD = Path("loadtests/retrieval/gold.json")
DEFAULT_OUT = Path("loadtests/retrieval/results.json")
DEFAULT_REPORT = Path(f"docs/benchmarks/{TODAY}-retrieval-quality.md")


class HarnessError(RuntimeError):
    pass


def request_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float = 60.0,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise HarnessError(f"{method} {url} returned {exc.code}: {raw}") from exc
    except TimeoutError as exc:
        raise HarnessError(f"{method} {url} timed out") from exc
    except urllib.error.URLError as exc:
        raise HarnessError(f"{method} {url} failed: {exc.reason}") from exc


def upload_document(
    api_url: str, api_key: str, document: dict[str, Any], run_id: str
) -> str:
    path = ROOT / document["path"]
    if not path.is_file():
        raise HarnessError(f"corpus file is missing: {document['path']}")
    content = path.read_bytes()
    boundary = f"----stratum-eval-{uuid.uuid4().hex}"
    filename = path.name
    content_type = document["content_type"]
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        f"{api_url}/v1/documents",
        data=head + content + tail,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-API-Key": api_key,
            "Idempotency-Key": f"retrieval-{run_id}-{document['id']}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            status = response.status
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise HarnessError(f"upload {document['id']} returned {exc.code}: {raw}") from exc
    except urllib.error.URLError as exc:
        raise HarnessError(f"upload {document['id']} failed: {exc.reason}") from exc
    if status not in (200, 202):
        raise HarnessError(f"upload {document['id']} returned {status}: {body}")
    return str(body["document_id"])


def wait_for_indexed(
    api_url: str,
    api_key: str,
    document_ids: dict[str, str],
    timeout_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    pending = set(document_ids)
    last_report = 0.0
    while pending:
        for corpus_id in list(pending):
            status, body = request_json(
                "GET",
                f"{api_url}/v1/documents/{document_ids[corpus_id]}",
                None,
                {"X-API-Key": api_key},
            )
            if status != 200:
                raise HarnessError(f"status {corpus_id} returned {status}: {body}")
            state = body.get("status")
            if state == "INDEXED":
                pending.discard(corpus_id)
            elif state == "FAILED":
                raise HarnessError(
                    f"document {corpus_id} FAILED with {body.get('error_code', 'unknown')}"
                )
        now = time.monotonic()
        if now - last_report >= 5:
            print(f"   indexed {len(document_ids) - len(pending)}/{len(document_ids)}")
            last_report = now
        if pending and now >= deadline:
            missing = ", ".join(sorted(pending))
            raise HarnessError(f"timed out waiting for INDEXED: {missing}")
        if pending:
            time.sleep(2)
    print(f"   indexed {len(document_ids)}/{len(document_ids)}")


def search(
    api_url: str, api_key: str, query: str, mode: str, limit: int
) -> tuple[list[dict[str, Any]], float]:
    started = time.perf_counter()
    status, body = request_json(
        "POST",
        f"{api_url}/v1/search",
        {"query": query, "limit": limit, "mode": mode},
        {"X-API-Key": api_key, "Content-Type": "application/json"},
        timeout=120,
    )
    latency_ms = (time.perf_counter() - started) * 1000
    if status != 200:
        raise HarnessError(f"search returned {status}: {body}")
    return list(body.get("results", [])), latency_ms


def corpus_fingerprint(documents: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for document in sorted(documents, key=lambda item: item["id"]):
        digest.update(document["id"].encode("utf-8"))
        digest.update(b"\0")
        digest.update((ROOT / document["path"]).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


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


def delete_documents(api_url: str, api_key: str, document_ids: dict[str, str]) -> None:
    if not document_ids:
        return
    print("5. delete corpus")
    for corpus_id, document_id in document_ids.items():
        try:
            status, _ = request_json(
                "DELETE",
                f"{api_url}/v1/documents/{document_id}",
                None,
                {"X-API-Key": api_key},
                timeout=30,
            )
            if status not in (204, 404):
                print(f"   warning: delete {corpus_id} returned {status}")
        except HarnessError as exc:
            print(f"   warning: delete {corpus_id} failed: {exc}")


def build_report(results: dict[str, Any], report_path: Path) -> str:
    summary = results["summary"]
    overall = summary["overall"]
    by_type = summary["by_type"]
    results_rel = results.get("results_file", "loadtests/retrieval/results.json")
    results_path = ROOT / results_rel
    results_link = Path(os.path.relpath(results_path, report_path.parent)).as_posix()
    dirty = " (harness worktree dirty)" if results.get("git_dirty") else ""
    lines = [
        f"# Retrieval quality baseline, {results['run_at'][:10]}",
        "",
        f"**Run:** {results['run_at']}",
        f"**Code commit:** `{results.get('git_commit', 'unknown')}`{dirty}",
        f"**Corpus hash:** `{results.get('corpus_sha256', 'unknown')}`",
        f"**Corpus:** `{results['corpus']}` ({results['document_count']} documents, "
        f"{results['query_count']} queries)",
        f"**Embedding provider:** {results['provider_label']}",
        f"**API:** `{results['api_url']}`",
        f"**Scoring:** document-level, top 10 unique documents from up to {results['limit']} chunk hits; "
        "grades 2 and 1.",
        "",
        "## Overall",
        "",
        "| Mode | Hit@1 | Hit@3 | Hit@10 | MRR@10 | nDCG@10 | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode in evaluate.MODES:
        row = overall[mode]
        lines.append(
            f"| {mode} | {row['hit@1']:.1%} | {row['hit@3']:.1%} | {row['hit@10']:.1%} "
            f"| {row['mrr@10']:.3f} | {row['ndcg@10']:.3f} | {row['p50_ms']:.1f} | {row['p95_ms']:.1f} |"
        )
    lines += [
        "",
        "## By query type",
        "",
        "| Type | Mode | Hit@10 | MRR@10 | nDCG@10 |",
        "|---|---|---:|---:|---:|",
    ]
    for query_type in ("keyword", "paraphrase", "multi"):
        for mode in evaluate.MODES:
            row = by_type[mode][query_type]
            lines.append(
                f"| {query_type} | {mode} | {row.get('hit@10', 0.0):.1%} | {row.get('mrr@10', 0.0):.3f} | {row.get('ndcg@10', 0.0):.3f} |"
            )
    misses = [
        row
        for row in results["results"]
        if row["mode"] == "hybrid" and row["metrics"]["hit@10"] == 0
    ]
    lines += [
        "",
        "## Hybrid misses",
        "",
        f"{len(misses)} of {results['query_count']} queries returned no relevant document "
        "in the hybrid top 10.",
        "",
    ]
    for row in misses:
        lines.append(f"- `{row['query_id']}` ({row['type']}): {row['query']}")
    lines += [
        "",
        "## Limitations",
        "",
        "- The corpus is Stratum's own documentation. It is a reproducible technical corpus, not customer data.",
        "- Relevance is judged at document level. Chunk quality is not graded.",
        "- Results depend on the embedding model selected for this run; see the provider label above.",
        "- One run on one machine. Latency includes the client, API, embedding call and database.",
        "- The harness does not measure answer quality, extraction quality or cost.",
        "",
    ]
    return "\n".join(lines)


def retained_ranks(ranked: list[str], k: int) -> list[str]:
    """Keep every rank the fixed @10 metrics can score, even for a smaller k."""
    return ranked[: max(k, 10)]


def relative_path(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=os.getenv("API_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--api-key", default=os.getenv("API_KEY", "dev-key-stratum"))
    parser.add_argument("--gold", default=str(DEFAULT_GOLD))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--force", action="store_true", help="Overwrite existing result and report files.")
    parser.add_argument("--keep-documents", action="store_true", help="Do not delete the uploaded corpus at exit.")
    parser.add_argument(
        "--provider-label",
        default=os.getenv("RETRIEVAL_PROVIDER_LABEL", "not specified"),
        help="Human-readable embedding model label for the report.",
    )
    parser.add_argument("--limit", type=int, default=50, help="Chunk hits requested per query (max 50).")
    parser.add_argument("--timeout", type=float, default=600.0, help="Seconds to wait for indexing.")
    parser.add_argument("--run-id", default=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    args = parser.parse_args()

    if not 10 <= args.limit <= 50:
        raise SystemExit("--limit must be between 10 and 50")

    gold_path = ROOT / args.gold
    if not gold_path.is_file():
        raise SystemExit(f"gold file not found: {gold_path}")
    gold = json.loads(gold_path.read_text())
    documents = gold["documents"]
    queries = gold["queries"]
    k = int(gold.get("k", 10))
    doc_ids = {document["id"] for document in documents}
    if len(doc_ids) != len(documents):
        raise SystemExit("gold document IDs must be unique")
    if len({query["id"] for query in queries}) != len(queries):
        raise SystemExit("gold query IDs must be unique")
    for query in queries:
        unknown = set(query["relevant"]) - doc_ids
        if unknown:
            raise SystemExit(f"{query['id']} refers to unknown documents: {sorted(unknown)}")
        if not any(grade > 0 for grade in query["relevant"].values()):
            raise SystemExit(f"{query['id']} has no relevant document")

    api_url = args.api_url.rstrip("/")
    out_path = ROOT / args.out
    report_path = ROOT / args.report
    if not args.force:
        existing = [relative_path(path) for path in (out_path, report_path) if path.exists()]
        if existing:
            raise SystemExit(
                "refusing to overwrite existing files: "
                + ", ".join(existing)
                + "; use --force or choose new --out/--report paths"
            )
    print(f"API {api_url}; corpus {len(documents)} documents; {len(queries)} queries")
    status, _ = request_json("GET", f"{api_url}/readyz", None, {}, timeout=15)
    if status != 200:
        raise SystemExit(f"API is not ready: {status}")

    run_id = args.run_id
    print("1. upload corpus")
    document_ids: dict[str, str] = {}
    if not args.keep_documents:
        atexit.register(delete_documents, api_url, args.api_key, document_ids)
    for document in documents:
        document_ids[document["id"]] = upload_document(api_url, args.api_key, document, run_id)
    print(f"   uploaded {len(document_ids)} documents")

    print("2. wait for INDEXED")
    wait_for_indexed(api_url, args.api_key, document_ids, args.timeout)

    reverse = {value: key for key, value in document_ids.items()}
    print("3. run queries")
    rows: list[dict[str, Any]] = []
    for index, query in enumerate(queries, start=1):
        for mode in evaluate.MODES:
            hits, latency_ms = search(api_url, args.api_key, query["query"], mode, args.limit)
            ranked = evaluate.dedupe_documents(
                [{"document_id": reverse.get(str(hit["document_id"]), str(hit["document_id"]))} for hit in hits]
            )
            metrics = evaluate.score_query(ranked, query["relevant"], k)
            rows.append(
                {
                    "query_id": query["id"],
                    "type": query["type"],
                    "query": query["query"],
                    "mode": mode,
                    "latency_ms": round(latency_ms, 1),
                    "chunks_returned": len(hits),
                    "ranked_documents": retained_ranks(ranked, k),
                    "metrics": metrics,
                }
            )
        if index % 5 == 0:
            print(f"   {index}/{len(queries)} queries")

    git_commit, git_dirty = git_state()
    results_rel = relative_path(out_path)
    results = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "api_url": api_url,
        "corpus": gold["name"],
        "provider_label": args.provider_label,
        "document_count": len(documents),
        "query_count": len(queries),
        "limit": args.limit,
        "k": k,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "corpus_sha256": corpus_fingerprint(documents),
        "results_file": results_rel,
        "document_ids": document_ids,
        "summary": evaluate.summarize(rows),
        "results": rows,
    }
    write_json(out_path, results)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(build_report(results, report_path) + "\n")
    print(f"4. wrote {relative_path(out_path)}")
    print(f"   wrote {relative_path(report_path)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HarnessError as exc:
        print(f"retrieval harness failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
