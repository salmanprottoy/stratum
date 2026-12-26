//go:build integration

package store

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

func insertTenant(t *testing.T, ctx context.Context, admin *pgxpool.Pool, prefix string) uuid.UUID {
	t.Helper()
	id := uuid.New()
	if _, err := admin.Exec(ctx, `INSERT INTO tenants (id, slug) VALUES ($1, $2)`, id, prefix+"-"+id.String()[:8]); err != nil {
		t.Fatalf("insert tenant: %v", err)
	}
	return id
}

func stageDocument(t *testing.T, ctx context.Context, db *Store, admin *pgxpool.Pool, doc domain.Document, createdAt time.Time) domain.Document {
	t.Helper()
	if err := db.InsertDocumentWithOutbox(ctx, doc, sampleEvent(doc.TenantID), domain.UploadQuota{}); err != nil {
		t.Fatalf("insert document: %v", err)
	}
	if _, err := admin.Exec(ctx,
		`UPDATE documents SET created_at = $1, updated_at = $2 WHERE tenant_id = $3 AND id = $4`,
		createdAt, createdAt, doc.TenantID, doc.ID); err != nil {
		t.Fatalf("stage created_at: %v", err)
	}
	if doc.Status == domain.StatusFailed {
		if _, err := admin.Exec(ctx,
			`UPDATE documents SET error_code = 'pdf_parse_failed' WHERE tenant_id = $1 AND id = $2`,
			doc.TenantID, doc.ID); err != nil {
			t.Fatalf("stage failed error code: %v", err)
		}
		code := "pdf_parse_failed"
		doc.ErrorCode = &code
	}
	doc.CreatedAt = createdAt
	doc.UpdatedAt = createdAt
	return doc
}

func markFailed(t *testing.T, ctx context.Context, admin *pgxpool.Pool, tenantID, documentID uuid.UUID) {
	t.Helper()
	if _, err := admin.Exec(ctx, `
		UPDATE documents
		   SET status = 'FAILED', error_code = 'pdf_parse_failed', processing_started_at = NOW()
		 WHERE tenant_id = $1 AND id = $2`, tenantID, documentID); err != nil {
		t.Fatalf("mark failed: %v", err)
	}
}

func retryEvent(t *testing.T, doc domain.Document, correlationID, traceParent string) domain.OutboxEvent {
	t.Helper()
	now := time.Now().UTC()
	envelope, err := events.NewUploaded(
		uuid.NewString(),
		doc.TenantID.String(),
		correlationID,
		traceParent,
		now,
		events.UploadedPayload{
			DocumentID:    doc.ID.String(),
			BlobURI:       doc.BlobURI,
			Filename:      doc.Filename,
			ContentType:   doc.ContentType,
			ByteSize:      doc.ByteSize,
			ContentSHA256: doc.ContentSHA256,
		},
	)
	if err != nil {
		t.Fatalf("build retry envelope: %v", err)
	}
	payload, err := envelope.Marshal()
	if err != nil {
		t.Fatalf("marshal retry envelope: %v", err)
	}
	return domain.OutboxEvent{
		ID:            uuid.MustParse(envelope.EventID),
		TenantID:      doc.TenantID,
		EventType:     events.UploadedType,
		CorrelationID: correlationID,
		TraceParent:   traceParent,
		Payload:       payload,
		CreatedAt:     now,
	}
}

func TestListDocumentsPaginatesByTenantStatusAndCursor(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	other := insertTenant(t, ctx, admin, "other-list")
	base := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)

	makeDoc := func(tenant uuid.UUID, key string, status domain.Status, at time.Time) domain.Document {
		doc := sampleDocument(tenant, key)
		doc.Status = status
		return stageDocument(t, ctx, db, admin, doc, at)
	}
	d1 := makeDoc(tenantID, "list-1", domain.StatusPending, base.Add(time.Minute))
	d2 := makeDoc(tenantID, "list-2", domain.StatusFailed, base.Add(2*time.Minute))
	d3 := makeDoc(tenantID, "list-3", domain.StatusIndexed, base.Add(3*time.Minute))
	d4 := makeDoc(tenantID, "list-4", domain.StatusPending, base.Add(4*time.Minute))
	makeDoc(other, "list-other", domain.StatusPending, base.Add(10*time.Minute))

	first, err := db.ListDocuments(ctx, tenantID, domain.DocumentListFilter{Limit: 2})
	if err != nil {
		t.Fatalf("list first page: %v", err)
	}
	if len(first) != 2 || first[0].ID != d4.ID || first[1].ID != d3.ID {
		t.Fatalf("first page = %+v, want d4 then d3", first)
	}

	second, err := db.ListDocuments(ctx, tenantID, domain.DocumentListFilter{
		Limit:           2,
		BeforeCreatedAt: &first[1].CreatedAt,
		BeforeID:        &first[1].ID,
	})
	if err != nil {
		t.Fatalf("list second page: %v", err)
	}
	if len(second) != 2 || second[0].ID != d2.ID || second[1].ID != d1.ID {
		t.Fatalf("second page = %+v, want d2 then d1", second)
	}
	for _, doc := range append(first, second...) {
		if doc.TenantID != tenantID {
			t.Fatalf("list returned document for tenant %s", doc.TenantID)
		}
	}

	failed, err := db.ListDocuments(ctx, tenantID, domain.DocumentListFilter{Status: domain.StatusFailed, Limit: 10})
	if err != nil {
		t.Fatalf("list failed: %v", err)
	}
	if len(failed) != 1 || failed[0].ID != d2.ID || failed[0].ErrorCode == nil {
		t.Fatalf("failed list = %+v, want only d2 with error code", failed)
	}

	empty, err := db.ListDocuments(ctx, uuid.New(), domain.DocumentListFilter{Limit: 10})
	if err != nil {
		t.Fatalf("list empty tenant: %v", err)
	}
	if len(empty) != 0 {
		t.Fatalf("empty tenant list = %d docs, want 0", len(empty))
	}
}

func TestListDocumentsBreaksTimestampTiesByID(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	at := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	low := sampleDocument(tenantID, "tie-low")
	low.ID = uuid.MustParse("00000000-0000-0000-0000-000000000001")
	high := sampleDocument(tenantID, "tie-high")
	high.ID = uuid.MustParse("00000000-0000-0000-0000-000000000002")
	stageDocument(t, ctx, db, admin, low, at)
	stageDocument(t, ctx, db, admin, high, at)

	page, err := db.ListDocuments(ctx, tenantID, domain.DocumentListFilter{Limit: 10})
	if err != nil {
		t.Fatalf("list tied rows: %v", err)
	}
	if len(page) != 2 || page[0].ID != high.ID || page[1].ID != low.ID {
		t.Fatalf("tied order = %+v, want high ID then low ID", page)
	}
	next, err := db.ListDocuments(ctx, tenantID, domain.DocumentListFilter{
		Limit:           10,
		BeforeCreatedAt: &page[0].CreatedAt,
		BeforeID:        &page[0].ID,
	})
	if err != nil {
		t.Fatalf("list after tied cursor: %v", err)
	}
	if len(next) != 1 || next[0].ID != low.ID {
		t.Fatalf("next tied page = %+v, want only low ID", next)
	}
}

func TestRetryDocumentQueuesOutboxAtomicallyAndIsTenantScoped(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	other := insertTenant(t, ctx, admin, "other-retry")
	doc := sampleDocument(tenantID, "retry-doc")
	stageDocument(t, ctx, db, admin, doc, time.Now().UTC())
	markFailed(t, ctx, admin, tenantID, doc.ID)
	staleToken := uuid.New()
	if _, err := admin.Exec(ctx, `UPDATE documents SET claim_token = $3 WHERE tenant_id = $1 AND id = $2`, tenantID, doc.ID, staleToken); err != nil {
		t.Fatalf("seed claim_token: %v", err)
	}

	ev := retryEvent(t, doc, "corr-retry", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	crossEvent := ev
	crossEvent.TenantID = other
	if _, err := db.RetryDocumentWithOutbox(ctx, other, doc.ID, crossEvent); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("cross-tenant retry err = %v, want ErrNotFound", err)
	}
	var status string
	var outboxCount int
	if err := admin.QueryRow(ctx, `SELECT status FROM documents WHERE tenant_id = $1 AND id = $2`, tenantID, doc.ID).Scan(&status); err != nil {
		t.Fatalf("read status after cross-tenant retry: %v", err)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&outboxCount); err != nil {
		t.Fatalf("count outbox after cross-tenant retry: %v", err)
	}
	if status != "FAILED" || outboxCount != 1 {
		t.Fatalf("after cross-tenant retry: status = %s, outbox = %d; want FAILED and 1", status, outboxCount)
	}

	got, err := db.RetryDocumentWithOutbox(ctx, tenantID, doc.ID, ev)
	if err != nil {
		t.Fatalf("retry failed document: %v", err)
	}
	if got.Status != domain.StatusPending || got.ErrorCode != nil {
		t.Fatalf("retry result = %+v, want PENDING without error code", got)
	}
	var errCode *string
	var processingStarted *time.Time
	var claimToken *uuid.UUID
	if err := admin.QueryRow(ctx, `
		SELECT status, error_code, processing_started_at, claim_token
		  FROM documents
		 WHERE tenant_id = $1 AND id = $2`, tenantID, doc.ID).
		Scan(&status, &errCode, &processingStarted, &claimToken); err != nil {
		t.Fatalf("read row after retry: %v", err)
	}
	if status != "PENDING" || errCode != nil || processingStarted != nil || claimToken != nil {
		t.Fatalf("row after retry = status %s, error_code %v, processing_started_at %v, claim_token %v", status, errCode, processingStarted, claimToken)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&outboxCount); err != nil {
		t.Fatalf("count outbox after retry: %v", err)
	}
	if outboxCount != 2 {
		t.Fatalf("outbox rows after retry = %d, want 2", outboxCount)
	}
	var eventType, correlationID, traceParent, payloadDocID, payloadEventType string
	if err := admin.QueryRow(ctx, `
		SELECT event_type, correlation_id, trace_parent,
		       payload->'payload'->>'document_id', payload->>'event_type'
		  FROM outbox_events
		 WHERE tenant_id = $1 AND id = $2`, tenantID, ev.ID).
		Scan(&eventType, &correlationID, &traceParent, &payloadDocID, &payloadEventType); err != nil {
		t.Fatalf("read retry outbox row: %v", err)
	}
	if eventType != events.UploadedType || payloadEventType != events.UploadedType ||
		correlationID != "corr-retry" || traceParent != ev.TraceParent || payloadDocID != doc.ID.String() {
		t.Fatalf("retry outbox row = type %s, payload type %s, corr %s, trace %s, doc %s",
			eventType, payloadEventType, correlationID, traceParent, payloadDocID)
	}
	var payloadBlobURI, payloadContentSHA string
	var payloadByteSize int64
	if err := admin.QueryRow(ctx, `
		SELECT payload->'payload'->>'blob_uri',
		       payload->'payload'->>'content_sha256',
		       (payload->'payload'->>'byte_size')::bigint
		  FROM outbox_events
		 WHERE tenant_id = $1 AND id = $2`, tenantID, ev.ID).
		Scan(&payloadBlobURI, &payloadContentSHA, &payloadByteSize); err != nil {
		t.Fatalf("read retry payload: %v", err)
	}
	if payloadBlobURI != doc.BlobURI || payloadContentSHA != doc.ContentSHA256 || payloadByteSize != doc.ByteSize {
		t.Fatalf("retry payload = %s, %s, %d; want document fields", payloadBlobURI, payloadContentSHA, payloadByteSize)
	}

	second := retryEvent(t, doc, "corr-retry-2", "")
	if _, err := db.RetryDocumentWithOutbox(ctx, tenantID, doc.ID, second); !errors.Is(err, domain.ErrNotFailed) {
		t.Fatalf("second retry err = %v, want ErrNotFailed", err)
	}
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&outboxCount); err != nil {
		t.Fatalf("count outbox after second retry: %v", err)
	}
	if outboxCount != 2 {
		t.Fatalf("outbox rows after second retry = %d, want 2", outboxCount)
	}
}

func TestRetryDocumentRollsBackWhenOutboxInsertFails(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	doc := sampleDocument(tenantID, "retry-rollback")
	original := sampleEvent(tenantID)
	if err := db.InsertDocumentWithOutbox(ctx, doc, original, domain.UploadQuota{}); err != nil {
		t.Fatalf("insert: %v", err)
	}
	markFailed(t, ctx, admin, tenantID, doc.ID)

	ev := retryEvent(t, doc, "corr-rollback", "")
	ev.ID = original.ID
	if _, err := db.RetryDocumentWithOutbox(ctx, tenantID, doc.ID, ev); err == nil {
		t.Fatal("RetryDocumentWithOutbox succeeded with a duplicate outbox event ID")
	}
	var status string
	var errCode *string
	if err := admin.QueryRow(ctx, `SELECT status, error_code FROM documents WHERE tenant_id = $1 AND id = $2`, tenantID, doc.ID).Scan(&status, &errCode); err != nil {
		t.Fatalf("read document after rollback: %v", err)
	}
	if status != "FAILED" || errCode == nil || *errCode != "pdf_parse_failed" {
		t.Fatalf("document after rollback = %s/%v, want FAILED/pdf_parse_failed", status, errCode)
	}
	var outboxCount int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&outboxCount); err != nil {
		t.Fatalf("count outbox after rollback: %v", err)
	}
	if outboxCount != 1 {
		t.Fatalf("outbox rows after rollback = %d, want 1", outboxCount)
	}
}

func TestRetryDocumentIsAtomicUnderConcurrency(t *testing.T) {
	ctx, db, tenantID, admin := setup(t)
	doc := sampleDocument(tenantID, "retry-concurrent")
	stageDocument(t, ctx, db, admin, doc, time.Now().UTC())
	markFailed(t, ctx, admin, tenantID, doc.ID)

	results := make(chan error, 2)
	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		ev := retryEvent(t, doc, fmt.Sprintf("corr-%d", i), "")
		wg.Add(1)
		go func(ev domain.OutboxEvent) {
			defer wg.Done()
			_, err := db.RetryDocumentWithOutbox(ctx, tenantID, doc.ID, ev)
			results <- err
		}(ev)
	}
	wg.Wait()
	close(results)

	success, notFailed, otherErrs := 0, 0, 0
	var otherMessages []string
	for err := range results {
		switch {
		case err == nil:
			success++
		case errors.Is(err, domain.ErrNotFailed):
			notFailed++
		default:
			otherErrs++
			otherMessages = append(otherMessages, err.Error())
		}
	}
	if success != 1 || notFailed != 1 || otherErrs != 0 {
		t.Fatalf("concurrent retries = success %d, not_failed %d, other %d (%s); want 1, 1, 0",
			success, notFailed, otherErrs, strings.Join(otherMessages, "; "))
	}
	var outboxCount int
	if err := admin.QueryRow(ctx, `SELECT count(*) FROM outbox_events WHERE tenant_id = $1`, tenantID).Scan(&outboxCount); err != nil {
		t.Fatalf("count outbox after concurrent retries: %v", err)
	}
	if outboxCount != 2 {
		t.Fatalf("outbox rows after concurrent retries = %d, want 2", outboxCount)
	}
}
