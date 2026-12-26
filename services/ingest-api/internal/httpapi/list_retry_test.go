package httpapi_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

func (h *harness) listDocuments(t *testing.T, apiKey, rawQuery string) *http.Response {
	t.Helper()
	target := h.server.URL + "/v1/documents"
	if rawQuery != "" {
		target += "?" + rawQuery
	}
	req, err := http.NewRequest(http.MethodGet, target, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	return resp
}

func (h *harness) retryDocument(t *testing.T, apiKey, id string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, h.server.URL+"/v1/documents/"+id+"/retry", nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("retry: %v", err)
	}
	return resp
}

func seedHTTPDocument(tenantID uuid.UUID, status domain.Status, createdAt time.Time, filename string) domain.Document {
	var errCode *string
	if status == domain.StatusFailed {
		code := "pdf_parse_failed"
		errCode = &code
	}
	return domain.Document{
		ID:             uuid.New(),
		TenantID:       tenantID,
		IdempotencyKey: "idem-" + uuid.NewString(),
		Filename:       filename,
		ContentType:    "application/pdf",
		ByteSize:       10,
		ContentSHA256:  strings.Repeat("b", 64),
		BlobURI:        "az://documents/" + tenantID.String() + "/" + uuid.NewString() + "/" + filename,
		Status:         status,
		ErrorCode:      errCode,
		ExtractedMeta:  []byte(`{}`),
		CreatedAt:      createdAt,
		UpdatedAt:      createdAt,
	}
}

type documentListBody struct {
	Documents []struct {
		DocumentID    uuid.UUID       `json:"document_id"`
		Filename      string          `json:"filename"`
		Status        domain.Status   `json:"status"`
		ErrorCode     *string         `json:"error_code"`
		ExtractedMeta json.RawMessage `json:"extracted_meta"`
	} `json:"documents"`
	NextCursor json.RawMessage `json:"next_cursor"`
}

func TestListDocumentsIsTenantScopedAndPaginated(t *testing.T) {
	h := newHarness(t)
	base := time.Date(2026, 12, 22, 10, 0, 0, 0, time.UTC)
	a1 := seedHTTPDocument(h.tenantA, domain.StatusPending, base.Add(time.Minute), "a1.pdf")
	a2 := seedHTTPDocument(h.tenantA, domain.StatusFailed, base.Add(2*time.Minute), "a2.pdf")
	a3 := seedHTTPDocument(h.tenantA, domain.StatusIndexed, base.Add(3*time.Minute), "a3.pdf")
	b1 := seedHTTPDocument(h.tenantB, domain.StatusPending, base.Add(4*time.Minute), "b1.pdf")
	for _, doc := range []domain.Document{a1, a2, a3, b1} {
		h.repo.Seed(doc)
	}

	resp := h.listDocuments(t, "key-a", "limit=2")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("first page status = %d, want 200", resp.StatusCode)
	}
	page := decode[documentListBody](t, resp)
	if len(page.Documents) != 2 {
		t.Fatalf("first page size = %d, want 2", len(page.Documents))
	}
	if page.Documents[0].DocumentID != a3.ID || page.Documents[1].DocumentID != a2.ID {
		t.Fatalf("first page IDs = %s, %s; want a3, a2", page.Documents[0].DocumentID, page.Documents[1].DocumentID)
	}
	if page.Documents[1].Status != domain.StatusFailed || page.Documents[1].ErrorCode == nil || *page.Documents[1].ErrorCode != "pdf_parse_failed" {
		t.Fatalf("failed document fields = %+v", page.Documents[1])
	}
	if string(page.Documents[0].ExtractedMeta) != "{}" {
		t.Fatalf("extracted_meta = %s, want {}", page.Documents[0].ExtractedMeta)
	}
	var cursor string
	if err := json.Unmarshal(page.NextCursor, &cursor); err != nil || cursor == "" {
		t.Fatalf("first page next_cursor = %s, err %v", page.NextCursor, err)
	}

	resp = h.listDocuments(t, "key-a", "limit=2&cursor="+url.QueryEscape(cursor))
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("second page status = %d, want 200", resp.StatusCode)
	}
	second := decode[documentListBody](t, resp)
	if len(second.Documents) != 1 || second.Documents[0].DocumentID != a1.ID {
		t.Fatalf("second page = %+v, want only a1", second.Documents)
	}
	if string(second.NextCursor) != "null" {
		t.Fatalf("last page next_cursor = %s, want null", second.NextCursor)
	}

	resp = h.listDocuments(t, "key-a", "status=FAILED")
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("filtered list status = %d, want 200", resp.StatusCode)
	}
	filtered := decode[documentListBody](t, resp)
	if len(filtered.Documents) != 1 || filtered.Documents[0].DocumentID != a2.ID {
		t.Fatalf("filtered documents = %+v, want only a2", filtered.Documents)
	}
	for _, doc := range filtered.Documents {
		if doc.DocumentID == b1.ID {
			t.Fatal("list leaked another tenant's document")
		}
	}
}

func TestListDocumentsRejectsInvalidQueryAndRequiresAPIKey(t *testing.T) {
	h := newHarness(t)
	for _, query := range []string{
		"limit=0",
		"limit=101",
		"limit=abc",
		"status=BOGUS",
		"cursor=not-a-cursor!",
	} {
		resp := h.listDocuments(t, "key-a", query)
		assertProblem(t, resp, http.StatusBadRequest, "invalid_request")
	}

	assertProblem(t, h.listDocuments(t, "", ""), http.StatusUnauthorized, "unauthorized")

	req, _ := http.NewRequest(http.MethodDelete, h.server.URL+"/v1/documents", nil)
	req.Header.Set("X-API-Key", "key-a")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("wrong method: %v", err)
	}
	if allow := resp.Header.Get("Allow"); !strings.Contains(allow, "GET") || !strings.Contains(allow, "POST") {
		resp.Body.Close()
		t.Fatalf("Allow = %q, want GET and POST", allow)
	}
	assertProblem(t, resp, http.StatusMethodNotAllowed, "method_not_allowed")
}

func TestRetryDocumentQueuesNewEventAndReturnsPending(t *testing.T) {
	h := newHarness(t)
	doc := seedHTTPDocument(h.tenantA, domain.StatusFailed, time.Now().UTC(), "broken.pdf")
	h.repo.Seed(doc)

	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/documents/"+doc.ID.String()+"/retry", nil)
	req.Header.Set("X-API-Key", "key-a")
	req.Header.Set("X-Correlation-ID", "corr-http-retry")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("retry: %v", err)
	}
	if resp.StatusCode != http.StatusAccepted {
		resp.Body.Close()
		t.Fatalf("retry status = %d, want 202", resp.StatusCode)
	}
	body := decode[struct {
		DocumentID uuid.UUID     `json:"document_id"`
		Status     domain.Status `json:"status"`
	}](t, resp)
	if body.DocumentID != doc.ID || body.Status != domain.StatusPending {
		t.Fatalf("retry body = %+v, want PENDING document", body)
	}
	if len(h.repo.Outbox) != 1 {
		t.Fatalf("outbox rows = %d, want 1", len(h.repo.Outbox))
	}
	ev := h.repo.Outbox[0]
	if ev.EventType != events.UploadedType || ev.CorrelationID != "corr-http-retry" || ev.TenantID != h.tenantA {
		t.Fatalf("outbox event = %+v", ev)
	}
	var envelope events.Envelope
	if err := json.Unmarshal(ev.Payload, &envelope); err != nil {
		t.Fatalf("decode event payload: %v", err)
	}
	if envelope.EventType != events.UploadedType || envelope.TenantID != h.tenantA.String() {
		t.Fatalf("envelope = %+v", envelope)
	}

	resp = h.getDocument(t, "key-a", doc.ID.String())
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("get status = %d, want 200", resp.StatusCode)
	}
	got := decode[map[string]any](t, resp)
	if got["status"] != "PENDING" {
		t.Fatalf("status after retry = %v, want PENDING", got["status"])
	}
	if code, ok := got["error_code"]; ok && code != nil {
		t.Fatalf("error_code after retry = %v, want absent or null", code)
	}

	assertProblem(t, h.retryDocument(t, "key-a", doc.ID.String()), http.StatusConflict, "document_not_failed")
	if len(h.repo.Outbox) != 1 {
		t.Fatalf("outbox rows after second retry = %d, want 1", len(h.repo.Outbox))
	}
}

func TestRetryDocumentIsTenantScopedAndValidatesInput(t *testing.T) {
	h := newHarness(t)
	doc := seedHTTPDocument(h.tenantA, domain.StatusFailed, time.Now().UTC(), "broken.pdf")
	h.repo.Seed(doc)

	assertProblem(t, h.retryDocument(t, "key-b", doc.ID.String()), http.StatusNotFound, "not_found")
	assertProblem(t, h.retryDocument(t, "key-a", uuid.NewString()), http.StatusNotFound, "not_found")
	assertProblem(t, h.retryDocument(t, "key-a", "not-a-uuid"), http.StatusBadRequest, "invalid_id")
	assertProblem(t, h.retryDocument(t, "", doc.ID.String()), http.StatusUnauthorized, "unauthorized")
	if len(h.repo.Outbox) != 0 {
		t.Fatalf("outbox rows = %d, want 0", len(h.repo.Outbox))
	}
	stored, _ := h.repo.GetDocument(context.Background(), h.tenantA, doc.ID)
	if stored.Status != domain.StatusFailed {
		t.Fatalf("stored status = %s, want FAILED", stored.Status)
	}
}

func TestRetryDocumentRejectsNonFailedStates(t *testing.T) {
	for _, status := range []domain.Status{
		domain.StatusPending,
		domain.StatusProcessing,
		domain.StatusIndexed,
	} {
		t.Run(string(status), func(t *testing.T) {
			h := newHarness(t)
			doc := seedHTTPDocument(h.tenantA, status, time.Now().UTC(), "doc.pdf")
			h.repo.Seed(doc)
			assertProblem(t, h.retryDocument(t, "key-a", doc.ID.String()), http.StatusConflict, "document_not_failed")
			if len(h.repo.Outbox) != 0 {
				t.Fatalf("outbox rows = %d, want 0", len(h.repo.Outbox))
			}
		})
	}
}

func TestRetryDocumentReturns500OnRepositoryError(t *testing.T) {
	h := newHarness(t)
	doc := seedHTTPDocument(h.tenantA, domain.StatusFailed, time.Now().UTC(), "broken.pdf")
	h.repo.Seed(doc)
	h.repo.RetryErr = errors.New("database unavailable")
	assertProblem(t, h.retryDocument(t, "key-a", doc.ID.String()), http.StatusInternalServerError, "internal_error")
	if len(h.repo.Outbox) != 0 {
		t.Fatalf("outbox rows = %d, want 0", len(h.repo.Outbox))
	}
}
