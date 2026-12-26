-- migrate:no-transaction
-- Rebuild the prior status index before dropping the replacement indexes so
-- rollbacks avoid blocking live document reads and writes.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_docs_tenant_status_created
    ON documents (tenant_id, status, created_at DESC);

DROP INDEX CONCURRENTLY IF EXISTS idx_documents_tenant_status_created_id;
DROP INDEX CONCURRENTLY IF EXISTS idx_documents_tenant_created_id;
