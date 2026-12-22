package app_test

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

func listDoc(tenantID uuid.UUID, id uuid.UUID, status domain.Status, createdAt time.Time, filename string) domain.Document {
	return domain.Document{
		ID:             id,
		TenantID:       tenantID,
		IdempotencyKey: "idem-" + id.String(),
		Filename:       filename,
		ContentType:    "application/pdf",
		ByteSize:       10,
		ContentSHA256:  strings.Repeat("a", 64),
		BlobURI:        "az://documents/" + tenantID.String() + "/" + id.String() + "/brief.pdf",
		Status:         status,
		ExtractedMeta:  []byte(`{}`),
		CreatedAt:      createdAt,
		UpdatedAt:      createdAt,
	}
}

func TestListDocumentsPaginatesNewestFirstAndIsTenantScoped(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	tenantA, tenantB := uuid.New(), uuid.New()
	base := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	first := listDoc(tenantA, uuid.New(), domain.StatusPending, base.Add(time.Minute), "first.pdf")
	second := listDoc(tenantA, uuid.New(), domain.StatusIndexed, base.Add(2*time.Minute), "second.pdf")
	third := listDoc(tenantA, uuid.New(), domain.StatusFailed, base.Add(3*time.Minute), "third.pdf")
	other := listDoc(tenantB, uuid.New(), domain.StatusPending, base.Add(4*time.Minute), "other.pdf")
	for _, doc := range []domain.Document{first, second, third, other} {
		repo.Seed(doc)
	}

	page, err := docs.List(context.Background(), tenantA, app.ListDocumentsRequest{Limit: 2})
	if err != nil {
		t.Fatalf("List first page: %v", err)
	}
	if len(page.Documents) != 2 {
		t.Fatalf("first page size = %d, want 2", len(page.Documents))
	}
	if page.Documents[0].ID != third.ID || page.Documents[1].ID != second.ID {
		t.Fatalf("first page order = %s, %s; want third, second", page.Documents[0].ID, page.Documents[1].ID)
	}
	if page.NextCursor == "" {
		t.Fatal("first page has no next cursor")
	}

	next, err := docs.List(context.Background(), tenantA, app.ListDocumentsRequest{Limit: 2, Cursor: page.NextCursor})
	if err != nil {
		t.Fatalf("List second page: %v", err)
	}
	if len(next.Documents) != 1 || next.Documents[0].ID != first.ID {
		t.Fatalf("second page = %+v, want only first", next.Documents)
	}
	if next.NextCursor != "" {
		t.Fatalf("last page next cursor = %q, want empty", next.NextCursor)
	}

	all, err := docs.List(context.Background(), tenantA, app.ListDocumentsRequest{})
	if err != nil {
		t.Fatalf("List all: %v", err)
	}
	if len(all.Documents) != 3 {
		t.Fatalf("tenant A documents = %d, want 3", len(all.Documents))
	}
	for _, doc := range all.Documents {
		if doc.TenantID != tenantA {
			t.Fatalf("list leaked tenant %s", doc.TenantID)
		}
	}
}

func TestListDocumentsFiltersByStatusAndUsesIDTieBreaker(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	tenantID := uuid.New()
	at := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	lowID := uuid.MustParse("00000000-0000-0000-0000-000000000001")
	highID := uuid.MustParse("00000000-0000-0000-0000-000000000002")
	low := listDoc(tenantID, lowID, domain.StatusFailed, at, "low.pdf")
	high := listDoc(tenantID, highID, domain.StatusFailed, at, "high.pdf")
	indexed := listDoc(tenantID, uuid.New(), domain.StatusIndexed, at.Add(time.Second), "indexed.pdf")
	for _, doc := range []domain.Document{low, high, indexed} {
		repo.Seed(doc)
	}

	page, err := docs.List(context.Background(), tenantID, app.ListDocumentsRequest{Status: domain.StatusFailed, Limit: 1})
	if err != nil {
		t.Fatalf("List failed first page: %v", err)
	}
	if len(page.Documents) != 1 || page.Documents[0].ID != highID {
		t.Fatalf("failed first page = %+v, want high ID first", page.Documents)
	}
	next, err := docs.List(context.Background(), tenantID, app.ListDocumentsRequest{Status: domain.StatusFailed, Limit: 1, Cursor: page.NextCursor})
	if err != nil {
		t.Fatalf("List failed second page: %v", err)
	}
	if len(next.Documents) != 1 || next.Documents[0].ID != lowID || next.NextCursor != "" {
		t.Fatalf("failed second page = %+v, want only low ID at end", next)
	}
	for _, wrongStatus := range []domain.Status{"", domain.StatusIndexed} {
		if _, err := docs.List(context.Background(), tenantID, app.ListDocumentsRequest{Status: wrongStatus, Limit: 1, Cursor: page.NextCursor}); !errors.Is(err, domain.ErrInvalid) {
			t.Fatalf("cursor reuse with status %q err = %v, want ErrInvalid", wrongStatus, err)
		}
	}
}

func TestListDocumentsDefaultsLimitAndValidatesQuery(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	tenantID := uuid.New()
	base := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	for i := 0; i < 25; i++ {
		repo.Seed(listDoc(tenantID, uuid.New(), domain.StatusPending, base.Add(time.Duration(i)*time.Second), "doc.pdf"))
	}
	page, err := docs.List(context.Background(), tenantID, app.ListDocumentsRequest{})
	if err != nil {
		t.Fatalf("List default: %v", err)
	}
	if len(page.Documents) != 20 || page.NextCursor == "" {
		t.Fatalf("default page = %d docs, cursor %q; want 20 docs and a cursor", len(page.Documents), page.NextCursor)
	}

	for name, req := range map[string]app.ListDocumentsRequest{
		"negative limit": {Limit: -1},
		"high limit":     {Limit: 101},
		"bad status":     {Status: domain.Status("BROKEN")},
		"bad cursor":     {Cursor: "not-a-cursor!"},
	} {
		if _, err := docs.List(context.Background(), tenantID, req); !errors.Is(err, domain.ErrInvalid) {
			t.Errorf("%s err = %v, want ErrInvalid", name, err)
		}
	}
}

func TestListDocumentsReturnsEmptyPage(t *testing.T) {
	docs, _, _ := newDocuments(t)
	page, err := docs.List(context.Background(), uuid.New(), app.ListDocumentsRequest{})
	if err != nil {
		t.Fatalf("List empty: %v", err)
	}
	if page.Documents == nil || len(page.Documents) != 0 || page.NextCursor != "" {
		t.Fatalf("empty page = %+v, want empty non-nil slice", page)
	}
}

func TestRetryFailedDocumentQueuesOutboxAndReturnsPending(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	now := time.Date(2026, 12, 22, 12, 30, 0, 0, time.UTC)
	docs.Clock = func() time.Time { return now }
	tenantID := uuid.New()
	createdAt := now.Add(-time.Hour)
	errCode := "pdf_parse_failed"
	doc := listDoc(tenantID, uuid.New(), domain.StatusFailed, createdAt, "broken.pdf")
	doc.ErrorCode = &errCode
	repo.Seed(doc)

	got, err := docs.Retry(context.Background(), tenantID, doc.ID, "corr-retry", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
	if err != nil {
		t.Fatalf("Retry: %v", err)
	}
	if got.Status != domain.StatusPending || got.ErrorCode != nil {
		t.Fatalf("retry result = %+v, want PENDING without error code", got)
	}
	if !got.UpdatedAt.Equal(now) {
		t.Fatalf("retry updated_at = %v, want %v", got.UpdatedAt, now)
	}
	if len(repo.Outbox) != 1 {
		t.Fatalf("outbox rows = %d, want 1", len(repo.Outbox))
	}
	ev := repo.Outbox[0]
	if ev.EventType != events.UploadedType || ev.TenantID != tenantID || ev.CorrelationID != "corr-retry" {
		t.Fatalf("outbox event = %+v", ev)
	}
	if ev.TraceParent != "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01" {
		t.Fatalf("traceparent = %q", ev.TraceParent)
	}
	if !ev.CreatedAt.Equal(now) {
		t.Fatalf("event created_at = %v, want %v", ev.CreatedAt, now)
	}
	var envelope events.Envelope
	if err := json.Unmarshal(ev.Payload, &envelope); err != nil {
		t.Fatalf("decode outbox envelope: %v", err)
	}
	if envelope.EventID != ev.ID.String() || envelope.EventType != events.UploadedType ||
		envelope.SchemaVersion != events.SchemaVersion || envelope.TenantID != tenantID.String() ||
		envelope.CorrelationID != "corr-retry" {
		t.Fatalf("envelope = %+v", envelope)
	}
	var payload events.UploadedPayload
	if err := json.Unmarshal(envelope.Payload, &payload); err != nil {
		t.Fatalf("decode outbox payload: %v", err)
	}
	if payload.DocumentID != doc.ID.String() || payload.BlobURI != doc.BlobURI ||
		payload.Filename != doc.Filename || payload.ContentType != doc.ContentType ||
		payload.ByteSize != doc.ByteSize || payload.ContentSHA256 != doc.ContentSHA256 {
		t.Fatalf("payload = %+v, document = %+v", payload, doc)
	}

	if _, err := docs.Retry(context.Background(), tenantID, doc.ID, "corr-retry-2", ""); !errors.Is(err, domain.ErrNotFailed) {
		t.Fatalf("second retry err = %v, want ErrNotFailed", err)
	}
	if len(repo.Outbox) != 1 {
		t.Fatalf("outbox rows after second retry = %d, want 1", len(repo.Outbox))
	}
	stored, err := repo.GetDocument(context.Background(), tenantID, doc.ID)
	if err != nil {
		t.Fatalf("Get after retry: %v", err)
	}
	if stored.Status != domain.StatusPending || stored.ErrorCode != nil {
		t.Fatalf("stored document = %+v, want PENDING without error code", stored)
	}
}

func TestRetryDocumentRejectsNonFailedStates(t *testing.T) {
	for _, status := range []domain.Status{
		domain.StatusPending,
		domain.StatusProcessing,
		domain.StatusIndexed,
	} {
		t.Run(string(status), func(t *testing.T) {
			docs, repo, _ := newDocuments(t)
			tenantID := uuid.New()
			doc := listDoc(tenantID, uuid.New(), status, time.Now().UTC(), "doc.pdf")
			repo.Seed(doc)
			if _, err := docs.Retry(context.Background(), tenantID, doc.ID, "corr", ""); !errors.Is(err, domain.ErrNotFailed) {
				t.Fatalf("Retry status %s err = %v, want ErrNotFailed", status, err)
			}
			if len(repo.Outbox) != 0 {
				t.Fatalf("outbox rows = %d, want 0", len(repo.Outbox))
			}
			stored, _ := repo.GetDocument(context.Background(), tenantID, doc.ID)
			if stored.Status != status {
				t.Fatalf("stored status = %s, want %s", stored.Status, status)
			}
		})
	}
}

func TestRetryDocumentIsTenantScopedAndPropagatesRepositoryErrors(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	tenantID, otherTenant := uuid.New(), uuid.New()
	doc := listDoc(tenantID, uuid.New(), domain.StatusFailed, time.Now().UTC(), "failed.pdf")
	repo.Seed(doc)

	if _, err := docs.Retry(context.Background(), otherTenant, doc.ID, "corr", ""); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("cross-tenant retry err = %v, want ErrNotFound", err)
	}
	if _, err := docs.Retry(context.Background(), tenantID, uuid.New(), "corr", ""); !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("missing retry err = %v, want ErrNotFound", err)
	}
	if len(repo.Outbox) != 0 {
		t.Fatalf("outbox rows = %d, want 0", len(repo.Outbox))
	}

	repo.RetryErr = errors.New("database unavailable")
	if _, err := docs.Retry(context.Background(), tenantID, doc.ID, "corr", ""); err == nil || !strings.Contains(err.Error(), "database unavailable") {
		t.Fatalf("repository error = %v, want wrapped database error", err)
	}
	if len(repo.Outbox) != 0 {
		t.Fatalf("outbox rows after repository error = %d, want 0", len(repo.Outbox))
	}
}
