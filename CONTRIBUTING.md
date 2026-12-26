# Contributing to Stratum

Thanks for helping improve Stratum! Every contribution — bug reports, feature
ideas, documentation improvements, tests, and pull requests — is welcome.

Please read our [Code of Conduct](CODE_OF_CONDUCT.md) before participating.
For security, credential, or tenant-isolation issues, report privately following
[SECURITY.md](SECURITY.md) instead of opening a public issue.

## Getting started

Prerequisites:

- **Docker with Compose** (for the local stack, integration tests, E2E tests,
  Service Bus emulator, and backup/restore drill).
- **Go 1.26+** (matching `services/ingest-api/go.mod`).
- **Python 3.12+** and **[`uv`](https://docs.astral.sh/uv/)** (for `services/ai-worker`).
- Optional: **Helm 3.18+**, **Terraform** (pinned in `.terraform-version`), and
  **k6** (for load tests).

Fork and clone the repository, then verify your setup:

```bash
git clone https://github.com/<your-username>/stratum.git
cd stratum
make check    # vet, Go -race tests, pytest, retrieval tests, CI guardrails
make up       # optional: starts full local stack on localhost
```

## Raising issues and finding work

- **Bug report:** open a [Bug report](https://github.com/salmanprottoy/stratum/issues/new?template=bug_report.yml).
  Include reproduction steps, expected vs. actual behavior, and sanitized logs
  (never paste API keys, passwords, or tenant data).
- **Feature request:** open a [Feature request](https://github.com/salmanprottoy/stratum/issues/new?template=feature_request.yml).
  Describe the problem first and note any `contracts/` or schema changes.
- **Security vulnerability:** report privately via
  [GitHub Security Advisories](https://github.com/salmanprottoy/stratum/security/advisories/new)
  or see [SECURITY.md](SECURITY.md).
- **Finding work:** browse [open GitHub Issues](https://github.com/salmanprottoy/stratum/issues)
  or check the local roadmap tickets under `.scratch/stratum/issues/` and the
  scope overview in [`docs/mvp.md`](docs/mvp.md).

## Pull request workflow

Keep each pull request focused on one narrow vertical slice:

1. Read the relevant issue or ticket in `.scratch/stratum/issues/`,
   [`CONTEXT.md`](CONTEXT.md), and any ADRs under [`docs/adr/`](docs/adr/)
   that touch the area you are changing.
2. Create a descriptive branch from `main` (for example,
   `feat/stream-uploads` or `fix/search-limit`).
3. Write the failing acceptance or reproducing test first and run it. Paste the
   failing output in the PR description.
4. Implement the minimum code to pass. Refactor only while tests are green.
5. Run `make check` (and the relevant Docker-backed layers below when Docker is
   available).
6. Update `contracts/`, ADRs, or docs in the same PR when behavior changes.
7. Commit with a conventional message, for example
   `feat(ingest): replay duplicate idempotency keys`. Do **not** add
   `Co-Authored-By`, `Generated with`, or other AI/tool generator trailers.
   Repository maintainers squash-merge PRs cleanly with sole human authorship
   (`Salman Prottoy <salman.prottoy@gmail.com>` for maintainer commits).

## Test-first rules

- No production code without a failing test, except generated files and
  configuration.
- One behaviour per test. The name states the behaviour.
- Use real PostgreSQL, Redpanda and Azurite in integration tests. Do not mock
  the database.
- Mock only the LLM/embedding provider, the clock and the broker. Deployment
  safety tests may use executable CLI fixtures for `az`, `gh`, `kubectl` and
  similar tools when they are isolated in a temporary `PATH` and removed with
  the test temporary directory.
- A test that passes immediately is a bug in the test. Make it fail first.
- Bug fixes start with a reproducing test.

## Test layers

| Layer | Command | What it proves |
|---|---|---|
| Unit & contract | `make check` | Go `vet` + `-race`, Python unit tests, OpenAPI/event contracts, retrieval tests, CI guardrails |
| Integration | `make test-integration` | SQL, migrations, PgBouncer, tenant scoping, Service Bus emulator, retry E2E (Docker) |
| Service Bus | `make test-servicebus` | Service Bus emulator contract tests and native DLQ listing/replay (Docker) |
| Retry E2E | `make test-e2e` | Real API, relay, worker, PostgreSQL, Redpanda, and Azurite retry flow (Docker) |
| Backup drill | `make test-drill` | PostgreSQL dump/restore, Blob restore, Terraform state recovery (Docker + Terraform) |
| End-to-end | `make up` + `make smoke` | Upload to `INDEXED`, idempotent replay, hybrid search, Jaeger trace (Docker) |
| Load | `make load` | p95 latency and idempotency under a 50-client k6 spike |

## Code standards

- Go: `gofmt`, `go vet`, errors wrapped with `%w`, no panics in request paths.
- Python: type hints on public functions, `async` adapters, stable error codes.
- Every tenant-scoped query includes `WHERE tenant_id = $1`.
- No static secrets. Azure auth is `DefaultAzureCredential`.
- Event and HTTP changes update `contracts/` in the same commit.

## Pull request checklist

- [ ] Issue or ticket acceptance criteria are met.
- [ ] A failing test existed first.
- [ ] `make check` is green.
- [ ] Integration / E2E / drill tests pass when Docker is available.
- [ ] Contracts and ADRs are updated when behaviour changes.
- [ ] No secrets, no `fmt.Println` debugging, no commented-out code.
- [ ] Commit messages follow conventional commits with no `Co-Authored-By`, `Generated with`, or other AI/tool trailers.
