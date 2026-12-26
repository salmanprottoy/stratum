-- Add claim ownership fencing token on documents so a stale worker cannot
-- overwrite a newer claim, tenant retry or operator replay. Nullable ADD COLUMN
-- without a default is metadata-only in PostgreSQL 11+.
ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS claim_token UUID;
