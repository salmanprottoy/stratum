package telemetry

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"time"
)

// Serve starts the Prometheus endpoint and returns a shutdown function.
func Serve(addr string, metrics *Metrics, logger *slog.Logger) func() {
	server := &http.Server{Addr: addr, Handler: metrics.Handler(), ReadHeaderTimeout: 5 * time.Second}
	go func() {
		if err := server.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Error("metrics server", "error", err)
		}
	}()
	return func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = server.Shutdown(ctx)
	}
}
