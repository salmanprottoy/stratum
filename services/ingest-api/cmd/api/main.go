package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/config"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/embed"
	"github.com/stratum-project/stratum/services/ingest-api/internal/httpapi"
	"github.com/stratum-project/stratum/services/ingest-api/internal/storage"
	"github.com/stratum-project/stratum/services/ingest-api/internal/store"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	cfg, err := config.Load()
	if err != nil {
		logger.Error("configuration", "error", err)
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	shutdownTelemetry, err := telemetry.Setup(ctx, "stratum-ingest-api", cfg.OTLPEndpoint)
	if err != nil {
		logger.Error("telemetry", "error", err)
		os.Exit(1)
	}
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdownTelemetry(shutdownCtx)
	}()

	db, err := store.New(ctx, cfg.DatabaseURL)
	if err != nil {
		logger.Error("database", "error", err)
		os.Exit(1)
	}
	defer db.Close()

	blobs, err := storage.New(ctx, storage.Config{
		Backend:          cfg.StorageBackend,
		ConnectionString: cfg.StorageConnectionString,
		AccountURL:       cfg.StorageAccountURL,
		Container:        cfg.BlobContainer,
	})
	if err != nil {
		logger.Error("storage", "error", err)
		os.Exit(1)
	}

	embedder, err := embed.New(embed.Config{
		Provider: cfg.EmbeddingProvider,
		BaseURL:  cfg.EmbeddingBaseURL,
		APIKey:   cfg.EmbeddingAPIKey,
		Model:    cfg.EmbeddingModel,
		Dim:      cfg.EmbeddingDim,
	})
	if err != nil {
		logger.Error("embedder", "error", err)
		os.Exit(1)
	}

	metrics := telemetry.NewMetrics()
	metrics.RegisterPool(db.Pool())
	promServer := &http.Server{Addr: cfg.MetricsAddr, Handler: metrics.Handler(), ReadHeaderTimeout: 5 * time.Second}
	go func() {
		if err := promServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Error("metrics server", "error", err)
		}
	}()

	embeddingPrice := cfg.EmbeddingPriceMicros
	if cfg.EmbeddingProvider == "fake" {
		embeddingPrice = 0
	}
	server := &httpapi.Server{
		Docs: &app.Documents{
			Repo:           db,
			Blobs:          blobs,
			MaxUploadBytes: cfg.MaxUploadBytes,
			UploadQuota: domain.UploadQuota{
				MaxDocuments: cfg.TenantMaxDocuments,
				MaxBytes:     cfg.TenantMaxStorageBytes,
			},
		},
		Search: &app.Search{
			Repo:                  db,
			Embedder:              embedder,
			Spend:                 db,
			EmbeddingPriceMicros:  embeddingPrice,
			AIMonthlyBudgetMicros: cfg.AIMonthlyBudgetMicros,
		},
		Auth: db,
		Limiter: &app.RateLimiter{
			Store:    db,
			Requests: cfg.RateLimitRequests,
			Window:   cfg.RateLimitWindow,
		},
		Log:            logger,
		Metrics:        metrics,
		MaxUploadBytes: cfg.MaxUploadBytes,
	}

	httpServer := &http.Server{
		Addr:              cfg.HTTPAddr,
		Handler:           server.Routes(),
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       60 * time.Second,
		WriteTimeout:      60 * time.Second,
		IdleTimeout:       120 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		logger.Info("ingest api listening", "addr", cfg.HTTPAddr, "broker", cfg.BrokerBackend)
		if err := httpServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
	}()

	select {
	case <-ctx.Done():
		logger.Info("shutting down")
	case err := <-errCh:
		logger.Error("http server", "error", err)
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = httpServer.Shutdown(shutdownCtx)
	_ = promServer.Shutdown(shutdownCtx)
}
