<!-- Use a conventional title, for example:
     feat(api): replay duplicate idempotency keys -->

## Issue or ticket

<!-- Link a GitHub issue (`Closes #123`) and/or a local ticket under `.scratch/stratum/issues/`. -->

- Issue / Ticket:
- Branch: `feat/NN-slug` (or descriptive branch name)
- Acceptance: every acceptance criterion is met, or open items are called out.

## What changed

<!-- One paragraph. State the behavior, not a file list. -->

## Why

<!-- The user problem or the bug. Link the failing test. -->

## Test first

- [ ] I wrote the acceptance test before the production code.
- [ ] I ran the test and saw it fail for the expected reason.
- [ ] I pasted the failing test output in this PR.
- [ ] The test covers one behavior, and its name states the behavior.
- [ ] Integration tests use real PostgreSQL, Redpanda and Azurite.
- [ ] I mocked only the LLM/embedding provider, the clock and the broker.
- [ ] A bug fix starts with a test that reproduces the bug.

## Checks before merge

- [ ] `make check` — vet, Go race tests, pytest, retrieval tests, guardrails and contract tests.
- [ ] SQL, worker or broker changes: `make test-integration` (Docker required).
- [ ] Service Bus changes: `make test-servicebus` (Docker required).
- [ ] Retry or pipeline E2E changes: `make test-e2e` (Docker required).
- [ ] Pipeline changes: `make up`, then `make smoke`.
- [ ] Backup/restore or Terraform state changes: `make test-drill` (Docker and pinned Terraform required).
- [ ] Latency or throughput changes: `make load` (k6 required).
- [ ] Chart changes: `helm lint` and `helm template` pass for the kind values, and for the AKS values with `--set database.url=...`.
- [ ] Infra changes: from `infra/terraform/azure` with Terraform 1.9+, `terraform fmt -check -recursive`, `terraform init -backend=false` and `terraform validate` pass.

## Standards

- [ ] Every tenant query has `WHERE tenant_id = $1`.
- [ ] `contracts/` is updated when an HTTP shape or an event changes.
- [ ] An ADR is added or updated when a decision changes.
- [ ] No secrets, no generated files, no debug prints and no commented-out code.
- [ ] Ticket status is updated if this PR closes a file in `.scratch/stratum/issues/`.
- [ ] Clean commit messages with no `Co-Authored-By`, `Generated with`, or other AI/tool trailers.
- [ ] The pull request covers one focused change, not several.

## Reviewer notes

<!-- Risks, rollout steps and follow-ups. -->
