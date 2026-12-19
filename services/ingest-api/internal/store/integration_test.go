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
	"sync"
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

	if err := db.InsertDocumentWithOutbox(ctx, doc, ev, domain.UploadQuota{}); err != nil {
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
	if err := db.InsertDocumentWithOutbox(ctx, duplicate, sampleEvent(tenantID), domain.UploadQuota{}); !errors.Is(err, domain.ErrDuplicateKey) {
		t.Fatalf("duplicate err = %v, want ErrDuplicateKey", err)
	}
}

func TestGetDocumentHidesOtherTenants(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	doc := sampleDocument(tenantID, "idem-1")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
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
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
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
	if err := db.InsertDocumentWithOutbox(ctx, otherDoc, sampleEvent(other), domain.UploadQuota{}); err != nil {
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
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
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
	if err := db.InsertDocumentWithOutbox(ctx, otherDoc, sampleEvent(other), domain.UploadQuota{}); err != nil {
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

func TestSearchTextFindsNaturalLanguageQuestion(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"transactional outbox"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	doc := sampleDocument(tenantID, "idem-natural-language")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert: %v", err)
	}
	contents := []string{
		"The transactional outbox keeps a saved document and its event in sync if the process dies.",
		"The worker retries failed messages from the queue.",
		"Unrelated billing invoice total.",
		"A malformed PDF goes to documents.uploaded.v1.dlq and does not retry.",
	}
	for i, content := range contents {
		if _, err := admin.Exec(ctx, `
			INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
			VALUES ($1, $2, $3, $4, $5::halfvec)`,
			tenantID, doc.ID, i, content, encodeHalfvec(vectors[0])); err != nil {
			t.Fatalf("insert chunk: %v", err)
		}
	}

	question := "How does the system keep a saved document and its event from getting out of sync if the process dies?"
	hits, err := db.SearchText(ctx, tenantID, question, 10)
	if err != nil {
		t.Fatalf("natural-language search: %v", err)
	}
	if len(hits) == 0 || !strings.Contains(hits[0].Content, "transactional outbox") {
		t.Fatalf("natural-language top hit = %+v, want the transactional outbox chunk", hits)
	}

	keywordHits, err := db.SearchText(ctx, tenantID, "transactional outbox", 10)
	if err != nil {
		t.Fatalf("keyword search: %v", err)
	}
	if len(keywordHits) == 0 || !strings.Contains(keywordHits[0].Content, "transactional outbox") {
		t.Fatalf("keyword top hit = %+v, want the transactional outbox chunk", keywordHits)
	}

	stopWordHits, err := db.SearchText(ctx, tenantID, "the of and", 10)
	if err != nil {
		t.Fatalf("stop-word search: %v", err)
	}
	if len(stopWordHits) != 0 {
		t.Fatalf("stop-word hits = %+v, want none", stopWordHits)
	}

	eventHits, err := db.SearchText(ctx, tenantID, "documents.uploaded.v1.retry", 10)
	if err != nil {
		t.Fatalf("dotted event search: %v", err)
	}
	foundEvent := false
	for _, hit := range eventHits {
		if strings.Contains(hit.Content, "documents.uploaded.v1.dlq") {
			foundEvent = true
			break
		}
	}
	if !foundEvent {
		t.Fatalf("dotted event hits = %+v, want the dlq chunk", eventHits)
	}
}

func TestSearchTextRanksDottedAction(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"retry action"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	direct := sampleDocument(tenantID, "idem-dotted-direct")
	if err := db.InsertDocumentWithOutbox(ctx, direct, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert direct: %v", err)
	}
	decoy := sampleDocument(tenantID, "idem-dotted-decoy")
	if err := db.InsertDocumentWithOutbox(ctx, decoy, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert decoy: %v", err)
	}

	chunks := []struct {
		doc     uuid.UUID
		content string
	}{
		{direct.ID, "The consumer retry outcome schedules a transient failure. A retry keeps the same document and attempt count. Retry is not a dead letter."},
		{decoy.ID, "document document document document document retry"},
	}
	for i, chunk := range chunks {
		if _, err := admin.Exec(ctx, `
			INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
			VALUES ($1, $2, 0, $3, $4::halfvec)`,
			tenantID, chunk.doc, chunk.content, encodeHalfvec(vectors[0])); err != nil {
			t.Fatalf("insert chunk %d: %v", i, err)
		}
	}

	hits, err := db.SearchText(ctx, tenantID, "documents.uploaded.v1.retry", 10)
	if err != nil {
		t.Fatalf("dotted action search: %v", err)
	}
	if len(hits) == 0 || hits[0].DocumentID != direct.ID {
		t.Fatalf("dotted action top hit = %+v, want the direct retry explanation", hits)
	}

	trailingHits, err := db.SearchText(ctx, tenantID, "documents.uploaded.v1.retry what happens?", 10)
	if err != nil {
		t.Fatalf("dotted action with trailing words: %v", err)
	}
	if len(trailingHits) == 0 || trailingHits[0].DocumentID != direct.ID {
		t.Fatalf("dotted action with trailing words top hit = %+v, want the direct retry explanation", trailingHits)
	}

	sentenceHits, err := db.SearchText(ctx, tenantID, "How does the consumer retry work.", 10)
	if err != nil {
		t.Fatalf("sentence-period search: %v", err)
	}
	if len(sentenceHits) == 0 {
		t.Fatalf("sentence-period search returned no hits")
	}
}

func TestSearchTextMatchesStemmedLexeme(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"agreeing"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	doc := sampleDocument(tenantID, "idem-stemmed-lexeme")
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert: %v", err)
	}
	content := "They were agreeing on the plan."
	if _, err := admin.Exec(ctx, `
		INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
		VALUES ($1, $2, 0, $3, $4::halfvec)`,
		tenantID, doc.ID, content, encodeHalfvec(vectors[0])); err != nil {
		t.Fatalf("insert chunk: %v", err)
	}

	hits, err := db.SearchText(ctx, tenantID, "agreeing", 10)
	if err != nil {
		t.Fatalf("stemmed lexeme search: %v", err)
	}
	if len(hits) == 0 || !strings.Contains(hits[0].Content, "agreeing") {
		t.Fatalf("stemmed lexeme top hit = %+v, want the agreeing chunk", hits)
	}
}

func TestSearchVectorRecallsASmallTenantAmongMany(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	fake := &embed.Fake{Dim: 1536}
	vectors, err := fake.Embed(ctx, []string{"closest", "small tenant only"})
	if err != nil {
		t.Fatalf("embed: %v", err)
	}

	largeTenant := uuid.New()
	if _, err := admin.Exec(ctx,
		`INSERT INTO tenants (id, slug) VALUES ($1, $2)`, largeTenant, "large-"+largeTenant.String()[:8]); err != nil {
		t.Fatalf("insert large tenant: %v", err)
	}
	largeDoc := sampleDocument(largeTenant, "idem-large-tenant")
	if err := db.InsertDocumentWithOutbox(ctx, largeDoc, sampleEvent(largeTenant), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert large document: %v", err)
	}
	// The large tenant owns every nearest neighbour of the query. A plain
	// HNSW scan filtered after the fact cannot reach the small tenant's chunk.
	for i := 0; i < 200; i++ {
		if _, err := admin.Exec(ctx, `
			INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
			VALUES ($1, $2, $3, $4, $5::halfvec)`,
			largeTenant, largeDoc.ID, i, "large tenant chunk", encodeHalfvec(vectors[0])); err != nil {
			t.Fatalf("insert large chunk %d: %v", i, err)
		}
	}

	smallDoc := sampleDocument(tenantID, "idem-small-tenant")
	if err := db.InsertDocumentWithOutbox(ctx, smallDoc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert small document: %v", err)
	}
	if _, err := admin.Exec(ctx, `
		INSERT INTO document_chunks (tenant_id, document_id, chunk_index, content, embedding)
		VALUES ($1, $2, 0, $3, $4::halfvec)`,
		tenantID, smallDoc.ID, "small tenant chunk", encodeHalfvec(vectors[1])); err != nil {
		t.Fatalf("insert small chunk: %v", err)
	}

	hits, err := db.SearchVector(ctx, tenantID, vectors[0], 5)
	if err != nil {
		t.Fatalf("small tenant search: %v", err)
	}
	if len(hits) != 1 || hits[0].DocumentID != smallDoc.ID {
		t.Fatalf("small tenant hits = %+v, want only the small tenant chunk", hits)
	}
}

func TestHitRateLimitIsAtomicPerTenantAndWindow(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	other := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, other, "rate-"+other.String()[:8]); err != nil {
		t.Fatalf("insert other tenant: %v", err)
	}
	window := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)

	for want := 1; want <= 2; want++ {
		count, allowed, err := db.HitRateLimit(ctx, tenantID, window, 2)
		if err != nil {
			t.Fatalf("hit %d: %v", want, err)
		}
		if !allowed || count != want {
			t.Fatalf("hit %d = count %d allowed %v, want %d and true", want, count, allowed, want)
		}
	}
	if _, allowed, err := db.HitRateLimit(ctx, tenantID, window, 2); err != nil || allowed {
		t.Fatalf("third hit allowed = %v, err = %v, want false", allowed, err)
	}
	if _, allowed, err := db.HitRateLimit(ctx, other, window, 2); err != nil || !allowed {
		t.Fatalf("other tenant allowed = %v, err = %v, want true", allowed, err)
	}
	if _, allowed, err := db.HitRateLimit(ctx, tenantID, window.Add(time.Minute), 2); err != nil || !allowed {
		t.Fatalf("next window allowed = %v, err = %v, want true", allowed, err)
	}
}

func TestHitRateLimitDoesNotResetANewerWindow(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	newer := time.Date(2026, 12, 19, 12, 1, 0, 0, time.UTC)
	older := newer.Add(-time.Minute)
	for want := 1; want <= 2; want++ {
		count, allowed, err := db.HitRateLimit(ctx, tenantID, newer, 2)
		if err != nil || !allowed || count != want {
			t.Fatalf("newer hit %d = %d, %v, %v", want, count, allowed, err)
		}
	}
	if _, allowed, err := db.HitRateLimit(ctx, tenantID, older, 2); err != nil || allowed {
		t.Fatalf("older window = allowed %v, err %v, want denied", allowed, err)
	}
	if _, allowed, err := db.HitRateLimit(ctx, tenantID, newer, 2); err != nil || allowed {
		t.Fatalf("newer window after stale hit = allowed %v, err %v, want still denied", allowed, err)
	}
	var windowStart time.Time
	var count int
	if err := admin.QueryRow(ctx, `SELECT window_start, request_count FROM tenant_rate_limit_state WHERE tenant_id = $1`, tenantID).Scan(&windowStart, &count); err != nil {
		t.Fatalf("read rate state: %v", err)
	}
	if !windowStart.Equal(newer) || count != 2 {
		t.Fatalf("stored state = %v/%d, want %v/2", windowStart, count, newer)
	}
}

func TestHitRateLimitAllowsOnlyTheLimitUnderConcurrency(t *testing.T) {
	ctx, db, tenantID, _ := setup(t)
	window := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	var wg sync.WaitGroup
	results := make(chan bool, 10)
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, allowed, err := db.HitRateLimit(ctx, tenantID, window, 3)
			if err != nil {
				t.Errorf("HitRateLimit: %v", err)
				return
			}
			results <- allowed
		}()
	}
	wg.Wait()
	close(results)
	allowed := 0
	for ok := range results {
		if ok {
			allowed++
		}
	}
	if allowed != 3 {
		t.Fatalf("allowed = %d, want 3", allowed)
	}
}

func TestInsertDocumentEnforcesTheTenantDocumentQuota(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	quota := domain.UploadQuota{MaxDocuments: 1, MaxBytes: 100}
	first := sampleDocument(tenantID, "idem-quota-1")
	first.ByteSize = 10
	if err := db.InsertDocumentWithOutbox(ctx, first, sampleEvent(tenantID), quota); err != nil {
		t.Fatalf("first insert: %v", err)
	}
	second := sampleDocument(tenantID, "idem-quota-2")
	second.ByteSize = 10
	if err := db.InsertDocumentWithOutbox(ctx, second, sampleEvent(tenantID), quota); !errors.Is(err, domain.ErrUploadQuota) {
		t.Fatalf("second insert err = %v, want ErrUploadQuota", err)
	}
	var documents, events int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM documents WHERE tenant_id = $1`, tenantID).Scan(&documents); err != nil {
		t.Fatalf("count documents: %v", err)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&events); err != nil {
		t.Fatalf("count outbox: %v", err)
	}
	if documents != 1 || events != 1 {
		t.Fatalf("documents = %d, outbox = %d, want 1 and 1", documents, events)
	}

	other := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, other, "quota-"+other.String()[:8]); err != nil {
		t.Fatalf("insert other tenant: %v", err)
	}
	otherDoc := sampleDocument(other, "idem-quota-other")
	if err := db.InsertDocumentWithOutbox(ctx, otherDoc, sampleEvent(other), quota); err != nil {
		t.Fatalf("other tenant insert: %v", err)
	}

	if err := db.DeleteDocument(ctx, tenantID, first.ID); err != nil {
		t.Fatalf("delete first: %v", err)
	}
	if err := db.InsertDocumentWithOutbox(ctx, second, sampleEvent(tenantID), quota); err != nil {
		t.Fatalf("insert after delete: %v", err)
	}
}

func TestInsertDocumentEnforcesTheTenantByteQuota(t *testing.T) {
	ctx, db, tenantID, _ := setup(t)
	quota := domain.UploadQuota{MaxBytes: 15}
	first := sampleDocument(tenantID, "idem-bytes-1")
	first.ByteSize = 10
	if err := db.InsertDocumentWithOutbox(ctx, first, sampleEvent(tenantID), quota); err != nil {
		t.Fatalf("first insert: %v", err)
	}
	second := sampleDocument(tenantID, "idem-bytes-2")
	second.ByteSize = 6
	if err := db.InsertDocumentWithOutbox(ctx, second, sampleEvent(tenantID), quota); !errors.Is(err, domain.ErrUploadQuota) {
		t.Fatalf("second insert err = %v, want ErrUploadQuota", err)
	}
	third := sampleDocument(tenantID, "idem-bytes-3")
	third.ByteSize = 5
	if err := db.InsertDocumentWithOutbox(ctx, third, sampleEvent(tenantID), quota); err != nil {
		t.Fatalf("insert at exact byte quota: %v", err)
	}
}

func TestInsertDocumentReplaysAnExistingKeyWhenTheQuotaIsFull(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	quota := domain.UploadQuota{MaxDocuments: 1}
	first := sampleDocument(tenantID, "idem-quota-replay")
	first.ByteSize = 10
	if err := db.InsertDocumentWithOutbox(ctx, first, sampleEvent(tenantID), quota); err != nil {
		t.Fatalf("first insert: %v", err)
	}
	replay := sampleDocument(tenantID, "idem-quota-replay")
	replay.ByteSize = 10
	if err := db.InsertDocumentWithOutbox(ctx, replay, sampleEvent(tenantID), quota); !errors.Is(err, domain.ErrDuplicateKey) {
		t.Fatalf("replay insert err = %v, want ErrDuplicateKey", err)
	}
	var documents int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM documents WHERE tenant_id = $1`, tenantID).Scan(&documents); err != nil {
		t.Fatalf("count documents: %v", err)
	}
	if documents != 1 {
		t.Fatalf("documents = %d, want 1", documents)
	}
}

func TestAISpendFirstReservationEnforcesTheMonthlyCap(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	period := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period, 1, 0); err != nil || allowed {
		t.Fatalf("zero-cap first reservation = %v, %v, want false", allowed, err)
	}
	over := period.AddDate(0, 1, 0)
	if allowed, err := db.ReserveAISpend(ctx, tenantID, over, 101, 100); err != nil || allowed {
		t.Fatalf("oversized first reservation = %v, %v, want false", allowed, err)
	}
	var rejected int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM tenant_ai_spend WHERE tenant_id = $1 AND period_start = ANY($2::date[])`, tenantID, []string{"2027-01-01", "2027-02-01"}).Scan(&rejected); err != nil {
		t.Fatalf("count rejected spend rows: %v", err)
	}
	if rejected != 0 {
		t.Fatalf("rejected reservations inserted %d rows, want 0", rejected)
	}
	exact := over.AddDate(0, 1, 0)
	if allowed, err := db.ReserveAISpend(ctx, tenantID, exact, 100, 100); err != nil || !allowed {
		t.Fatalf("exact-cap first reservation = %v, %v, want true", allowed, err)
	}
	if allowed, err := db.ReserveAISpend(ctx, tenantID, exact, 1, 100); err != nil || allowed {
		t.Fatalf("reservation over exact cap = %v, %v, want false", allowed, err)
	}
}

func TestAISpendReservationsRespectTheMonthlyCap(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	period := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period, 60, 100); err != nil || !allowed {
		t.Fatalf("reserve 60 = %v, %v, want true", allowed, err)
	}
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period, 50, 100); err != nil || allowed {
		t.Fatalf("reserve 50 over cap = %v, %v, want false", allowed, err)
	}
	if err := db.SettleAISpend(ctx, tenantID, period, 60, 20); err != nil {
		t.Fatalf("settle: %v", err)
	}
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period, 80, 100); err != nil || !allowed {
		t.Fatalf("reserve 80 after refund = %v, %v, want true", allowed, err)
	}
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period, 1, 100); err != nil || allowed {
		t.Fatalf("reserve over cap = %v, %v, want false", allowed, err)
	}
	var spent int64
	if err := admin.QueryRow(ctx, `
		SELECT spent_microdollars FROM tenant_ai_spend
		 WHERE tenant_id = $1 AND period_start = $2::date`, tenantID, "2026-12-01").Scan(&spent); err != nil {
		t.Fatalf("read spend: %v", err)
	}
	if spent != 100 {
		t.Fatalf("spent = %d, want 100", spent)
	}
	if allowed, err := db.ReserveAISpend(ctx, tenantID, period.AddDate(0, 1, 0), 100, 100); err != nil || !allowed {
		t.Fatalf("next month = %v, %v, want true", allowed, err)
	}
}

func TestAISpendConcurrentReservationsNeverExceedTheCap(t *testing.T) {
	ctx, db, tenantID, _ := setup(t)
	period := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	var wg sync.WaitGroup
	results := make(chan bool, 10)
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			allowed, err := db.ReserveAISpend(ctx, tenantID, period, 30, 100)
			if err != nil {
				t.Errorf("ReserveAISpend: %v", err)
				return
			}
			results <- allowed
		}()
	}
	wg.Wait()
	close(results)
	allowed := 0
	for ok := range results {
		if ok {
			allowed++
		}
	}
	if allowed != 3 {
		t.Fatalf("allowed = %d, want 3", allowed)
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
	if err := direct.InsertDocumentWithOutbox(ctx, doc, sampleEvent(tenantID), domain.UploadQuota{}); err != nil {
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
