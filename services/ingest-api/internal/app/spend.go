package app

import (
	"context"
	"time"

	"github.com/google/uuid"
)

// AISpendStore keeps a shared per-tenant monthly spend ledger in microdollars.
type AISpendStore interface {
	ReserveAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, amountMicros, capMicros int64) (allowed bool, err error)
	SettleAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, reservedMicros, actualMicros int64) error
}

// UsageEmbedder is an embedder that reports the provider's input token count
// for the last call. Embedders that do not implement it fall back to the
// conservative reservation estimate.
type UsageEmbedder interface {
	EmbedWithUsage(ctx context.Context, texts []string) ([][]float32, int, error)
}

func monthStart(t time.Time) time.Time {
	t = t.UTC()
	return time.Date(t.Year(), t.Month(), 1, 0, 0, 0, 0, time.UTC)
}

func tokenCostMicros(tokens int, priceMicrosPerMillion int64) int64 {
	if tokens <= 0 || priceMicrosPerMillion <= 0 {
		return 0
	}
	return (int64(tokens)*priceMicrosPerMillion + 999_999) / 1_000_000
}
