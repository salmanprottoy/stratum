# 07: Upload endpoint

**What to build:** POST /v1/documents streams to blob storage and commits the document plus its outbox event in one transaction, returning 202.

**Blocked by:** 06

**Status:** ready-for-agent

- [ ] An integration test asserts one document row, one outbox row and one blob.
- [ ] The acceptance test failed first, then passed; `make check` is green.
