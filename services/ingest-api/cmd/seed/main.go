package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/config"
)

func main() {
	slug := flag.String("slug", "demo", "tenant slug")
	key := flag.String("key", "", "API key to register (generated when empty)")
	flag.Parse()

	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	dsn, _, err := config.LoadDatabase()
	if err != nil {
		logger.Error("configuration", "error", err)
		os.Exit(1)
	}
	resolvedKey, err := resolveAPIKey(*key, os.Getenv("SEED_API_KEY"))
	if err != nil {
		logger.Error("generate key", "error", err)
		os.Exit(1)
	}
	*key = resolvedKey

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		logger.Error("database", "error", err)
		os.Exit(1)
	}
	defer pool.Close()

	tx, err := pool.Begin(ctx)
	if err != nil {
		logger.Error("begin", "error", err)
		os.Exit(1)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	var tenantID uuid.UUID
	if err := tx.QueryRow(ctx,
		`INSERT INTO tenants (slug) VALUES ($1)
		 ON CONFLICT (slug) DO UPDATE SET slug = EXCLUDED.slug
		 RETURNING id`, *slug).Scan(&tenantID); err != nil {
		logger.Error("upsert tenant", "error", err)
		os.Exit(1)
	}

	hash := sha256.Sum256([]byte(*key))
	digest := hex.EncodeToString(hash[:])
	if _, err := tx.Exec(ctx,
		`INSERT INTO tenant_api_keys (key_hash, tenant_id) VALUES ($1, $2)
		 ON CONFLICT (key_hash) DO NOTHING`, digest, tenantID); err != nil {
		logger.Error("store key", "error", err)
		os.Exit(1)
	}
	if err := tx.Commit(ctx); err != nil {
		logger.Error("commit", "error", err)
		os.Exit(1)
	}

	fmt.Printf("tenant_id=%s\nslug=%s\napi_key=%s\n", tenantID, *slug, *key)
}

func resolveAPIKey(flagKey, envKey string) (string, error) {
	if flagKey != "" {
		return flagKey, nil
	}
	if envKey != "" {
		return envKey, nil
	}
	return randomKey()
}

func randomKey() (string, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return "sk_stratum_" + hex.EncodeToString(buf), nil
}
