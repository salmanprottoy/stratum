# 16: LLM and embedding providers

**What to build:** Provider adapters with retries and a circuit breaker, plus a deterministic fake used by tests and local runs.

**Blocked by:** 13

**Status:** ready-for-agent

- [ ] Tests cover valid output, invalid JSON, HTTP failure and an open circuit.
- [ ] The acceptance test failed first, then passed; `make check` is green.
