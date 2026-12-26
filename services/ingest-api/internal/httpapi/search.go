package httpapi

import (
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/tenant"
)

type searchRequest struct {
	Query string `json:"query"`
	Limit *int   `json:"limit"`
	Mode  string `json:"mode"`
}

type ranks struct {
	Vector *int `json:"vector"`
	Text   *int `json:"text"`
}

type searchResult struct {
	ChunkID    int64     `json:"chunk_id"`
	DocumentID uuid.UUID `json:"document_id"`
	Content    string    `json:"content"`
	Score      float64   `json:"score"`
	Ranks      ranks     `json:"ranks"`
}

type searchResponse struct {
	Query   string         `json:"query"`
	Mode    string         `json:"mode"`
	Results []searchResult `json:"results"`
}

func (s *Server) search(w http.ResponseWriter, r *http.Request) {
	tenantID, _ := tenant.IDFrom(r.Context())
	var req searchRequest
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		writeProblem(w, http.StatusBadRequest, "invalid_json", "Invalid request body", "Send a JSON object with query, limit and mode.")
		return
	}

	started := time.Now()
	hits, err := s.Search.Query(r.Context(), tenantID, app.SearchRequest{
		Query: req.Query,
		Limit: req.Limit,
		Mode:  app.SearchMode(req.Mode),
	})
	if s.Metrics != nil {
		s.Metrics.SearchDuration.Observe(time.Since(started).Seconds())
	}
	if err != nil {
		if errors.Is(err, domain.ErrInvalid) {
			writeProblem(w, http.StatusBadRequest, "invalid_request", "Invalid request", err.Error())
			return
		}
		if errors.Is(err, domain.ErrAISpendCap) {
			writeProblem(w, http.StatusTooManyRequests, "ai_spend_cap_exceeded", "AI spend cap reached", "The tenant has reached its monthly AI spend cap.")
			return
		}
		s.log().Error("search", "error", err)
		writeProblem(w, http.StatusBadGateway, "search_unavailable", "Search unavailable", "The search backend did not answer.")
		return
	}

	out := searchResponse{Query: req.Query, Mode: req.Mode, Results: make([]searchResult, 0, len(hits))}
	if out.Mode == "" {
		out.Mode = string(app.ModeHybrid)
	}
	for _, hit := range hits {
		out.Results = append(out.Results, searchResult{
			ChunkID:    hit.ChunkID,
			DocumentID: hit.DocumentID,
			Content:    hit.Content,
			Score:      hit.Score,
			Ranks:      ranks{Vector: hit.VectorRank, Text: hit.TextRank},
		})
	}
	writeJSON(w, http.StatusOK, out)
}
