# 25: KEDA in kind

**What to build:** KEDA scales the worker on Redpanda lag from one to five pods and back.

**Blocked by:** 24

**Status:** done

**Verification:** Ran on 2026-12-15 from `main` at `53e78dd` on a fresh cluster with
`infra/kind/bootstrap.sh` (kind 0.33.0, KEDA 2.21.1, Docker Desktop, macOS arm64,
6 CPUs, 8 GiB). The bootstrap exited 0; kind created the topics with 5
partitions; the ScaledObject reported `Ready` and `Active`. The 50-VU k6 spike
ran 42,559 iterations with 0.00% failed requests, upload p95 382.14 ms, replay
p95 3.59 ms; all 42,559 documents ended `INDEXED`. Polling the deployment every
10 s showed scale-out: 1/1 ready at 00:30:01 UTC, 4 desired at 00:30:11, 5
desired with 4 ready at 00:30:32, 5/5 ready at 00:30:42. Peak consumer lag was
36,675 at 00:32:54. Lag reached 0 at 00:40:55 and the HPA scaled the worker back
to 1/1 ready at 00:45:41. The cluster was then deleted to free disk space.

- [x] `kubectl get pods -w` shows scale-out and scale-in during the load test.
- [x] `make check` is green.
