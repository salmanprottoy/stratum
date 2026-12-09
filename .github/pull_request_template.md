<!-- Use a conventional title, for example:
     feat(api): replay duplicate idempotency keys -->

## Ticket

- Ticket: [NN — title](https://github.com/salmanprottoy/stratum/blob/main/.scratch/stratum/issues/NN-slug.md)
- Branch: `feat/NN-slug`
- Acceptance: every ticket box is ticked, or the open ones are named.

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

- [ ] `make check` — vet, Go race tests, pytest and contract tests.
- [ ] SQL, worker or broker changes: `make test-integration` (Docker required).
- [ ] Pipeline changes: `make up`, then `make smoke`.
- [ ] Latency or throughput changes: `make load` (k6 required).
- [ ] Chart changes: `helm lint` and `helm template` pass for the kind values, and for the AKS values with `--set database.url=...`.
- [ ] Infra changes: from `infra/terraform/azure` with Terraform 1.9+, `terraform fmt -check -recursive`, `terraform init -backend=false` and `terraform validate` pass.

## Standards

- [ ] Every tenant query has `WHERE tenant_id = $1`.
- [ ] `contracts/` is updated when an HTTP shape or an event changes.
- [ ] An ADR is added or updated when a decision changes.
- [ ] No secrets, no generated files, no debug prints and no commented-out code.
- [ ] The ticket status is updated in `.scratch/stratum/issues/`.
- [ ] No co-author trailer in any commit.
- [ ] The pull request covers one ticket, not several.

## Reviewer notes

<!-- Risks, rollout steps and follow-ups. -->
