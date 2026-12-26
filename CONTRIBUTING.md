# Contributing

## Workflow

Work is tracked as local tickets in `.scratch/stratum/issues/`. Each ticket is
one narrow vertical slice and fits one session. Pick a ticket whose blockers are
all done, then:

1. Read the ticket, `CONTEXT.md` and the ADRs it touches.
2. Write the acceptance test first and run it. It must fail for the expected
   reason. Paste the failure in the PR.
3. Write the minimum code to pass. Refactor only while green.
4. Run `make check`.
5. Review the diff against the ticket and the standards below.
6. Commit with a conventional message, for example
   `feat(ingest): replay duplicate idempotency keys`. Commits and PR merge
   messages must be authored solely by the repo owner
   (`Salman Prottoy <salman.prottoy@gmail.com>`); do not add `Co-Authored-By`,
   `Generated with`, or other AI/tool trailers.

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
| Unit | `make test` | Use cases, HTTP, chunking, fusion, errors |
| Contract | part of `make check` | OpenAPI and event schemas match the code |
| Integration | `make test-integration` | SQL, migrations, PgBouncer, tenant scoping |
| End-to-end | `make up` + curl | Upload to INDEXED, search |
| Load | `make load` | p95 and idempotency under a 50-client spike |

## Code standards

- Go: `gofmt`, `go vet`, errors wrapped with `%w`, no panics in request paths.
- Python: type hints on public functions, `async` adapters, stable error codes.
- Every tenant-scoped query includes `WHERE tenant_id = $1`.
- No static secrets. Azure auth is `DefaultAzureCredential`.
- Event and HTTP changes update `contracts/` in the same commit.

## Pull request checklist

- [ ] Ticket acceptance criteria are met.
- [ ] A failing test existed first.
- [ ] `make check` is green.
- [ ] Integration tests pass when Docker is available.
- [ ] Contracts and ADRs are updated when behaviour changes.
- [ ] No secrets, no `fmt.Println` debugging, no commented-out code.
- [ ] Commits and PR merge messages are authored solely by `Salman Prottoy <salman.prottoy@gmail.com>` with no `Co-Authored-By`, `Generated with`, or other AI/tool trailers.
