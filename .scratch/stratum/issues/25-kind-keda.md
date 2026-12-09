# 25: KEDA in kind

**What to build:** KEDA scales the worker on Redpanda lag from one to five pods and back.

**Blocked by:** 24

**Status:** done-unverified

**Verification:** The chart, ScaledObject, kind manifests and bootstrap script are on `main`. kind is not installed, so scale-out and scale-in were not observed.

- [ ] `kubectl get pods -w` shows scale-out and scale-in during the load test. — not run: kind is not installed.
- [x] `make check` is green.
