package app_test

import (
	"context"
	"errors"
	"testing"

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

	cases := []struct {
		name string
		req  app.SearchRequest
	}{
		{"empty query", app.SearchRequest{Query: "   "}},
		{"limit too high", app.SearchRequest{Query: "x", Limit: 51}},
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
