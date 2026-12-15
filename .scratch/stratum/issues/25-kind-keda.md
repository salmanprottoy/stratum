# 25: KEDA in kind

**What to build:** KEDA scales the worker on Redpanda lag from one to five pods and back.

**Blocked by:** 24

**Status:** done-unverified

**Verification:** Ran on 2026-12-15 with kind 0.33.0, KEDA 2.21.1 and Docker Desktop
on macOS arm64, from `main` at `12926e3`. The chart fixes and the kind manifest
changes in PR 13 were applied by hand: `helm upgrade` installed the chart, a
broker restart advertised the namespaced FQDN, and `rpk topic add-partitions`
raised the existing document topic to six partitions. A fresh
`infra/kind/bootstrap.sh` run was not repeated after the fixes. The 50-VU k6
spike ran 46,301 iterations with 0.00% failed requests. `kubectl` showed the
worker scale from 1 to 5 ready pods at 23:54 UTC while the lag was above the
threshold, and the queue drained from 42,053 to 20,746 messages with five
workers. Scale-in back to one pod was not observed: the run was stopped and the
cluster was deleted to free 5 GiB of disk space on this laptop.

- [ ] `kubectl get pods -w` shows scale-out and scale-in during the load test. — scale-out seen (1 to 5); scale-in not observed.
- [x] `make check` is green.
