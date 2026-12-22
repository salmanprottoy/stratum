DROP INDEX IF EXISTS idx_documents_tenant_status_created_id;
DROP INDEX IF EXISTS idx_documents_tenant_created_id;
CREATE INDEX IF NOT EXISTS idx_docs_tenant_status_created
    ON documents (tenant_id, status, created_at DESC);
