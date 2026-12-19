package app

import (
	"context"
	"math"
	"math/bits"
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

// RetryingEmbedder reports the maximum provider attempts for one Embed call.
// Search reserves spend for the full retry budget.
type RetryingEmbedder interface {
	Attempts() int
}

func monthStart(t time.Time) time.Time {
	t = t.UTC()
	return time.Date(t.Year(), t.Month(), 1, 0, 0, 0, 0, time.UTC)
}

func reservationCostMicros(tokens, attempts int, priceMicrosPerMillion int64) int64 {
	if tokens <= 0 || priceMicrosPerMillion <= 0 {
		return 0
	}
	if attempts < 1 {
		attempts = 1
	}
	if tokens > math.MaxInt/attempts {
		return math.MaxInt64
	}
	return tokenCostMicros(tokens*attempts, priceMicrosPerMillion)
}

func tokenCostMicros(tokens int, priceMicrosPerMillion int64) int64 {
	if tokens <= 0 || priceMicrosPerMillion <= 0 {
		return 0
	}
	const scale = uint64(1_000_000)
	hi, lo := bits.Mul64(uint64(tokens), uint64(priceMicrosPerMillion))
	if hi >= scale {
		return math.MaxInt64
	}
	q, r := bits.Div64(hi, lo, scale)
	if r > 0 {
		if q == math.MaxUint64 {
			return math.MaxInt64
		}
		q++
	}
	if q > uint64(math.MaxInt64) {
		return math.MaxInt64
	}
	return int64(q)
}
