-- The sweeper scans PROCESSING rows by lease age.
CREATE INDEX idx_documents_processing_lease
    ON documents (processing_started_at)
    WHERE status = 'PROCESSING';
