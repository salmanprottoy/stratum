-- Stratum v0.1.0 initial schema.
-- Deviations from plan.md section 6.1 are called out in docs/adr/:
--   * tenant_api_keys: API key authentication needs a key -> tenant mapping.
--   * documents.content_type / byte_size / content_sha256: the upload event
--     needs these fields and idempotency needs a content fingerprint.
--   * documents.processing_started_at: lets a crashed worker's lease expire.
--   * outbox_events.trace_parent: W3C trace context must survive the relay.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE tenants (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug        TEXT NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Keys are stored as SHA-256 hex digests. The plaintext key is shown once by
-- `migrate`/`seed` and never persisted.
CREATE TABLE tenant_api_keys (
    key_hash    TEXT PRIMARY KEY,
    tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_tenant_api_keys_tenant ON tenant_api_keys (tenant_id);

CREATE TABLE documents (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id              UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    idempotency_key        TEXT NOT NULL CHECK (length(idempotency_key) > 0),
    filename               TEXT NOT NULL,
    content_type           TEXT NOT NULL,
    byte_size              BIGINT NOT NULL CHECK (byte_size >= 0),
    content_sha256         TEXT NOT NULL,
    blob_uri               TEXT NOT NULL,
    status                 TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'INDEXED', 'FAILED')),
    error_code             TEXT,
    processing_started_at  TIMESTAMPTZ,
    extracted_meta         JSONB NOT NULL DEFAULT '{}',
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, idempotency_key)
);

CREATE INDEX idx_docs_tenant_status_created
    ON documents (tenant_id, status, created_at DESC);

CREATE TABLE document_chunks (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    document_id     UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index     INTEGER NOT NULL CHECK (chunk_index >= 0),
    content         TEXT NOT NULL,
    search_vector   TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    embedding       HALFVEC(1536) NOT NULL,
    entities        JSONB NOT NULL DEFAULT '{}',
    UNIQUE (document_id, chunk_index)
);

CREATE INDEX idx_chunks_tenant_doc ON document_chunks (tenant_id, document_id);
CREATE INDEX idx_chunks_fts_gin ON document_chunks USING gin (search_vector);
CREATE INDEX idx_chunks_entities_gin ON document_chunks USING gin (entities);
CREATE INDEX idx_chunks_hnsw ON document_chunks USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Published events are retained for auditing; the API never deletes them.
CREATE TABLE outbox_events (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL,
    event_type      TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,
    trace_parent    TEXT NOT NULL DEFAULT '',
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at    TIMESTAMPTZ
);

CREATE INDEX idx_outbox_unpublished ON outbox_events (created_at ASC, id ASC)
    WHERE published_at IS NULL;

-- Gap 9: keep updated_at correct even when a writer forgets it.
CREATE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;

CREATE TRIGGER documents_set_updated_at
    BEFORE UPDATE ON documents
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
