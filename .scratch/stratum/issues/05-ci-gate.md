# 05: CI gate

**What to build:** `make check` runs go vet, `go test -race`, pytest and the contract tests; GitHub Actions runs the same gate.

**Blocked by:** 03, 04

**Status:** ready-for-agent

- [ ] A pull request with a failing test fails CI.
- [ ] The acceptance test failed first, then passed; `make check` is green.
