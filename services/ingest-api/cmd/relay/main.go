package main

import (
	"context"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/config"
	"github.com/stratum-project/stratum/services/ingest-api/internal/outbox"
	"github.com/stratum-project/stratum/services/ingest-api/internal/store"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	cfg, err := config.LoadRelay()
	if err != nil {
		logger.Error("configuration", "error", err)
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	shutdownTelemetry, err := telemetry.Setup(ctx, "stratum-outbox-relay", cfg.OTLPEndpoint)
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

	publisher, err := broker.NewPublisher(broker.Options{
		Backend:         cfg.BrokerBackend,
		Brokers:         cfg.KafkaBrokers,
		Topic:           cfg.KafkaTopic,
		ServiceBusFQDN:  cfg.ServiceBusFQDN,
		ServiceBusQueue: cfg.ServiceBusQueue,
	})
	if err != nil {
		logger.Error("broker", "error", err)
		os.Exit(1)
	}
	defer func() { _ = publisher.Close() }()

	metrics := telemetry.NewMetrics()
	metrics.RegisterPool(db.Pool())
	metricsServer := telemetry.Serve(cfg.MetricsAddr, metrics, logger)
	defer metricsServer()

	relay := &outbox.Relay{
		Store:     &outbox.PGStore{Pool: db.Pool()},
		Publisher: publisher,
		BatchSize: cfg.RelayBatchSize,
		Interval:  cfg.RelayPollInterval,
		Retention: cfg.OutboxRetention,
		Log:       logger,
		Observer:  metrics,
	}
	logger.Info("relay started", "batch", cfg.RelayBatchSize, "interval", cfg.RelayPollInterval)
	if err := relay.Run(ctx); err != nil {
		logger.Error("relay stopped", "error", err)
		os.Exit(1)
	}
}
