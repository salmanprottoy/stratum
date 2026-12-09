package main

import (
	"context"
	"flag"
	"log/slog"
	"os"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/config"
	"github.com/stratum-project/stratum/services/ingest-api/internal/migrate"
)

func main() {
	down := flag.Bool("down", false, "revert all applied migrations")
	dir := flag.String("dir", "", "migrations directory (default from MIGRATIONS_DIR or ./migrations)")
	flag.Parse()

	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	dsn, defaultDir, err := config.LoadDatabase()
	if err != nil {
		logger.Error("configuration", "error", err)
		os.Exit(1)
	}
	if *dir == "" {
		*dir = defaultDir
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()

	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		logger.Error("database", "error", err)
		os.Exit(1)
	}
	defer pool.Close()

	if *down {
		reverted, err := migrate.Down(ctx, pool, *dir)
		if err != nil {
			logger.Error("migrations", "error", err)
			os.Exit(1)
		}
		logger.Info("migrations reverted", "versions", reverted)
		return
	}
	applied, err := migrate.Up(ctx, pool, *dir)
	if err != nil {
		logger.Error("migrations", "error", err)
		os.Exit(1)
	}
	logger.Info("migrations applied", "versions", applied)
}
