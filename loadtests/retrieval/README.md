# Retrieval quality harness

This harness measures document retrieval, not answer quality. It uploads a
fixed corpus, waits for every document to reach `INDEXED`, then runs each query
in `text`, `vector` and `hybrid` mode.

The first corpus is 20 real Stratum documents. The gold set has 30 queries:
10 keyword, 10 paraphrase and 10 multi-concept. Relevance is judged per
document, with grades 2 (direct answer) and 1 (useful context).

## What it measures

- `Hit@k`: a relevant document is in the top `k` unique documents.
- `MRR@10`: reciprocal rank of the first relevant document.
- `nDCG@10`: graded ranking quality.
- Client-side p50 and p95 latency for each search mode.

Search returns chunks. The harness requests up to 50 chunks and deduplicates
them to a document ranking before scoring. This avoids one long document
filling the top 10 with many chunks.

## Run against a fresh stack

Use a stack with no other documents. The runner deletes its own documents at
exit. If a run is interrupted before cleanup, remove the leftovers or use a
fresh stack, because extra documents become candidate results.

### Local, no cloud key

This path uses Ollama with `nomic-embed-text`. The proxy pads the 768-dimension
vectors to the 1536 dimensions that the schema requires. Zero padding does not
change cosine similarity.

```bash
# Terminal 1
ollama serve

# Terminal 2
ollama pull nomic-embed-text
python3 loadtests/retrieval/embedding_proxy.py
# The proxy binds all interfaces so Docker can reach it. Do not expose port
# 8099 outside your machine.

# Terminal 3
docker compose -p stratum-retrieval \
  -f infra/docker-compose.yml \
  -f loadtests/retrieval/compose.eval.yml \
  up -d --build
```

The isolated stack publishes the API on `http://127.0.0.1:18080`. Wait for
`/readyz`, then run:

```bash
API_URL=http://127.0.0.1:18080 \
RETRIEVAL_PROVIDER_LABEL="Ollama nomic-embed-text, 768 dims padded to 1536" \
python3 loadtests/retrieval/run.py
```

The runner writes:

- `loadtests/retrieval/results.json`: per-query rankings and metrics.
- `docs/benchmarks/<date>-retrieval-quality.md`: the report tables.

The runner deletes its uploaded documents at exit by default. Use
`--keep-documents` only when debugging. It refuses to overwrite an existing
result or report unless you pass `--force` or choose new paths.

`API_URL=http://127.0.0.1:18080 RETRIEVAL_PROVIDER_LABEL="Ollama nomic-embed-text" make retrieval-eval`
runs the same command. Add `RETRIEVAL_ARGS="--force"` only when you intend to
replace the saved baseline and report.

Tear down the isolated stack and the proxy when the run is complete:

```bash
docker compose -p stratum-retrieval \
  -f infra/docker-compose.yml \
  -f loadtests/retrieval/compose.eval.yml down -v
```

### OpenAI or another OpenAI-compatible provider

Start the stack with the provider settings. Do not put the key in a file that
will be committed.

```bash
export EVAL_EMBEDDING_PROVIDER=openai
export EVAL_EMBEDDING_BASE_URL=https://api.openai.com/v1
export EVAL_EMBEDDING_API_KEY=...
export EVAL_EMBEDDING_MODEL=text-embedding-3-small
docker compose -p stratum-retrieval \
  -f infra/docker-compose.yml \
  -f loadtests/retrieval/compose.eval.yml \
  up -d --build
```

The model must return 1536 dimensions. The API and worker use the same model.
For another OpenAI-compatible endpoint, set `EVAL_EMBEDDING_BASE_URL` and
`EVAL_EMBEDDING_MODEL`; the API key may be empty.

## Rescore after a label change

If only the gold labels change, do not re-embed the corpus. Recompute the
metrics from the saved rankings:

```bash
python3 loadtests/retrieval/score.py
```

This overwrites `results.json` and prints the new summary. Update the report's
tables and findings to match the new run, or rerun the harness for a fresh
report.

## Tests

```bash
make test-retrieval
```

This runs the metric tests and the gold-set integrity checks. `make check`
includes them.

## Add or change queries

Edit `loadtests/retrieval/gold.json`. Each query needs:

```json
{
  "id": "p01",
  "type": "paraphrase",
  "query": "How does the system keep a saved document and its event in sync?",
  "relevant": {"adr-outbox": 2, "readme": 1}
}
```

Rules:

- Document IDs must exist in `documents`.
- At least one relevant document must have grade 1 or 2.
- Use `keyword` for exact terms, `paraphrase` for natural language and `multi`
  for questions that need more than one document.
- Keep the corpus stable when you compare runs. Change the corpus name when you
  replace it.

## Limitations

- The corpus is Stratum's own documentation. It is reproducible, but it is not
  customer data.
- Document-level labels do not grade chunk boundaries or snippet quality.
- The local model is not OpenAI `text-embedding-3-small`. Results are specific
  to the model used in the run.
- One run on one machine is a baseline, not a statistical result.
- The harness measures retrieval, not extraction, answer quality or cost.
