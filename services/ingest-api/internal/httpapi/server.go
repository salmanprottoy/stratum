// Package httpapi is the transport adapter for the ingest and query API.
package httpapi

import (
	"context"
	"log/slog"
	"net/http"
	"strings"
	"time"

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
	Limiter        *app.RateLimiter
	Log            *slog.Logger
	Metrics        *telemetry.Metrics
	MaxUploadBytes int64
	// AuthMaxConcurrency bounds concurrent API-key lookups per replica so
	// unauthenticated traffic cannot occupy the whole database pool. Zero
	// uses the default of 4.
	AuthMaxConcurrency int
	// AuthWaitTimeout bounds how long a request waits for an API-key lookup
	// slot before it receives 429. Zero uses the default of 2 seconds.
	AuthWaitTimeout time.Duration
}

// Routes returns the HTTP handler tree.
func (s *Server) Routes() http.Handler {
	router := chi.NewRouter()
	router.Use(s.recoverer, s.correlation, s.tracing, s.logging)

	// Unmatched paths and methods must use the same problem+json shape as the
	// handlers. chi's defaults write plain text, which breaks API clients.
	router.NotFound(func(w http.ResponseWriter, _ *http.Request) {
		writeProblem(w, http.StatusNotFound, "not_found", "Not found", "No route matches this path.")
	})
	router.MethodNotAllowed(func(w http.ResponseWriter, r *http.Request) {
		if allow := allowedMethods(router, r); allow != "" {
			w.Header().Set("Allow", allow)
		}
		writeProblem(w, http.StatusMethodNotAllowed, "method_not_allowed", "Method not allowed",
			"This method is not supported for this path.")
	})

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

	authSlots := make(chan struct{}, s.authConcurrency())
	router.Route("/v1", func(r chi.Router) {
		r.Use(s.authenticate(authSlots), s.rateLimit)
		r.Get("/documents", s.listDocuments)
		r.Post("/documents", s.createDocument)
		r.Get("/documents/{id}", s.getDocument)
		r.Delete("/documents/{id}", s.deleteDocument)
		r.Post("/documents/{id}/retry", s.retryDocument)
		r.Post("/search", s.search)
	})
	return router
}

// allowedMethods lists the methods that the router accepts for the request
// path. RFC 9110 requires the Allow header on a 405 response.
func allowedMethods(mux *chi.Mux, r *http.Request) string {
	rctx := chi.RouteContext(r.Context())
	candidates := []string{
		http.MethodGet, http.MethodHead, http.MethodPost, http.MethodPut,
		http.MethodPatch, http.MethodDelete, http.MethodOptions,
	}
	allowed := make([]string, 0, len(candidates))
	for _, method := range candidates {
		if mux.Match(rctx, method, r.URL.Path) {
			allowed = append(allowed, method)
		}
	}
	return strings.Join(allowed, ", ")
}
