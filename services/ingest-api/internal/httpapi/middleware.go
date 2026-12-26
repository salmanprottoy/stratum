package httpapi

import (
	"context"
	"errors"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/google/uuid"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
	"github.com/stratum-project/stratum/services/ingest-api/internal/tenant"
)

const (
	defaultAuthMaxConcurrency = 4
	defaultAuthWaitTimeout    = 2 * time.Second
)

var errAuthBusy = errors.New("authentication concurrency limit reached")

type correlationKey struct{}

type traceparentKey struct{}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(status int) {
	r.status = status
	r.ResponseWriter.WriteHeader(status)
}

func (r *statusRecorder) Write(b []byte) (int, error) {
	if r.status == 0 {
		r.status = http.StatusOK
	}
	return r.ResponseWriter.Write(b)
}

func correlationFrom(ctx context.Context) string {
	if v, ok := ctx.Value(correlationKey{}).(string); ok {
		return v
	}
	return ""
}

func traceparentFrom(ctx context.Context) string {
	if v, ok := ctx.Value(traceparentKey{}).(string); ok {
		return v
	}
	return ""
}

func withTraceparent(ctx context.Context, value string) context.Context {
	return context.WithValue(ctx, traceparentKey{}, value)
}

func (s *Server) correlation(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.Header.Get("X-Correlation-ID")
		if id == "" {
			id = r.Header.Get("X-Request-ID")
		}
		if id == "" {
			id = uuid.NewString()
		}
		if len(id) > 128 {
			id = id[:128]
		}
		w.Header().Set("X-Correlation-ID", id)
		ctx := context.WithValue(r.Context(), correlationKey{}, id)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func (s *Server) tracing(next http.Handler) http.Handler {
	tracer := otel.Tracer("stratum/ingest-api")
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := telemetry.ExtractTraceparent(r.Context(), r.Header.Get("traceparent"))
		ctx, span := tracer.Start(ctx, r.Method+" "+r.URL.Path,
			trace.WithSpanKind(trace.SpanKindServer))
		defer span.End()
		span.SetAttributes(
			attribute.String("http.request.method", r.Method),
			attribute.String("url.path", r.URL.Path),
			attribute.String("correlation_id", correlationFrom(ctx)),
		)
		recorder := &statusRecorder{ResponseWriter: w}
		next.ServeHTTP(recorder, r.WithContext(withTraceparent(ctx, telemetry.Traceparent(ctx))))
		if recorder.status >= 500 {
			span.SetStatus(codes.Error, http.StatusText(recorder.status))
		}
	})
}

func (s *Server) recoverer(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() {
			if rec := recover(); rec != nil {
				s.log().Error("panic recovered", "panic", rec, "path", r.URL.Path)
				writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The request could not be processed.")
			}
		}()
		next.ServeHTTP(w, r)
	})
}

func (s *Server) logging(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		recorder := &statusRecorder{ResponseWriter: w}
		next.ServeHTTP(recorder, r)
		if recorder.status == 0 {
			recorder.status = http.StatusOK
		}
		statusClass := statusClass(recorder.status)
		// The route pattern keeps the label bounded: /v1/documents/{id}, not one
		// series per document ID.
		route := chi.RouteContext(r.Context()).RoutePattern()
		if route == "" {
			route = "unmatched"
		}
		if s.Metrics != nil {
			if strings.HasPrefix(route, "/v1") {
				s.Metrics.IngestRequests.WithLabelValues(statusClass).Inc()
				s.Metrics.HTTPDuration.WithLabelValues(route, r.Method).Observe(time.Since(start).Seconds())
			}
		}
		s.log().Info("request",
			"method", r.Method,
			"path", r.URL.Path,
			"status", recorder.status,
			"duration_ms", time.Since(start).Milliseconds(),
			"correlation_id", correlationFrom(r.Context()),
		)
	})
}

func (s *Server) authConcurrency() int {
	if s.AuthMaxConcurrency > 0 {
		return s.AuthMaxConcurrency
	}
	return defaultAuthMaxConcurrency
}

func (s *Server) authenticate(slots chan struct{}) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			key := r.Header.Get("X-API-Key")
			if key == "" {
				if h := r.Header.Get("Authorization"); strings.HasPrefix(h, "Bearer ") {
					key = strings.TrimSpace(strings.TrimPrefix(h, "Bearer "))
				}
			}
			if key == "" {
				writeProblem(w, http.StatusUnauthorized, "unauthorized", "Unauthorized", "An API key is required.")
				return
			}
			tenantID, err := s.authenticateKey(r.Context(), slots, key)
			if err != nil {
				if errors.Is(err, domain.ErrNotFound) {
					writeProblem(w, http.StatusUnauthorized, "unauthorized", "Unauthorized", "The API key is not valid.")
					return
				}
				if errors.Is(err, errAuthBusy) {
					if s.Metrics != nil && s.Metrics.AuthOverloaded != nil {
						s.Metrics.AuthOverloaded.Inc()
					}
					w.Header().Set("Retry-After", "1")
					writeProblem(w, http.StatusTooManyRequests, "auth_overloaded", "Authentication overloaded", "Too many authentication checks are waiting. Retry shortly.")
					return
				}
				if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
					if r.Context().Err() != nil {
						// The client is gone; do not log or answer a canceled waiter.
						return
					}
					// The caller is still waiting; a canceled lookup is an internal error.
				}
				s.log().Error("authenticate", "error", err)
				writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "Authentication could not be checked.")
				return
			}
			next.ServeHTTP(w, r.WithContext(tenant.WithID(r.Context(), tenantID)))
		})
	}
}

// authenticateKey bounds concurrent database lookups so unauthenticated
// traffic cannot occupy the whole database pool. Callers beyond the limit
// wait briefly for a slot, then receive errAuthBusy instead of a lookup.
func (s *Server) authenticateKey(ctx context.Context, slots chan struct{}, key string) (uuid.UUID, error) {
	timeout := s.AuthWaitTimeout
	if timeout <= 0 {
		timeout = defaultAuthWaitTimeout
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case slots <- struct{}{}:
	case <-ctx.Done():
		return uuid.Nil, ctx.Err()
	case <-timer.C:
		return uuid.Nil, errAuthBusy
	}
	defer func() { <-slots }()
	return s.Auth.Authenticate(ctx, key)
}

func (s *Server) rateLimit(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.Limiter == nil {
			next.ServeHTTP(w, r)
			return
		}
		tenantID, ok := tenant.IDFrom(r.Context())
		if !ok {
			next.ServeHTTP(w, r)
			return
		}
		result, err := s.Limiter.Allow(r.Context(), tenantID)
		if err != nil {
			s.log().Error("rate limit", "error", err)
			writeProblem(w, http.StatusInternalServerError, "internal_error", "Internal error", "The request rate limit could not be checked.")
			return
		}
		if result.Limit > 0 {
			resetSeconds := int(math.Ceil(result.ResetAfter.Seconds()))
			if resetSeconds < 1 {
				resetSeconds = 1
			}
			w.Header().Set("RateLimit-Limit", strconv.Itoa(result.Limit))
			w.Header().Set("RateLimit-Remaining", strconv.Itoa(result.Remaining))
			w.Header().Set("RateLimit-Reset", strconv.Itoa(resetSeconds))
			if !result.Allowed {
				w.Header().Set("Retry-After", strconv.Itoa(resetSeconds))
				writeProblem(w, http.StatusTooManyRequests, "rate_limited", "Rate limit exceeded", "The tenant has exceeded its request rate limit. Retry later.")
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

func statusClass(status int) string {
	switch {
	case status >= 500:
		return "5xx"
	case status >= 400:
		return "4xx"
	case status >= 300:
		return "3xx"
	default:
		return "2xx"
	}
}

func (s *Server) log() *slog.Logger {
	if s.Log == nil {
		return slog.Default()
	}
	return s.Log
}
