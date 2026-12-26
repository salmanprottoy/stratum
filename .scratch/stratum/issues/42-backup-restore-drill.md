# 42: Automated backup and restore drill

**What to build:** Build an automated backup and restore drill for PostgreSQL,
Blob and Terraform state so the cutover and recovery steps are proven before
any live run. Cover the orchestration and guardrails with tests and update the
deployment docs. Do not deploy.

**Blocked by:** 41 (stacked branch)

**Status:** ready-for-human

**Acceptance criteria:**

- [x] A drill script runs real throwaway PostgreSQL 17 (`pgvector`) containers,
      applies real migrations, seeds data, dumps with the runbook section 4.1
      flags, restores into a fresh container, re-runs migrations as a no-op and
      verifies data, schema, indexes, triggers, pgvector search and tenant
      isolation.
- [x] The drill backs up a Blob container with content type and metadata,
      deletes the source blobs, restores into a fresh container, verifies the
      manifest and cross-checks every restored database document against its
      blob hash and byte size, including unreferenced blobs.
- [x] The drill backs up Terraform state, uploads it to a versioned Azurite
      state container, corrupts the current blob, restores the matching prior
      version, and proves `terraform state list` and `terraform plan` accept
      the restored state with no changes.
- [x] Unit tests cover validation helpers and repository wiring; `make
      test-drill` runs the drill and a CI `drill` job runs it with Docker, Go,
      uv and pinned Terraform.
- [x] Documentation maps the drill to the live cutover and recovery steps and
      states what remains unproven live.

**Verification:** Tests were written first and failed with
`ModuleNotFoundError: No module named 'check_backup_restore'` before the drill
script, guard script and documentation existed.

The implementation adds:

- `scripts/drill/backup_restore_drill.py`: orchestrates throwaway
  `pgvector/pgvector:pg17` and Azurite 3.38.0 containers with unique names and
  free localhost ports, builds `./cmd/migrate`, and cleans up containers and
  `/tmp` files on exit. `--report` writes a JSON evidence report; `--keep`
  keeps containers and files for debugging.
- PostgreSQL phase: runs migrations on a source container, inserts a
  deterministic fixture covering both tenants, all four document states, three
  chunks with 1536-dimension halfvec embeddings, outbox rows, API keys, rate
  limit state and AI spend, then dumps with
  `pg_dump --format=custom --no-owner --no-acl` and restores into a fresh
  container with `pg_restore --no-owner --no-acl`. It compares row counts and
  row digests for seven tables, `schema_migrations`, indexes, triggers,
  extensions and the `document_chunks` identity sequence; re-runs migrations as
  a no-op; checks full-text search, vector search, tenant isolation, pgvector
  and the `documents_set_updated_at` trigger.
- Blob phase: uploads the five fixture document blobs plus an orphan blob to a
  source Azurite `documents` container with content types and metadata; backs
  up files and `manifest.json`; deletes every source blob; restores into a
  fresh container; compares names, sizes, SHA-256, content types and metadata;
  and cross-checks every restored PostgreSQL document row's `blob_uri`,
  `content_sha256` and `byte_size` against the restored blobs.
- Terraform state phase: applies a built-in `terraform_data` fixture with the
  local backend, backs up with `terraform state pull`, uploads to versioned
  Azurite `tfstate` (`--accountConfigAsJson` with
  `{"isBlobVersioningEnabled": true}`), overwrites the current blob with a
  corrupt state, removes local `terraform.tfstate`, restores the prior blob
  version whose SHA-256 matches the backup, then proves `terraform state list`
  and `terraform plan -detailed-exitcode -refresh=false` exit 0 with the
  original resources.
- `scripts/ci/test_backup_restore_drill.py` (24 tests) and
  `scripts/ci/check_backup_restore.py` structural guardrails. The guard script
  parses the Makefile recipe, executable CI job actions and run commands, and
  the drill script AST, so commented-out commands or flags do not pass. Tests
  cover disabled-command mutations, the state version recovery fake client,
  failure cleanup, `--keep`, `--report` and CLI exit behavior.
- `make test-drill`, a `drill` CI job (Go, uv, pinned Terraform, report
  artifact) and a `helm` guardrail step; `docs/deploy/backup-restore-drill.md`
  linked from README, runbook section 4.1, deployment known limits and
  `docs/mvp.md`. The doc lists the section 4.1 and live steps the local drill
  does not prove.

Observed results (2026-12-22, local Docker 29.10.1, Terraform 1.15.8):

- `PATH=/tmp/terraform-1.15.8:$PATH make test-drill
  DRILL_ARGS="--report /tmp/stratum-drill-report.json"` passed all three
  phases: PostgreSQL dump 20488 B, 5 documents, 3 chunks, 4 migrations,
  migrate no-op, pgvector 1.0.0, text/vector search and trigger checks true;
  Blob 6 blobs / 286 B restored including `orphan/crash-leftover.bin` with 5
  database documents cross-checked; Terraform state serial 2, 2 resources,
  prior version `2026-12-22T18:56:03.6160000Z` restored, 3 blob versions and
  `plan` exit 0. No `stratum-drill-*` containers or temporary directories
  remained.
- `python3 -m unittest discover -s scripts/ci -p
  'test_backup_restore_drill.py'`: 24 passed.
- `make check`: Go vet/race, 147 Python tests passed (21 skipped), 18
  retrieval tests and 434 guardrail tests passed.
- `check_backup_restore.py`, `check_private_access.py`,
  `check_deploy_workflow.py` and `check_deploy_safety.py` passed; `ci.yml`
  parsed with Ruby YAML.

not proven locally: section 4.1 `terraform state rm`/`import` state migration,
`prevent_destroy` plan path, lock backup/removal/recreation, Service Bus
freeze/KEDA pause/5-minute wait/counters, live Blob backup target and RBAC,
live Azure PostgreSQL restore, and Terraform state delete-retention recovery.
No live Azure resources or credentials were used; the live cutover and
recovery evidence remains in ticket 34. The new GitHub Actions `drill` job has
not run on GitHub yet; the local drill ran the same command with the pinned
Terraform binary.
