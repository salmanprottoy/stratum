# 28: Service Bus adapters

**What to build:** A Go publisher and a Python consumer for Service Bus plus KEDA trigger auth, sharing the event contract.

**Blocked by:** 12, 27

**Status:** done-unverified

**Verification:** The Go publisher, Python consumer and KEDA trigger auth are on `main`. The contract test is backend-agnostic; only Kafka was exercised live. No Service Bus namespace was used.

- [ ] The contract suite passes for both backends; no connection string is read. — not run: no Service Bus namespace.
- [x] `make check` is green.
