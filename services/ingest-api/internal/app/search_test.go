package app_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/embed"
	"github.com/stratum-project/stratum/services/ingest-api/internal/testutil"
)

func TestFuseRewardsHitsFoundByBothArms(t *testing.T) {
	both := domain.SearchHit{ChunkID: 1, Content: "both"}
	onlyVector := domain.SearchHit{ChunkID: 2, Content: "vector"}
	onlyText := domain.SearchHit{ChunkID: 3, Content: "text"}

	got := app.Fuse([]domain.SearchHit{onlyVector, both}, []domain.SearchHit{onlyText, both}, 10)
	if len(got) != 3 {
		t.Fatalf("results = %d, want 3", len(got))
	}
	if got[0].ChunkID != 1 {
		t.Fatalf("top hit = %d, want the hit found by both arms", got[0].ChunkID)
	}
	if got[0].VectorRank == nil || *got[0].VectorRank != 2 {
		t.Fatalf("vector rank = %v, want 2", got[0].VectorRank)
	}
	if got[0].TextRank == nil || *got[0].TextRank != 2 {
		t.Fatalf("text rank = %v, want 2", got[0].TextRank)
	}
}

func TestFuseDeduplicatesChunks(t *testing.T) {
	hit := domain.SearchHit{ChunkID: 7}
	got := app.Fuse([]domain.SearchHit{hit}, []domain.SearchHit{hit}, 10)
	if len(got) != 1 {
		t.Fatalf("results = %d, want 1", len(got))
	}
}

func TestFuseKeepsVectorTopHitAhead(t *testing.T) {
	vectorTop := domain.SearchHit{ChunkID: 1, Content: "vector top"}
	vectorSecond := domain.SearchHit{ChunkID: 2, Content: "vector second"}
	textTop := domain.SearchHit{ChunkID: 2, Content: "text top"}
	textFifth := domain.SearchHit{ChunkID: 1, Content: "text fifth"}
	text := []domain.SearchHit{
		textTop,
		{ChunkID: 3},
		{ChunkID: 4},
		{ChunkID: 5},
		textFifth,
	}

	got := app.Fuse([]domain.SearchHit{vectorTop, vectorSecond}, text, 10)
	if len(got) == 0 || got[0].ChunkID != 1 {
		t.Fatalf("top hit = %+v, want the vector top hit", got)
	}
}

func TestFuseKeepsUnsupportedTextTop(t *testing.T) {
	textTop := domain.SearchHit{ChunkID: 1, DocumentID: uuid.New(), Content: "text top"}
	vector := make([]domain.SearchHit, 10)
	for i := range vector {
		vector[i] = domain.SearchHit{ChunkID: int64(10 + i), DocumentID: uuid.New()}
	}

	got := app.Fuse(vector, []domain.SearchHit{textTop}, 10)
	if len(got) == 0 || got[0].ChunkID != 1 {
		t.Fatalf("top hit = %+v, want the unsupported text top hit", got)
	}
}

func TestFuseWeakSupportTextTopBeatsVectorTop(t *testing.T) {
	textTopDocument := uuid.New()
	vectorTopDocument := uuid.New()
	vector := []domain.SearchHit{{ChunkID: 1, DocumentID: vectorTopDocument}}
	for i := int64(2); i <= 13; i++ {
		vector = append(vector, domain.SearchHit{ChunkID: i, DocumentID: uuid.New()})
	}
	vector = append(vector, domain.SearchHit{ChunkID: 100, DocumentID: textTopDocument})
	text := []domain.SearchHit{
		{ChunkID: 100, DocumentID: textTopDocument},
		{ChunkID: 1, DocumentID: vectorTopDocument},
	}

	got := app.Fuse(vector, text, 10)
	if len(got) == 0 || got[0].DocumentID != textTopDocument {
		t.Fatalf("top hit = %+v, want the weak-support text top", got)
	}
}

func TestFuseDoesNotBoostSupportedTextTop(t *testing.T) {
	sharedDocument := uuid.New()
	vectorTop := domain.SearchHit{ChunkID: 1, DocumentID: sharedDocument}
	textTop := domain.SearchHit{ChunkID: 2, DocumentID: sharedDocument}

	got := app.Fuse([]domain.SearchHit{vectorTop}, []domain.SearchHit{textTop}, 10)
	if len(got) == 0 || got[0].ChunkID != 1 {
		t.Fatalf("top hit = %+v, want the vector top hit when text is supported", got)
	}
}

func TestFuseTextTopSupportedAtDepthTenKeepsVectorTop(t *testing.T) {
	textTopDocument := uuid.New()
	vectorTopDocument := uuid.New()
	vector := []domain.SearchHit{{ChunkID: 1, DocumentID: vectorTopDocument}}
	for i := int64(2); i <= 9; i++ {
		vector = append(vector, domain.SearchHit{ChunkID: i, DocumentID: uuid.New()})
	}
	vector = append(vector, domain.SearchHit{ChunkID: 10, DocumentID: textTopDocument})
	text := []domain.SearchHit{{ChunkID: 100, DocumentID: textTopDocument}}

	got := app.Fuse(vector, text, 10)
	if len(got) == 0 || got[0].ChunkID != 1 {
		t.Fatalf("top hit = %+v, want the vector top hit when text is supported at rank 10", got)
	}
}

func TestFuseTextTopSupportedAtDepthElevenWins(t *testing.T) {
	textTopDocument := uuid.New()
	vectorTopDocument := uuid.New()
	vector := []domain.SearchHit{{ChunkID: 1, DocumentID: vectorTopDocument}}
	for i := int64(2); i <= 10; i++ {
		vector = append(vector, domain.SearchHit{ChunkID: i, DocumentID: uuid.New()})
	}
	vector = append(vector, domain.SearchHit{ChunkID: 11, DocumentID: textTopDocument})
	text := []domain.SearchHit{{ChunkID: 100, DocumentID: textTopDocument}}

	got := app.Fuse(vector, text, 10)
	if len(got) == 0 || got[0].ChunkID != 100 {
		t.Fatalf("top hit = %+v, want the unsupported text top hit when support is at rank 11", got)
	}
}

func TestFuseHonoursLimit(t *testing.T) {
	vector := []domain.SearchHit{{ChunkID: 1}, {ChunkID: 2}, {ChunkID: 3}}
	got := app.Fuse(vector, nil, 2)
	if len(got) != 2 {
		t.Fatalf("results = %d, want 2", len(got))
	}
}

func TestSearchValidatesInput(t *testing.T) {
	s := &app.Search{Repo: testutil.NewFakeRepo(), Embedder: &embed.Fake{Dim: 8}}
	tenantID := uuid.New()
	zero := 0
	tooHigh := 51

	cases := []struct {
		name string
		req  app.SearchRequest
	}{
		{"empty query", app.SearchRequest{Query: "   "}},
		{"explicit zero limit", app.SearchRequest{Query: "x", Limit: &zero}},
		{"limit too high", app.SearchRequest{Query: "x", Limit: &tooHigh}},
		{"bad mode", app.SearchRequest{Query: "x", Mode: "semantic"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := s.Query(context.Background(), tenantID, tc.req)
			if !errors.Is(err, domain.ErrInvalid) {
				t.Fatalf("err = %v, want ErrInvalid", err)
			}
		})
	}
}

func TestSearchHybridUsesBothArms(t *testing.T) {
	repo := testutil.NewFakeRepo()
	repo.VectorHits = []domain.SearchHit{{ChunkID: 10, DocumentID: uuid.New(), Content: "vector hit"}}
	repo.TextHits = []domain.SearchHit{{ChunkID: 11, DocumentID: uuid.New(), Content: "text hit"}}
	s := &app.Search{Repo: repo, Embedder: &embed.Fake{Dim: 8}}

	hits, err := s.Query(context.Background(), uuid.New(), app.SearchRequest{Query: "invoice", Mode: app.ModeHybrid})
	if err != nil {
		t.Fatalf("Query: %v", err)
	}
	if len(hits) != 2 {
		t.Fatalf("hits = %d, want 2", len(hits))
	}
	if hits[0].ChunkID != 10 && hits[0].ChunkID != 11 {
		t.Fatalf("unexpected top hit %d", hits[0].ChunkID)
	}
}

type panicEmbedder struct{}

func (panicEmbedder) Embed(context.Context, []string) ([][]float32, error) {
	panic("embedder must not be called")
}

type usageEmbedder struct {
	vectors [][]float32
	tokens  int
}

func (usageEmbedder) Embed(context.Context, []string) ([][]float32, error) {
	panic("EmbedWithUsage must be used")
}

func (u usageEmbedder) EmbedWithUsage(context.Context, []string) ([][]float32, int, error) {
	return u.vectors, u.tokens, nil
}

type failingEmbedder struct{ err error }

func (f failingEmbedder) Embed(context.Context, []string) ([][]float32, error) {
	return nil, f.err
}

type retryingPanicEmbedder struct{}

func (retryingPanicEmbedder) Embed(context.Context, []string) ([][]float32, error) {
	panic("embedder must not be called")
}

func (retryingPanicEmbedder) Attempts() int {
	return 3
}

type retryingUsageEmbedder struct {
	usageEmbedder
}

func (retryingUsageEmbedder) Attempts() int {
	return 3
}

func TestSearchReservesForProviderRetryBudget(t *testing.T) {
	repo := testutil.NewFakeRepo()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              retryingPanicEmbedder{},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 20,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	_, err := s.Query(context.Background(), uuid.New(), app.SearchRequest{Query: "invoice"})
	if !errors.Is(err, domain.ErrAISpendCap) {
		t.Fatalf("err = %v, want ErrAISpendCap for a 21-micro retry reservation", err)
	}
}

func TestSearchSettlesRetryingEmbedderToReportedUsage(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              retryingUsageEmbedder{usageEmbedder{vectors: [][]float32{{0.1, 0.2}}, tokens: 2}},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 21,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(context.Background(), tenantID, app.SearchRequest{Query: "invoice"}); err != nil {
		t.Fatalf("Query: %v", err)
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 2 {
		t.Fatalf("spent microdollars = %d, want 2", got)
	}
}

func TestSearchRejectsWhenTheMonthlyAISpendCapIsReached(t *testing.T) {
	repo := testutil.NewFakeRepo()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              panicEmbedder{},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 0,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	_, err := s.Query(context.Background(), uuid.New(), app.SearchRequest{Query: "invoice"})
	if !errors.Is(err, domain.ErrAISpendCap) {
		t.Fatalf("err = %v, want ErrAISpendCap", err)
	}
}

func TestSearchSettlesEmbeddingSpendToTokenUsage(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              usageEmbedder{vectors: [][]float32{{0.1, 0.2}}, tokens: 2},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 100,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(context.Background(), tenantID, app.SearchRequest{Query: "invoice"}); err != nil {
		t.Fatalf("Query: %v", err)
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 2 {
		t.Fatalf("spent microdollars = %d, want 2", got)
	}
}

func TestSearchReleasesEmbeddingSpendWhenTheProviderFails(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              failingEmbedder{err: errors.New("provider down")},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 100,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(context.Background(), tenantID, app.SearchRequest{Query: "invoice"}); err == nil {
		t.Fatal("Query succeeded while the embedder failed")
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 0 {
		t.Fatalf("spent microdollars = %d, want 0 after provider failure", got)
	}
}

func TestSearchKeepsEmbeddingSpendOnPermanentProviderError(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              failingEmbedder{err: &embed.PermanentError{Err: errors.New("provider rejected the request")}},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 100,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(context.Background(), tenantID, app.SearchRequest{Query: "invoice"}); err == nil {
		t.Fatal("Query succeeded while the embedder failed")
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 7 {
		t.Fatalf("spent microdollars = %d, want the 7 reserved for the provider failure", got)
	}
}

func TestSearchKeepsEmbeddingSpendOnUnknownUsageError(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	s := &app.Search{
		Repo:                  repo,
		Embedder:              failingEmbedder{err: &embed.UnknownUsageError{Err: errors.New("provider response body was interrupted")}},
		Spend:                 repo,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 100,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(context.Background(), tenantID, app.SearchRequest{Query: "invoice"}); err == nil {
		t.Fatal("Query succeeded while the embedder failed")
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 7 {
		t.Fatalf("spent microdollars = %d, want the 7 reserved for unknown usage", got)
	}
}

type cancelingEmbedder struct {
	cancel context.CancelFunc
}

func (cancelingEmbedder) Embed(context.Context, []string) ([][]float32, error) {
	panic("EmbedWithUsage must be used")
}

func (c cancelingEmbedder) EmbedWithUsage(context.Context, []string) ([][]float32, int, error) {
	c.cancel()
	return [][]float32{{0.1, 0.2}}, 2, nil
}

type ctxCheckingSpend struct {
	repo      *testutil.FakeRepo
	settleErr error
}

func (c *ctxCheckingSpend) ReserveAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, amountMicros, capMicros int64) (bool, error) {
	return c.repo.ReserveAISpend(ctx, tenantID, periodStart, amountMicros, capMicros)
}

func (c *ctxCheckingSpend) SettleAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, reservedMicros, actualMicros int64) error {
	c.settleErr = ctx.Err()
	return c.repo.SettleAISpend(ctx, tenantID, periodStart, reservedMicros, actualMicros)
}

func TestSearchSettlesEmbeddingSpendAfterTheRequestContextIsCanceled(t *testing.T) {
	repo := testutil.NewFakeRepo()
	spend := &ctxCheckingSpend{repo: repo}
	tenantID := uuid.New()
	ctx, cancel := context.WithCancel(context.Background())
	s := &app.Search{
		Repo:                  repo,
		Embedder:              cancelingEmbedder{cancel: cancel},
		Spend:                 spend,
		EmbeddingPriceMicros:  1_000_000,
		AIMonthlyBudgetMicros: 100,
		Clock:                 func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) },
	}

	if _, err := s.Query(ctx, tenantID, app.SearchRequest{Query: "invoice"}); err != nil {
		t.Fatalf("Query: %v", err)
	}
	if spend.settleErr != nil {
		t.Fatalf("settle context error = %v, want a detached context", spend.settleErr)
	}
	if got := repo.AISpentFor(tenantID, time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)); got != 2 {
		t.Fatalf("spent microdollars = %d, want 2", got)
	}
}

func TestSearchTextModeSkipsTheEmbedder(t *testing.T) {
	repo := testutil.NewFakeRepo()
	repo.TextHits = []domain.SearchHit{{ChunkID: 5}}
	s := &app.Search{Repo: repo} // nil embedder would panic if used

	hits, err := s.Query(context.Background(), uuid.New(), app.SearchRequest{Query: "invoice", Mode: app.ModeText})
	if err != nil {
		t.Fatalf("Query: %v", err)
	}
	if len(hits) != 1 || hits[0].ChunkID != 5 {
		t.Fatalf("unexpected hits %+v", hits)
	}
}
