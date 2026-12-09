# 05: CI gate

**What to build:** `make check` runs go vet, `go test -race`, pytest and the contract tests; GitHub Actions runs the same gate.

**Blocked by:** 03, 04

**Status:** done-unverified

**Verification:** Local `make check` passes. The GitHub jobs for Go, Python, images, Helm, Terraform and integration pass. The `smoke` job failed in its wait step because `docker compose ps -q seed` hides the one-shot container after it exits. The step now uses `ps -aq`, checks that the seed exited, checks its exit code, and prints the seed and migrate logs when it fails. The GitHub `smoke` job passed on main in run 48367100982 (job 148528918907) on 2026-12-09. The integration job exposed that the CI step called `worker-test` without the test database; the step now runs `make test-e2e`, and the Go integration packages run with `-p 1`. A pull request with a failing test has not run CI yet.

- [ ] A pull request with a failing test fails CI. — not run: the GitHub smoke job is red from the old run; rerun after a push.
- [x] `make check` is green.
