# 09: Document read endpoint

**What to build:** GET /v1/documents/{id} returns tenant-scoped document state or 404.

**Blocked by:** 07

**Status:** ready-for-agent

- [ ] Tests cover the owner, a second tenant and a malformed ID.
- [ ] The acceptance test failed first, then passed; `make check` is green.
