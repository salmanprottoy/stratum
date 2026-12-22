-- Document list uses keyset pagination ordered by (created_at DESC, id DESC).
CREATE INDEX idx_documents_tenant_created_id
    ON documents (tenant_id, created_at DESC, id DESC);

-- Extend the existing status index with the ID tie-breaker instead of
-- keeping two indexes over the same prefix.
DROP INDEX IF EXISTS idx_docs_tenant_status_created;
CREATE INDEX idx_documents_tenant_status_created_id
    ON documents (tenant_id, status, created_at DESC, id DESC);
