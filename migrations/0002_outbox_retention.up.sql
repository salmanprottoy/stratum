-- Retention deletes published rows by age. A partial index keeps the sweep
-- proportional to the retained window, not to the whole audit table.
CREATE INDEX idx_outbox_published_at ON outbox_events (published_at)
    WHERE published_at IS NOT NULL;
