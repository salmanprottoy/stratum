-- migrate:no-transaction
-- Document list uses keyset pagination ordered by (created_at DESC, id DESC).
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_documents_tenant_created_id
    ON documents (tenant_id, created_at DESC, id DESC);

-- Build the replacement status index before dropping the old prefix index so
-- live document reads and writes keep serving throughout migration.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_documents_tenant_status_created_id
    ON documents (tenant_id, status, created_at DESC, id DESC);

DROP INDEX CONCURRENTLY IF EXISTS idx_docs_tenant_status_created;
