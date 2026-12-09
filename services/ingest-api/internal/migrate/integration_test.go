//go:build integration

package migrate_test

import (
	"context"
	"os"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/migrate"
)

func TestUpDownUpIsReversible(t *testing.T) {
	dsn := os.Getenv("TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatalf("pool: %v", err)
	}
	defer pool.Close()

	dir := "../../../../migrations"
	if _, err := migrate.Up(ctx, pool, dir); err != nil {
		t.Fatalf("up: %v", err)
	}
	if !tableExists(t, pool, "documents") {
		t.Fatal("documents table missing after up")
	}
	if _, err := migrate.Down(ctx, pool, dir); err != nil {
		t.Fatalf("down: %v", err)
	}
	if tableExists(t, pool, "documents") {
		t.Fatal("documents table still present after down")
	}
	if _, err := migrate.Up(ctx, pool, dir); err != nil {
		t.Fatalf("up again: %v", err)
	}
	if !tableExists(t, pool, "document_chunks") {
		t.Fatal("document_chunks missing after second up")
	}
}

func tableExists(t *testing.T, pool *pgxpool.Pool, name string) bool {
	t.Helper()
	var exists bool
	err := pool.QueryRow(context.Background(), `
		SELECT EXISTS (
			SELECT 1 FROM information_schema.tables
			WHERE table_schema = 'public' AND table_name = $1
		)`, name).Scan(&exists)
	if err != nil {
		t.Fatalf("table exists: %v", err)
	}
	return exists
}
