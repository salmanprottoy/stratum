# 28: Service Bus adapters

**What to build:** A Go publisher and a Python consumer for Service Bus plus KEDA trigger auth, sharing the event contract.

**Blocked by:** 12, 27

**Status:** ready-for-agent

- [ ] The contract suite passes for both backends; no connection string is read.
- [ ] The acceptance test failed first, then passed; `make check` is green.
