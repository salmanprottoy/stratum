DROP TRIGGER IF EXISTS documents_set_updated_at ON documents;
DROP FUNCTION IF EXISTS set_updated_at();

DROP TABLE IF EXISTS outbox_events;
DROP TABLE IF EXISTS document_chunks;
DROP TABLE IF EXISTS documents;
DROP TABLE IF EXISTS tenant_api_keys;
DROP TABLE IF EXISTS tenants;

DROP EXTENSION IF EXISTS vector;
