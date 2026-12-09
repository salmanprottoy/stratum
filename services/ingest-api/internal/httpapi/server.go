// Package httpapi is the transport adapter for the ingest and query API.
package httpapi

import (
	"context"
	"log/slog"
	"net/http"

	"github.com/go-chi/chi/v5"
	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
)

// Authenticator resolves an API key to a tenant. Unknown keys return
// domain.ErrNotFound.
type Authenticator interface {
	Authenticate(ctx context.Context, apiKey string) (uuid.UUID, error)
}

// Server holds the transport dependencies.
type Server struct {
	Docs           *app.Documents
	Search         *app.Search
	Auth           Authenticator
	Log            *slog.Logger
	Metrics        *telemetry.Metrics
	MaxUploadBytes int64
}

// Routes returns the HTTP handler tree.
func (s *Server) Routes() http.Handler {
	router := chi.NewRouter()
	router.Use(s.recoverer, s.correlation, s.tracing, s.logging)

	router.Get("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	router.Get("/readyz", func(w http.ResponseWriter, r *http.Request) {
		if err := s.Docs.Repo.Ping(r.Context()); err != nil {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "unavailable"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})

	router.Route("/v1", func(r chi.Router) {
		r.Use(s.authenticate)
		r.Post("/documents", s.createDocument)
		r.Get("/documents/{id}", s.getDocument)
		r.Post("/search", s.search)
	})
	return router
}
