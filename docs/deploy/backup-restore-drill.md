# Backup and restore drill

The drill proves the PostgreSQL, Blob and Terraform state backup and recovery
steps before a live Azure run. It creates throwaway local containers and state;
it does not connect to Azure. Ticket 34 holds the evidence from the live Azure
cutover.

## What it proves

| Component | Steps in the drill | Checks |
|---|---|---|
| PostgreSQL | Build `./cmd/migrate`, migrate a source `pgvector/pgvector:pg17` container, seed tenants, API keys, documents in every state, chunks, outbox and limit rows. Dump with the runbook section 4.1 flags, restore into a fresh `pgvector/pgvector:pg17` container with the runbook restore flags, then re-run `migrate`. | Row counts and row digests for all tables match. `schema_migrations`, indexes, triggers, extensions and the `document_chunks` identity sequence match. `migrate` is a no-op. pgvector, full-text search, tenant isolation and the `documents_set_updated_at` trigger still work. |
| Blob | Upload every fixture document blob plus an unreferenced orphan blob to a source Azurite `documents` container. Write a backup manifest and files, delete every source blob, restore the backup into a fresh Azurite container. | Restored blob names, sizes, SHA-256 hashes, content types and metadata match the backup. Every document row from the restored PostgreSQL server has its `az://documents/...` blob with matching `content_sha256` and `byte_size`. The orphan blob is restored too. |
| Terraform state | Apply a local fixture with built-in `terraform_data` resources, take the backup with `terraform state pull`, upload it to a versioned Azurite `tfstate` container at `stratum/azure.tfstate`, overwrite the current blob with a corrupt state, then restore the prior version matching the backup hash. Remove the local state file before recovery. | The recovered state matches the backup serial, lineage and resources. `terraform state list` shows both resources. `terraform plan -detailed-exitcode -refresh=false` exits 0 with no changes. |

The PostgreSQL commands match the section 4.1 cutover steps in
[`aks-servicebus-runbook.md`](aks-servicebus-runbook.md):

```bash
pg_dump --format=custom --no-owner --no-acl \
  --dbname="postgresql://..." --file=stratum-before-private.dump
pg_restore --no-owner --no-acl \
  --dbname="postgresql://..." stratum-before-private.dump
```

The state drill runs Azurite 3.38.0 with
`--accountConfigAsJson '{"isBlobVersioningEnabled":true}'`. That mirrors the
blob versioning half of the state account setup from
`scripts/ci/bootstrap_azure_oidc.sh`; the 30-day delete retention is configured
by bootstrap but is not exercised by the drill. It chooses the version whose
SHA-256 matches the backup and writes it back as the current blob, so recovery
does not depend on the corrupt current version or on the local state file.

## Run it

Prerequisites: Docker, Go, `uv`, and the Terraform version pinned in
`.terraform-version` on `PATH`. No Azure credentials are used. The images are
`pgvector/pgvector:pg17` and `mcr.microsoft.com/azure-storage/azurite:3.38.0`.

```bash
make test-drill
make test-drill DRILL_ARGS="--report /tmp/stratum-drill-report.json"
```

The script creates containers named `stratum-drill-<run>-*` with published
ports on `127.0.0.1`, uses a temporary directory under `/tmp`, and removes both
on exit. `DRILL_ARGS="--keep"` keeps them for inspection. The JSON report
contains the dump hash, table counts, Blob manifest hash, restored blob count,
Terraform state serial, lineage, restored blob version and plan exit code.

Run the unit checks without Docker:

```bash
python3 -m unittest discover -s scripts/ci -p 'test_backup_restore_drill.py'
python3 scripts/ci/check_backup_restore.py
```

The `drill` job in `.github/workflows/ci.yml` runs `make test-drill` with Go,
`uv`, the pinned Terraform version and Docker on `ubuntu-latest`, and uploads
the JSON report as an artifact. The `helm` job runs
`scripts/ci/check_backup_restore.py` with the other guardrail scripts.

## Mapping to live Azure

- **PostgreSQL:** before a live cutover, run `make test-drill` to prove the
  dump/restore flags and checks. Section 4.1 of the runbook keeps the
  `prevent_destroy` lifecycle and uses the same dump and restore commands
  against the old public server and the new private server. The drill does not
  prove Azure PostgreSQL automated backup or point-in-time restore.
- **Blob:** the drill backs up every object in a container and restores it into
  an empty container, including unreferenced objects. Production has no Blob
  backup target or schedule yet. For a live run, keep the existing `documents`
  container through the Terraform state migration; the live drill must choose
  and record a backup target, credentials and copy procedure. The drill's
  manifest and SHA-256/byte-size cross-check define the verification criteria,
  but the local run does not prove live Azure RBAC or backup-account
  permissions.
- **Terraform state:** after a bad apply or corrupt state write, select the
  prior state blob version whose SHA-256 matches the recorded `terraform state
  pull` backup or whose serial and lineage match the last known good state, and
  copy that version back over `stratum/azure.tfstate`. Then run the runbook
  checks: `terraform state list` and `terraform plan` with no unexpected
  changes. Keep the blob versioning, delete retention and `CanNotDelete` lock
  in place. The `azurerm` backend cannot target Azurite, so the drill uses a
  local backend with a versioned Azurite state blob to exercise the same
  version selection and restore logic.

## Not proven locally

The local drill does not prove these section 4.1 cutover and live recovery
steps:

- Terraform state migration of existing resources (`terraform state rm` and
  `terraform import` for the `documents` container, old AKS and PostgreSQL
  resources, and the AcrPull role assignment), or the `prevent_destroy` plan
  path.
- Resource group `CanNotDelete` lock backup, removal, recreation and the
  stopped-cutover lock restore.
- The Service Bus write freeze, KEDA pause, 5-minute delivery lock wait and
  queue counter reconciliation.
- Live Azure Blob backup storage, schedule, RBAC, soft delete and live restore
  into a backup account.
- Azure PostgreSQL automated backup, point-in-time restore and restore through
  the private endpoint.
- Terraform state delete-retention recovery: bootstrap configures 30-day
  delete retention, but the drill overwrites the current state blob and
  restores a prior version. It does not delete the blob and undelete it.

This drill is local evidence. A live Azure restore drill is still required
before the production cutover and must be recorded in ticket 34.
