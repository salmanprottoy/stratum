//go:build integration

package httpapi_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/httpapi"
	"github.com/stratum-project/stratum/services/ingest-api/internal/migrate"
	"github.com/stratum-project/stratum/services/ingest-api/internal/storage"
	"github.com/stratum-project/stratum/services/ingest-api/internal/store"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
)

func TestDocumentListAndRetryThroughHTTPAndStore(t *testing.T) {
	dsn := os.Getenv("TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("TEST_DATABASE_URL is not set; start docker compose to run integration tests")
	}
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

	tenantA, tenantB := uuid.New(), uuid.New()
	for _, tenantID := range []uuid.UUID{tenantA, tenantB} {
		if _, err := admin.Exec(ctx,
			`INSERT INTO tenants (id, slug) VALUES ($1, $2)`,
			tenantID, "http-"+tenantID.String()[:8]); err != nil {
			t.Fatalf("insert tenant: %v", err)
		}
	}
	insertKey := func(key string, tenantID uuid.UUID) {
		t.Helper()
		sum := sha256.Sum256([]byte(key))
		if _, err := admin.Exec(ctx,
			`INSERT INTO tenant_api_keys (key_hash, tenant_id) VALUES ($1, $2)`,
			hex.EncodeToString(sum[:]), tenantID); err != nil {
			t.Fatalf("insert api key: %v", err)
		}
	}
	insertKey("key-a", tenantA)
	insertKey("key-b", tenantB)

	base := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	insertDoc := func(tenantID uuid.UUID, id uuid.UUID, status domain.Status, errorCode *string, at time.Time, processingStarted *time.Time) {
		t.Helper()
		blobURI := fmt.Sprintf("az://documents/%s/%s/brief.pdf", tenantID, id)
		if _, err := admin.Exec(ctx, `
			INSERT INTO documents
				(id, tenant_id, idempotency_key, filename, content_type, byte_size,
				 content_sha256, blob_uri, status, error_code, processing_started_at,
				 created_at, updated_at)
			VALUES ($1, $2, $3, 'brief.pdf', 'application/pdf', 10, $4, $5, $6, $7, $8, $9, $9)`,
			id, tenantID, "idem-"+id.String(), strings.Repeat("a", 64), blobURI,
			string(status), errorCode, processingStarted, at); err != nil {
			t.Fatalf("insert document: %v", err)
		}
	}
	first := uuid.New()
	second := uuid.New()
	third := uuid.New()
	other := uuid.New()
	parseFailed := "pdf_parse_failed"
	started := base.Add(2 * time.Second)
	insertDoc(tenantA, first, domain.StatusPending, nil, base.Add(time.Second), nil)
	insertDoc(tenantA, second, domain.StatusFailed, &parseFailed, base.Add(2*time.Second), &started)
	insertDoc(tenantA, third, domain.StatusIndexed, nil, base.Add(3*time.Second), nil)
	insertDoc(tenantB, other, domain.StatusPending, nil, base.Add(4*time.Second), nil)

	db, err := store.New(ctx, dsn)
	if err != nil {
		t.Fatalf("store: %v", err)
	}
	t.Cleanup(db.Close)
	server := &httpapi.Server{
		Docs: &app.Documents{
			Repo:           db,
			Blobs:          storage.NewMemoryBlobStore("documents"),
			MaxUploadBytes: 1 << 20,
		},
		Auth:    db,
		Metrics: telemetry.NewMetrics(),
	}
	ts := httptest.NewServer(server.Routes())
	t.Cleanup(ts.Close)

	do := func(method, path, apiKey, correlationID string) *http.Response {
		t.Helper()
		req, err := http.NewRequest(method, ts.URL+path, nil)
		if err != nil {
			t.Fatalf("new request: %v", err)
		}
		if apiKey != "" {
			req.Header.Set("X-API-Key", apiKey)
		}
		if correlationID != "" {
			req.Header.Set("X-Correlation-ID", correlationID)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", method, path, err)
		}
		return resp
	}

	resp := do(http.MethodGet, "/v1/documents?limit=2", "key-a", "")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("first list status = %d, want 200", resp.StatusCode)
	}
	page := decode[documentListBody](t, resp)
	if len(page.Documents) != 2 || page.Documents[0].DocumentID != third || page.Documents[1].DocumentID != second {
		t.Fatalf("first page = %+v, want third then second", page.Documents)
	}
	var cursor string
	if err := json.Unmarshal(page.NextCursor, &cursor); err != nil || cursor == "" {
		t.Fatalf("first page next_cursor = %s, err %v", page.NextCursor, err)
	}

	resp = do(http.MethodGet, "/v1/documents?limit=2&cursor="+url.QueryEscape(cursor), "key-a", "")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("second list status = %d, want 200", resp.StatusCode)
	}
	next := decode[documentListBody](t, resp)
	if len(next.Documents) != 1 || next.Documents[0].DocumentID != first || string(next.NextCursor) != "null" {
		t.Fatalf("second page = %+v, next_cursor %s", next.Documents, next.NextCursor)
	}

	resp = do(http.MethodGet, "/v1/documents?status=FAILED", "key-a", "")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("filtered list status = %d, want 200", resp.StatusCode)
	}
	filtered := decode[documentListBody](t, resp)
	if len(filtered.Documents) != 1 || filtered.Documents[0].DocumentID != second ||
		filtered.Documents[0].ErrorCode == nil || *filtered.Documents[0].ErrorCode != parseFailed {
		t.Fatalf("filtered list = %+v, want failed second", filtered.Documents)
	}

	assertProblem(t,
		do(http.MethodGet, "/v1/documents?status=INDEXED&cursor="+url.QueryEscape(cursor), "key-a", ""),
		http.StatusBadRequest, "invalid_request")

	assertProblem(t,
		do(http.MethodPost, "/v1/documents/"+second.String()+"/retry", "key-b", ""),
		http.StatusNotFound, "not_found")

	resp = do(http.MethodPost, "/v1/documents/"+second.String()+"/retry", "key-a", "corr-integration-retry")
	if resp.StatusCode != http.StatusAccepted {
		resp.Body.Close()
		t.Fatalf("retry status = %d, want 202", resp.StatusCode)
	}
	retried := decode[struct {
		DocumentID uuid.UUID     `json:"document_id"`
		Status     domain.Status `json:"status"`
	}](t, resp)
	if retried.DocumentID != second || retried.Status != domain.StatusPending {
		t.Fatalf("retry body = %+v, want PENDING second", retried)
	}

	var status string
	var errorCode *string
	var processingStarted *time.Time
	if err := admin.QueryRow(ctx, `
		SELECT status, error_code, processing_started_at
		  FROM documents
		 WHERE tenant_id = $1 AND id = $2`, tenantA, second).
		Scan(&status, &errorCode, &processingStarted); err != nil {
		t.Fatalf("read retried document: %v", err)
	}
	if status != "PENDING" || errorCode != nil || processingStarted != nil {
		t.Fatalf("retried row = status %s, error_code %v, processing_started_at %v", status, errorCode, processingStarted)
	}
	var outboxCount int
	if err := admin.QueryRow(ctx, `
		SELECT count(*) FROM outbox_events
		 WHERE tenant_id = $1 AND payload->'payload'->>'document_id' = $2`,
		tenantA, second.String()).Scan(&outboxCount); err != nil {
		t.Fatalf("count retry outbox rows: %v", err)
	}
	if outboxCount != 1 {
		t.Fatalf("retry outbox rows = %d, want 1", outboxCount)
	}
	var eventType, correlationID, payloadEventType, payloadDocID string
	if err := admin.QueryRow(ctx, `
		SELECT event_type, correlation_id, payload->>'event_type', payload->'payload'->>'document_id'
		  FROM outbox_events
		 WHERE tenant_id = $1 AND payload->'payload'->>'document_id' = $2`,
		tenantA, second.String()).Scan(&eventType, &correlationID, &payloadEventType, &payloadDocID); err != nil {
		t.Fatalf("read retry outbox row: %v", err)
	}
	if eventType != "document.uploaded.v1" || payloadEventType != "document.uploaded.v1" ||
		correlationID != "corr-integration-retry" || payloadDocID != second.String() {
		t.Fatalf("retry outbox row = %s, %s, %s, %s", eventType, payloadEventType, correlationID, payloadDocID)
	}

	assertProblem(t,
		do(http.MethodPost, "/v1/documents/"+second.String()+"/retry", "key-a", ""),
		http.StatusConflict, "document_not_failed")

	resp = do(http.MethodGet, "/v1/documents", "key-b", "")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("other tenant list status = %d, want 200", resp.StatusCode)
	}
	otherPage := decode[documentListBody](t, resp)
	if len(otherPage.Documents) != 1 || otherPage.Documents[0].DocumentID != other || string(otherPage.NextCursor) != "null" {
		t.Fatalf("other tenant page = %+v, next_cursor %s", otherPage.Documents, otherPage.NextCursor)
	}
}
