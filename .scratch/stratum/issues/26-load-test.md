# 26: k6 spike

**What to build:** A 50-VU spike with unique keys, replay checks, thresholds and recorded results.

**Blocked by:** 25

**Status:** done-unverified

**Verification:** Ran on 2026-12-09 with k6 2.4.0 at 50 virtual users: 46,812 uploads and 46,812 replays; upload p95 358.5 ms, replay p95 1.03 ms, HTTP error rate 0.00%, and 187,248 of 187,248 checks passed. The 46,812-document queue drained in 22m47s to 0 pending, 0 failed and consumer lag 0. Numbers are in `docs/benchmarks/2026-12-09-k6-spike.md`. Release notes are parked with ticket 29, so the release-note paste is still open.

- [ ] The run records p95, error rate and lag drain; the numbers are pasted into the release notes. — run recorded; release-note paste pending.
- [x] `make check` is green.
