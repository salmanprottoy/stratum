//go:build integration

package outbox_test

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/migrate"
	"github.com/stratum-project/stratum/services/ingest-api/internal/outbox"
)

type recordingPublisher struct {
	events []broker.Event
}

func (p *recordingPublisher) Publish(_ context.Context, events []broker.Event) error {
	p.events = append(p.events, events...)
	return nil
}

func (p *recordingPublisher) Close() error { return nil }

// TestTickDrainsRealOutboxRows catches encoding bugs that the fake store hides,
// specifically the uuid[] parameter in MarkPublished.
func TestTickDrainsRealOutboxRows(t *testing.T) {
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
	if _, err := migrate.Up(ctx, pool, "../../../../migrations"); err != nil {
		t.Fatalf("migrate: %v", err)
	}
	if _, err := pool.Exec(ctx, `TRUNCATE tenants CASCADE`); err != nil {
		t.Fatalf("truncate: %v", err)
	}

	tenantID := uuid.New()
	if _, err := pool.Exec(ctx,
		`INSERT INTO tenants (id, slug) VALUES ($1, $2)`, tenantID, "relay-"+tenantID.String()[:8]); err != nil {
		t.Fatalf("tenant: %v", err)
	}
	for i := 0; i < 2; i++ {
		docID := uuid.New()
		payload := `{"event_id":"` + uuid.NewString() + `","event_type":"document.uploaded.v1","schema_version":"1.0","tenant_id":"` +
			tenantID.String() + `","correlation_id":"corr","occurred_at":"2026-12-09T14:00:00Z","payload":{"document_id":"` +
			docID.String() + `","blob_uri":"az://documents/a.pdf","filename":"a.pdf","content_type":"application/pdf","byte_size":1,"content_sha256":"` +
			"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" + `"}}`
		if _, err := pool.Exec(ctx, `
			INSERT INTO outbox_events (id, tenant_id, event_type, correlation_id, trace_parent, payload, created_at)
			VALUES ($1, $2, 'document.uploaded.v1', 'corr', '', $3::jsonb, $4)`,
			uuid.New(), tenantID, payload, time.Now().UTC()); err != nil {
			t.Fatalf("outbox insert: %v", err)
		}
	}

	publisher := &recordingPublisher{}
	relay := &outbox.Relay{
		Store:     &outbox.PGStore{Pool: pool},
		Publisher: publisher,
		BatchSize: 10,
	}
	n, err := relay.Tick(ctx)
	if err != nil {
		t.Fatalf("Tick: %v", err)
	}
	if n != 2 || len(publisher.events) != 2 {
		t.Fatalf("published %d events, want 2", n)
	}

	var unpublished int64
	if err := pool.QueryRow(ctx,
		`SELECT count(*) FROM outbox_events WHERE published_at IS NULL`).Scan(&unpublished); err != nil {
		t.Fatalf("count: %v", err)
	}
	if unpublished != 0 {
		t.Fatalf("%d rows still unpublished; MarkPublished did not commit", unpublished)
	}
}
