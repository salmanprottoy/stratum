package app

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// SearchMode selects which retrieval arms run.
type SearchMode string

const (
	ModeHybrid SearchMode = "hybrid"
	ModeVector SearchMode = "vector"
	ModeText   SearchMode = "text"
)

const (
	defaultLimit = 10
	maxLimit     = 50
	rrfK         = 60.0
	// Vector has the best top-1 rate. A small bonus on its first-place vote
	// keeps a support-only text hit from displacing the vector top answer. The
	// value is empirical on the 30-query gold set; recheck it after a model,
	// corpus or text-ranking change.
	vectorTopRankBonus = 0.005
	// When the text top document has no vector support in the top 10 chunks,
	// the arms disagree. A small text bonus keeps the text answer from being
	// buried by vector-supported support chunks. The value was raised from
	// 0.0075 after the dotted-query ranking made the text top the exact answer
	// for k08; it still must not overtake the vector top on other queries.
	// Calibrated on the same set.
	unsupportedTextTopBonus = 0.010
	topSupportDepth         = 10
)

// SearchRequest is one POST /v1/search body.
// A nil Limit selects the default of 10; an explicit 0 is rejected as invalid.
type SearchRequest struct {
	Query string
	Limit *int
	Mode  SearchMode
}

// Search implements hybrid retrieval with Reciprocal Rank Fusion.
type Search struct {
	Repo                  Repository
	Embedder              Embedder
	Spend                 AISpendStore
	EmbeddingPriceMicros  int64
	AIMonthlyBudgetMicros int64
	Clock                 func() time.Time
}

// Query validates the request, retrieves both arms and fuses them.
func (s *Search) Query(ctx context.Context, tenantID uuid.UUID, req SearchRequest) ([]domain.SearchHit, error) {
	req.Query = strings.TrimSpace(req.Query)
	if req.Query == "" {
		return nil, fmt.Errorf("%w: query is required", domain.ErrInvalid)
	}
	if len(req.Query) > 2000 {
		return nil, fmt.Errorf("%w: query is longer than 2000 characters", domain.ErrInvalid)
	}
	limit := defaultLimit
	if req.Limit != nil {
		limit = *req.Limit
	}
	if limit < 1 || limit > maxLimit {
		return nil, fmt.Errorf("%w: limit must be between 1 and %d", domain.ErrInvalid, maxLimit)
	}
	switch req.Mode {
	case "":
		req.Mode = ModeHybrid
	case ModeHybrid, ModeVector, ModeText:
	default:
		return nil, fmt.Errorf("%w: mode must be hybrid, vector or text", domain.ErrInvalid)
	}

	candidate := limit * 4
	if candidate < 20 {
		candidate = 20
	}
	if candidate > 200 {
		candidate = 200
	}

	var vectorHits, textHits []domain.SearchHit
	var err error

	if req.Mode != ModeText {
		price := s.EmbeddingPriceMicros
		var reserved int64
		var periodStart time.Time
		if price > 0 {
			estimatedTokens := len([]byte(req.Query))
			if estimatedTokens < 1 {
				estimatedTokens = 1
			}
			attempts := 1
			if retrying, ok := s.Embedder.(RetryingEmbedder); ok {
				if n := retrying.Attempts(); n > 1 {
					attempts = n
				}
			}
			reserved = reservationCostMicros(estimatedTokens, attempts, price)
			if reserved > 0 {
				if s.Spend == nil {
					return nil, fmt.Errorf("ai spend store is not configured")
				}
				now := time.Now().UTC()
				if s.Clock != nil {
					now = s.Clock().UTC()
				}
				periodStart = monthStart(now)
				allowed, reserveErr := s.Spend.ReserveAISpend(ctx, tenantID, periodStart, reserved, s.AIMonthlyBudgetMicros)
				if reserveErr != nil {
					return nil, fmt.Errorf("reserve ai spend: %w", reserveErr)
				}
				if !allowed {
					return nil, domain.ErrAISpendCap
				}
			}
		}

		var vectors [][]float32
		var usedTokens int
		var embedErr error
		if reporter, ok := s.Embedder.(UsageEmbedder); ok {
			vectors, usedTokens, embedErr = reporter.EmbedWithUsage(ctx, []string{req.Query})
		} else {
			vectors, embedErr = s.Embedder.Embed(ctx, []string{req.Query})
		}
		if embedErr != nil {
			if reserved > 0 {
				actual := int64(0)
				if errors.Is(embedErr, domain.ErrProviderPermanent) || errors.Is(embedErr, domain.ErrProviderUnknownUsage) {
					actual = reserved
				} else if usedTokens > 0 {
					actual = tokenCostMicros(usedTokens, price)
					if actual > reserved {
						actual = reserved
					}
				}
				_ = s.settleSpend(ctx, tenantID, periodStart, reserved, actual)
			}
			return nil, fmt.Errorf("embed query: %w", embedErr)
		}
		if reserved > 0 {
			actual := reserved
			if usedTokens > 0 {
				actual = tokenCostMicros(usedTokens, price)
				if actual > reserved {
					actual = reserved
				}
			}
			if settleErr := s.settleSpend(ctx, tenantID, periodStart, reserved, actual); settleErr != nil {
				return nil, fmt.Errorf("settle ai spend: %w", settleErr)
			}
		}
		if len(vectors) != 1 {
			return nil, fmt.Errorf("embed query: provider returned %d vectors", len(vectors))
		}
		vectorHits, err = s.Repo.SearchVector(ctx, tenantID, vectors[0], candidate)
		if err != nil {
			return nil, err
		}
	}
	if req.Mode != ModeVector {
		textHits, err = s.Repo.SearchText(ctx, tenantID, req.Query, candidate)
		if err != nil {
			return nil, err
		}
	}

	return Fuse(vectorHits, textHits, limit), nil
}

func (s *Search) settleSpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, reserved, actual int64) error {
	if reserved <= 0 || actual == reserved {
		return nil
	}
	settleCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	return s.Spend.SettleAISpend(settleCtx, tenantID, periodStart, reserved, actual)
}

// Fuse merges ranked lists with Reciprocal Rank Fusion: each arm contributes
// 1/(k+rank). The tenant filter is applied by the repository before fusion.
func Fuse(vector, text []domain.SearchHit, limit int) []domain.SearchHit {
	type entry struct {
		hit  domain.SearchHit
		vec  int
		text int
	}
	entries := make(map[int64]*entry)
	textTopUnsupported := false
	if len(text) > 0 {
		textTop := text[0].DocumentID
		supported := false
		for i, hit := range vector {
			if i >= topSupportDepth {
				break
			}
			if hit.DocumentID == textTop {
				supported = true
				break
			}
		}
		textTopUnsupported = !supported
	}

	for i, hit := range vector {
		rank := i + 1
		e, ok := entries[hit.ChunkID]
		if !ok {
			e = &entry{hit: hit, vec: rank}
			entries[hit.ChunkID] = e
		}
		e.vec = rank
	}
	for i, hit := range text {
		rank := i + 1
		e, ok := entries[hit.ChunkID]
		if !ok {
			e = &entry{hit: hit, text: rank}
			entries[hit.ChunkID] = e
		}
		e.text = rank
	}

	out := make([]domain.SearchHit, 0, len(entries))
	for _, e := range entries {
		score := 0.0
		hit := e.hit
		if e.vec > 0 {
			score += 1.0 / (rrfK + float64(e.vec))
			r := e.vec
			hit.VectorRank = &r
		}
		if e.text > 0 {
			score += 1.0 / (rrfK + float64(e.text))
			r := e.text
			hit.TextRank = &r
		}
		if e.vec == 1 {
			score += vectorTopRankBonus
		}
		if e.text == 1 && textTopUnsupported {
			score += unsupportedTextTopBonus
		}
		hit.Score = score
		out = append(out, hit)
	}

	sort.Slice(out, func(i, j int) bool {
		if out[i].Score != out[j].Score {
			return out[i].Score > out[j].Score
		}
		return out[i].ChunkID < out[j].ChunkID
	})
	if limit > 0 && len(out) > limit {
		out = out[:limit]
	}
	return out
}
