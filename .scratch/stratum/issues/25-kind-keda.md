# 25: KEDA in kind

**What to build:** KEDA scales the worker on Redpanda lag from one to five pods and back.

**Blocked by:** 24

**Status:** ready-for-agent

- [ ] `kubectl get pods -w` shows scale-out and scale-in during the load test.
- [ ] The acceptance test failed first, then passed; `make check` is green.
