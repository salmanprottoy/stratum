# 18: Poison path

**What to build:** After three attempts a failing document gets FAILED, a stable error code and a DLQ message.

**Blocked by:** 12, 17

**Status:** ready-for-agent

- [ ] Tests drive attempt three and assert FAILED plus the DLQ record.
- [ ] The acceptance test failed first, then passed; `make check` is green.
