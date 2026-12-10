//go:build integration

package store

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/embed"
	"github.com/stratum-project/stratum/services/ingest-api/internal/migrate"
)

func testDSN(t *testing.T) string {
	t.Helper()
	dsn := os.Getenv("TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("TEST_DATABASE_URL is not set; start docker compose to run integration tests")
	}
	return dsn
}

// resetPgBouncer closes PgBouncer's server connections so plans cached
// before a type-changing migration cannot break the next query. The store
// test calls this itself, so every entry point (make, CI, direct go test) is
// covered, not only the Makefile target.
func resetPgBouncer(ctx context.Context, dsn string) error {
	u, err := url.Parse(dsn)
	if err != nil {
		return err
	}
	db := strings.TrimPrefix(u.Path, "/")
	if db == "" {
		return fmt.Errorf("pgbouncer dsn has no database")
	}
	u.Path = "/pgbouncer"
	conn, err := pgx.Connect(ctx, u.String())
	if err != nil {
		return fmt.Errorf("connect pgbouncer admin: %w", err)
	}
	defer conn.Close(ctx)
	if _, err := conn.Exec(ctx, "RECONNECT "+db); err != nil {
		return fmt.Errorf("pgbouncer RECONNECT %s: %w", db, err)
	}
	return nil
}

func setup(t *testing.T) (context.Context, *Store, uuid.UUID, *pgxpool.Pool) {
	t.Helper()
	dsn := testDSN(t)
	ctx := context.Background()
	admin, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatalf("admin pool: %v", err)
	}
	t.Cleanup(admin.Close)

	if _, err := migrate.Up(ctx, admin, "../../../../migrations"); err != nil {
		t.Fatalf("migrate: %v", err)
	}
	if _, err := admin.Exec(ctx, `TRUNCATE tenants CASCADE`); err != nil {
		t.Fatalf("truncate: %v", err)
	}
	tenantID := uuid.New()
	if _, err := admin.Exec(ctx,
		`INSERT INTO tenants (id, slug) VALUES ($1, $2)`, tenantID, "tenant-"+tenantID.String()[:8]); err != nil {
		t.Fatalf("insert tenant: %v", err)
	}
	db, err := New(ctx, dsn)
	if err != nil {
		t.Fatalf("store: %v", err)
	}
	t.Cleanup(db.Close)
	return ctx, db, tenantID, admin
}

func sampleDocument(tenantID uuid.UUID, key string) domain.Document {
	now := time.Now().UTC()
	return domain.Document{
		ID:             uuid.New(),
		TenantID:       tenantID,
		IdempotencyKey: key,
		Filename:       "brief.pdf",
		ContentType:    "application/pdf",
		ByteSize:       10,
		ContentSHA256:  "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
		BlobURI:        "az://documents/x.pdf",
		Status:         domain.StatusPending,
		ExtractedMeta:  []byte(`{}`),
		CreatedAt:      now,
		UpdatedAt:      now,
	}
}

func sampleEvent(tenantID uuid.UUID) domain.OutboxEvent {
	return domain.OutboxEvent{
		ID:            uuid.New(),
		TenantID:      tenantID,
		EventType:     "document.uploaded.v1",
		CorrelationID: "corr-1",
		Payload:       []byte(`{"payload":{"document_id":"8a1c3f90-2d1a-4c32-a910-771122334455"}}`),
		CreatedAt:     time.Now().UTC(),
	}
}

func TestInsertDocumentAndOutboxIsAtomic(t *testing.T) {
	ctx, db, tenantID, _ := setup(t)
	doc := sampleDocument(tenantID, "idem-1")
	ev := sampleEvent(tenantID)

	if err := db.InsertDocumentWithOutbox(ctx, doc, ev); err != nil {
		t.Fatalf("insert: %v", err)
	}
	found, err := db.FindByIdempotencyKey(ctx, tenantID, "idem-1")
	if err != nil {
		t.Fatalf("find: %v", err)
	}
	if found.ID != doc.ID || found.Status != domain.StatusPending {
		t.Fatalf("found %+v", found)
	}

	duplicate := sampleDocument(tenantID, "idem-1")
	if err := db.InsertDocumentWithOutbox(ctx, duplicate, sampleEvent(tenantID)); !errors.Is(err, domain.ErrDuplicateKey) {
		t.Fatalf("duplicate err = %v, want ErrDuplicateKey", err)
	}
}

func TestGetDocumentHidesOtherTenants(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	doc := sampleDocument(tenantID, "idem-1")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID)); err != nil {
		t.Fatalf("insert: %v", err)
	}
	other := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, other, "other-"+other.String()[:8]); err != nil {
		t.Fatalf("insert other tenant: %v", err)
	}
	if _, err := db.GetDocument(ctx, other, doc.ID); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("cross-tenant err = %v, want ErrNotFound", err)
	}
}

func TestAuthenticateFindsTheTenantAndRejectsUnknownKeys(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	key := "sk_stratum_" + strings.Repeat("a", 64)
	sum := sha256.Sum256([]byte(key))
	if _, err := admin.Exec(ctx,
		`INSERT INTO tenant_api_keys (key_hash, tenant_id) VALUES ($1, $2)`,
		hex.EncodeToString(sum[:]), tenantID); err != nil {
		t.Fatalf("insert api key: %v", err)
	}

	got, err := db.Authenticate(ctx, key)
	if err != nil {
		t.Fatalf("authenticate: %v", err)
	}
	if got != tenantID {
		t.Fatalf("tenant = %s, want %s", got, tenantID)
	}

	if _, err := db.Authenticate(ctx, key+"x"); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("unknown key err = %v, want ErrNotFound", err)
	}
}

func TestDeleteDocumentRemovesChunksAndKeepsOutbox(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"invoice total"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	doc := sampleDocument(tenantID, "idem-delete")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID)); err != nil {
		t.Fatalf("insert: %v", err)
	}
	for i, content := range []string{"first chunk", "second chunk"} {
		if _, err := admin.Exec(ctx, `
			INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
			VALUES ($1, $2, $3, $4, $5::halfvec)`,
			tenantID, doc.ID, i, content, encodeHalfvec(vectors[0])); err != nil {
			t.Fatalf("insert chunk: %v", err)
		}
	}

	if err := db.DeleteDocument(ctx, tenantID, doc.ID); err != nil {
		t.Fatalf("delete: %v", err)
	}
	var documents, chunks, events int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM documents WHERE id = $1 AND tenant_id = $2`, doc.ID, tenantID).Scan(&documents); err != nil {
		t.Fatalf("count documents: %v", err)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM document_chunks WHERE document_id = $1`, doc.ID).Scan(&chunks); err != nil {
		t.Fatalf("count chunks: %v", err)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&events); err != nil {
		t.Fatalf("count outbox: %v", err)
	}
	if documents != 0 || chunks != 0 {
		t.Fatalf("documents = %d, chunks = %d, want 0 and 0", documents, chunks)
	}
	if events != 1 {
		t.Fatalf("outbox rows = %d, want 1 retained", events)
	}
	if err := db.DeleteDocument(ctx, tenantID, doc.ID); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("second delete err = %v, want ErrNotFound", err)
	}

	other := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, other, "other-"+other.String()[:8]); err != nil {
		t.Fatalf("insert other tenant: %v", err)
	}
	otherDoc := sampleDocument(other, "idem-other")
	if err := db.InsertDocumentWithOutbox(ctx, otherDoc, sampleEvent(other)); err != nil {
		t.Fatalf("insert other document: %v", err)
	}
	if err := db.DeleteDocument(ctx, tenantID, otherDoc.ID); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("cross-tenant delete err = %v, want ErrNotFound", err)
	}
	if _, err := db.GetDocument(ctx, other, otherDoc.ID); err != nil {
		t.Fatalf("other tenant document was removed: %v", err)
	}
}

func TestSearchIsTenantScoped(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"invoice total"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	doc := sampleDocument(tenantID, "idem-1")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID)); err != nil {
		t.Fatalf("insert: %v", err)
	}
	if _, err := admin.Exec(ctx, `
		INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
		VALUES ($1, $2, 0, 'the invoice total is forty two', $3::halfvec)`,
		tenantID, doc.ID, encodeHalfvec(vectors[0])); err != nil {
		t.Fatalf("insert chunk: %v", err)
	}

	other := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, other, "other-"+other.String()[:8]); err != nil {
		t.Fatalf("insert other tenant: %v", err)
	}
	otherDoc := sampleDocument(other, "idem-2")
	if err := db.InsertDocumentWithOutbox(ctx, otherDoc, sampleEvent(other)); err != nil {
		t.Fatalf("insert other doc: %v", err)
	}
	if _, err := admin.Exec(ctx, `
		INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
		VALUES ($1, $2, 0, 'the invoice total is ninety nine', $3::halfvec)`,
		other, otherDoc.ID, encodeHalfvec(vectors[0])); err != nil {
		t.Fatalf("insert other chunk: %v", err)
	}

	vectorHits, err := db.SearchVector(ctx, tenantID, vectors[0], 10)
	if err != nil {
		t.Fatalf("vector search: %v", err)
	}
	if len(vectorHits) != 1 || vectorHits[0].DocumentID != doc.ID {
		t.Fatalf("vector hits leaked or missing: %+v", vectorHits)
	}

	textHits, err := db.SearchText(ctx, tenantID, "invoice", 10)
	if err != nil {
		t.Fatalf("text search: %v", err)
	}
	if len(textHits) != 1 || textHits[0].DocumentID != doc.ID {
		t.Fatalf("text hits leaked or missing: %+v", textHits)
	}
}

func TestSearchThroughPgBouncer(t *testing.T) {
	dsn := os.Getenv("TEST_DATABASE_URL_PGBOUNCER")
	if dsn == "" {
		t.Skip("TEST_DATABASE_URL_PGBOUNCER is not set")
	}
	ctx, direct, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"invoice total"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}
	doc := sampleDocument(tenantID, "idem-pool")
	if err := direct.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID)); err != nil {
		t.Fatalf("insert: %v", err)
	}
	if _, err := admin.Exec(ctx, `
		INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
		VALUES ($1, $2, 0, 'the invoice total is forty two', $3::halfvec)`,
		tenantID, doc.ID, encodeHalfvec(vectors[0])); err != nil {
		t.Fatalf("insert chunk: %v", err)
	}

	if err := resetPgBouncer(ctx, dsn); err != nil {
		t.Fatalf("reset pgbouncer: %v", err)
	}
	pooled, err := New(ctx, dsn)
	if err != nil {
		t.Fatalf("store through pgbouncer: %v", err)
	}
	defer pooled.Close()
	if err := pooled.Ping(ctx); err != nil {
		t.Fatalf("ping through pgbouncer: %v", err)
	}

	textHits, err := pooled.SearchText(ctx, tenantID, "invoice", 10)
	if err != nil {
		t.Fatalf("text search through pgbouncer: %v", err)
	}
	if len(textHits) != 1 {
		t.Fatalf("text hits through pgbouncer = %d, want 1", len(textHits))
	}
	vectorHits, err := pooled.SearchVector(ctx, tenantID, vectors[0], 10)
	if err != nil {
		t.Fatalf("vector search through pgbouncer: %v", err)
	}
	if len(vectorHits) != 1 {
		t.Fatalf("vector hits through pgbouncer = %d, want 1", len(vectorHits))
	}
}
