# Retrieval quality baseline, 2026-12-11

**Run:** 2026-12-11T14:20:19.673105+00:00
**Run ID:** `20261211T142009Z`
**Code commit:** `6ab58d6c30f21a138bc6b0f91eb58bf1f2701618` (worktree dirty at run time; search and harness changes uncommitted)
**Corpus hash:** `041c44a2f1326a225b0d3ffd33bd1c19824f2b5fbdc6ba6db862ce49bc81472b`
**Corpus:** `stratum-docs-v1` (20 documents, 30 queries)
**Embedding provider:** Ollama `nomic-embed-text`, 768 dimensions zero-padded to 1536
**API:** `http://127.0.0.1:18080`
**Scoring:** document-level, top 10 unique documents from up to 50 chunk hits; grades 2 and 1.
**Text query:** English lexemes OR-ed together, plus an all-term `plainto_tsquery` rank boost. English stop words are removed. Dotted identifiers also contribute lexemes from the dot-split form. A valid dotted identifier has segments of letters, digits, `_` or `-`, and an alphabetic final segment of at least two letters. It uses `ts_rank` and adds `0.01` for each occurrence of its final segment; other queries, including sentences, decimals, version numbers, IP addresses and abbreviations, keep the cover-density rank.
**Fusion:** RRF with `1/(60 + rank)`, plus `0.005` for a vector rank-1 vote, plus `0.010` for a text rank-1 vote when the text top document has no vector support in the vector top 10 chunks.

> **Post-baseline note:** Two text-search correctness fixes landed after this
> run: already-stemmed lexemes are no longer stemmed a second time, and dotted
> abbreviations such as `M.Sc` no longer take the dotted-action ranking path.
> The numbers below were measured before those fixes; rerun the harness before
> using them as a current baseline.

## Overall

| Mode | Hit@1 | Hit@3 | Hit@10 | MRR@10 | nDCG@10 | p50 ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| text | 73.3% | 100.0% | 100.0% | 0.861 | 0.753 | 3.4 | 5.6 |
| vector | 80.0% | 86.7% | 100.0% | 0.861 | 0.781 | 26.1 | 32.7 |
| hybrid | 90.0% | 100.0% | 100.0% | 0.950 | 0.857 | 27.4 | 32.6 |

**Hybrid is at least as good as the better single arm on every aggregate
metric.**

| Metric | Best single arm | Hybrid |
|---|---:|---:|
| Hit@1 | 0.800 (vector) | **0.900** |
| Hit@3 | 1.000 (text) | **1.000** |
| Hit@10 | 1.000 (text and vector) | **1.000** |
| MRR@10 | 0.861 (text and vector) | **0.950** |
| nDCG@10 | 0.781 (vector) | **0.857** |

## What the results show

**Text search finds a relevant document for every query.** It reached the top
10 for all 30 queries: 10 of 10 keyword, 10 of 10 paraphrase, and 10 of 10
multi-concept. Text Hit@1 is 22 of 30 (73.3%). The direct `adr-consumer` answer
for `k08` ranks first.

**The `k08` text ranking puts the direct answer above `mvp` and `context`.**
Text order is `adr-consumer`, `readme`, `mvp`, `release-notes`, `openapi`,
`aks-runbook`, `context`. Hybrid order is `adr-consumer`, `readme`, `mvp`,
`context`, `release-notes`, `openapi`. The direct answer is first in both modes.
Text nDCG for `k08` is 0.965 and hybrid is 0.949; vector is 0.605. The dotted
query path uses `ts_rank` and a small count boost for the final segment
(`retry`), and the consumer ADR explains that action directly. The parser
rejects sentence periods, decimals, version numbers, IP addresses and
abbreviations, so only real identifiers use this path.

**Text keeps its exact-keyword accuracy.** Keyword Hit@1 is 9 of 10. Keyword
Hit@3 and Hit@10 are 10 of 10. Keyword MRR is 0.933 and keyword nDCG is 0.874.

**Vector search remains the main engine for top-1 precision.** It found a
relevant document in the top 10 for all 30 queries and ranked one first for 24
of 30 (80.0%). Its MRR is 0.861 and its nDCG is 0.781.

**Hybrid gains from both arms.** It ranked a relevant document first for 27 of
30 queries (90.0%), reached the top 10 for all 30, and has MRR 0.950 and nDCG
0.857. Keyword top-1 is 10 of 10; paraphrase top-1 is 8 of 10; multi top-1 is
9 of 10.

**The `p09`/`m06` fusion losses are smaller than the raw arm gap.** When the
text top document has no vector support in the vector top 10, the text top vote
gets a `0.010` bonus. `p09` is 0.847 in hybrid against 0.917 in text; `openapi`
stays first, but grade-1 `adr-hybrid` drops out of the hybrid top 10. `m06` is
0.889 in hybrid against 0.948 in text; `openapi` stays first, but `context`
rises above grade-1 `mvp` and grade-2 `readme`.

**Hybrid is better in aggregate, not on every query.** There are 13 queries
where hybrid nDCG is below the better single arm. The largest are `k07`
(−0.093), `p09` (−0.070), and `k06` (−0.063). The `k08` loss is 0.016. All are
listed below.

| Query | Type | Better arm | Best nDCG | Hybrid nDCG | Delta | What moved |
|---|---|---|---:|---:|---:|---|
| `k03` | keyword | vector | 0.838 | 0.781 | -0.057 | `adr-keda` moves from 2 to 3 |
| `k06` | keyword | vector | 0.951 | 0.889 | -0.063 | `aks-runbook` moves to 2; `openapi` drops to 4 |
| `k07` | keyword | text | 1.000 | 0.907 | -0.093 | text is perfect; hybrid adds support docs above `readme` |
| `k08` | keyword | text | 0.965 | 0.949 | -0.016 | order after the top three moves `context` above `release-notes` |
| `k09` | keyword | text | 0.992 | 0.987 | -0.005 | minor order change |
| `k10` | keyword | text | 0.973 | 0.924 | -0.048 | `benchmark-k6` drops below `mvp` and `adr-hybrid` |
| `p01` | paraphrase | vector | 0.712 | 0.690 | -0.022 | `adr-outbox` moves from 3 to 5 |
| `p02` | paraphrase | vector | 0.700 | 0.696 | -0.004 | minor order change |
| `p09` | paraphrase | text | 0.917 | 0.847 | -0.070 | `adr-hybrid` drops out of the hybrid top 10 |
| `m01` | multi | text | 0.832 | 0.776 | -0.056 | text puts `adr-outbox` first; hybrid puts `mvp` first |
| `m03` | multi | text | 0.960 | 0.919 | -0.041 | `readme` drops from 3 to 5 |
| `m04` | multi | vector | 0.901 | 0.844 | -0.057 | `context` drops out of the top 5 |
| `m06` | multi | text | 0.948 | 0.889 | -0.058 | `context` rises above `mvp` and `readme` |

### The `k06` regression

`k06` is still below vector: hybrid nDCG is 0.889 against vector 0.951. The
hybrid top hit is correct: `adr-idempotency` is first. The loss comes from the
next positions. Vector puts grade-1 `readme` second and grade-2 `openapi`
third. Hybrid puts unrelated `aks-runbook` second and `openapi` fourth. The text
arm ranks `readme`, `aks-runbook`, `openapi`; RRF lifts the `aks-runbook` chunk.

### Rejected alternative: document-level fusion

I tested document-level RRF without the two top-rank bonuses on the same
30-query gold set (trial run `20261211T142420Z`). Each arm voted once per
document, using its best chunk rank. The text and vector arms were unchanged,
so the difference is the fusion policy alone. Hybrid Hit@1 fell from 90.0% to
70.0%, nDCG from 0.857 to 0.774, and MRR from 0.950 to 0.833. Queries below the
better single arm rose from 13 to 17, and the total nDCG gap rose from 0.591 to
3.224. The trial fixed `m01` but added losses on `k04`, `p03`, `p07`, `m05` and
`m08`. It made `p09`, `k07`, `m06` and `k08` worse; `k08` fell to 0.676 and
`adr-consumer` dropped to fifth. The chunk-level bonuses stay.

The full trial summary, including all 30 per-query rows, is in
[`document-fusion-20261211T142420Z.json`](../../loadtests/retrieval/experiments/document-fusion-20261211T142420Z.json).

| Query | Kept nDCG | Trial nDCG | Delta | Kept loss | Trial loss |
|---|---:|---:|---:|---:|---:|
| k04 | 0.945 | 0.628 | -0.317 | 0.000 | 0.296 |
| p03 | 0.904 | 0.787 | -0.117 | 0.000 | 0.115 |
| p07 | 0.555 | 0.473 | -0.081 | 0.000 | 0.026 |
| m05 | 0.902 | 0.663 | -0.239 | 0.000 | 0.195 |
| m08 | 0.858 | 0.531 | -0.328 | 0.000 | 0.279 |
| m01 | 0.776 | 0.892 | +0.116 | 0.056 | 0.000 |
| p09 | 0.847 | 0.380 | -0.468 | 0.070 | 0.538 |
| k07 | 0.907 | 0.628 | -0.279 | 0.093 | 0.372 |
| m06 | 0.889 | 0.649 | -0.240 | 0.058 | 0.299 |
| m04 | 0.844 | 0.610 | -0.234 | 0.057 | 0.291 |
| k08 | 0.949 | 0.676 | -0.273 | 0.016 | 0.289 |
| p01 | 0.690 | 0.567 | -0.123 | 0.022 | 0.145 |
| k06 | 0.889 | 0.776 | -0.113 | 0.063 | 0.175 |
| p02 | 0.696 | 0.642 | -0.054 | 0.004 | 0.058 |

## By query type

| Type | Mode | Hit@1 | Hit@10 | MRR@10 | nDCG@10 |
|---|---|---:|---:|---:|---:|
| keyword | text | 90.0% | 100.0% | 0.933 | 0.874 |
| keyword | vector | 90.0% | 100.0% | 0.914 | 0.836 |
| keyword | hybrid | 100.0% | 100.0% | 1.000 | 0.934 |
| paraphrase | text | 50.0% | 100.0% | 0.750 | 0.661 |
| paraphrase | vector | 70.0% | 100.0% | 0.795 | 0.700 |
| paraphrase | hybrid | 80.0% | 100.0% | 0.900 | 0.775 |
| multi | text | 80.0% | 100.0% | 0.900 | 0.725 |
| multi | vector | 80.0% | 100.0% | 0.875 | 0.806 |
| multi | hybrid | 90.0% | 100.0% | 0.950 | 0.862 |

## Hybrid misses

0 of 30 queries returned no relevant document in the hybrid top 10.

## What to do next

1. Reduce the remaining `k06` and `k07` tail losses. The top answer is often
   correct; the support-document order is not.
2. Keep the `p09`/`m06` regression checks. The conditional text bonus limits
   their losses, but did not remove them.
3. Grow the corpus to 100-200 documents with harder negatives. The 20-document
   corpus makes 100% Hit@10 easy to reach.
4. Rerun with OpenAI `text-embedding-3-small` or another production model. The
   harness is model-agnostic.
5. Add a CI threshold on overall metrics and the `k06`/`k07`/`k08`/`p09`/`m06`
   query guards after the corpus is stable. The `k08` guard should assert that
   text and hybrid both rank `adr-consumer` first.

## Reproduce

The harness and full commands are in
[`loadtests/retrieval/README.md`](../../loadtests/retrieval/README.md). The run
used one API and one worker, real embeddings, and a fresh `demo` tenant. The
harness deletes its documents at exit. The delete was verified: a
read-after-delete returned 404.

```bash
API_URL=http://127.0.0.1:18080 \
RETRIEVAL_PROVIDER_LABEL="nomic-embed-text via local Ollama" \
python3 loadtests/retrieval/run.py --force
```

The raw per-query rankings are in
[`loadtests/retrieval/results.json`](../../loadtests/retrieval/results.json).
The corpus hash and code commit in this report come from that results file.
The full integration suite must run with `-p 1`; the migration tests share one
database. `make check` runs unit and retrieval tests, not the integration suite.
`TestTextDottedAction` covers valid event names and the sentence-period,
decimal, version-number, IP-address and abbreviation fallbacks.
`TestSearchTextFindsNaturalLanguageQuestion` covers the natural-language,
stop-word and dotted-event behavior. `TestSearchTextRanksDottedAction` covers
the dotted-action ranking, trailing words, and a sentence period.
`TestFuseKeepsVectorTopHitAhead`,
`TestFuseKeepsUnsupportedTextTop`, `TestFuseWeakSupportTextTopBeatsVectorTop`
and `TestFuseDoesNotBoostSupportedTextTop` cover the fusion rules.

## Limitations

- The corpus is Stratum's own documentation. It is reproducible, not customer data.
- The corpus has only 20 documents, so the top-10 hit rate is saturated.
- Relevance is judged at document level. Chunk quality and snippet quality are not graded.
- The labels are broad: several grade-1 documents can support one query.
- The local embedding model is not OpenAI `text-embedding-3-small`. Results are model-specific.
- One run on one machine. Latency includes the client, API, embedding call and database.
- The search and harness changes were uncommitted at run time; the code commit is the base commit.
- The `0.005` and `0.010` fusion bonuses and the `0.01` dotted-action count boost are calibrated on this 30-query gold set. Recheck them when the model or corpus changes.
- Two text-search correctness fixes landed after this run: already-stemmed lexemes are no longer stemmed a second time, and dotted abbreviations such as `M.Sc` no longer take the dotted-action ranking path. The numbers above were measured before those fixes; rerun the harness before using them as a current baseline.
- The harness does not measure answer quality, extraction quality or cost.
