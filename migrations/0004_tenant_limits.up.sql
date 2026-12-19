-- Per-tenant API rate limit state. One row per tenant holds the current
-- fixed window, so old windows do not accumulate.
CREATE TABLE tenant_rate_limit_state (
    tenant_id      UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    window_start   TIMESTAMPTZ NOT NULL,
    request_count  INTEGER NOT NULL CHECK (request_count >= 0),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Per-tenant AI provider spend for a UTC calendar month. Amounts are stored
-- in microdollars (1 USD = 1,000,000) so limits are exact integer arithmetic.
CREATE TABLE tenant_ai_spend (
    tenant_id           UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    period_start        DATE NOT NULL,
    spent_microdollars  BIGINT NOT NULL DEFAULT 0 CHECK (spent_microdollars >= 0),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, period_start)
);
