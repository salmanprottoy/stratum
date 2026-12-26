package httpapi_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/textproto"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	promtestutil "github.com/prometheus/client_golang/prometheus/testutil"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/embed"
	"github.com/stratum-project/stratum/services/ingest-api/internal/httpapi"
	"github.com/stratum-project/stratum/services/ingest-api/internal/storage"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
	"github.com/stratum-project/stratum/services/ingest-api/internal/testutil"
)

type harness struct {
	server  *httptest.Server
	handler http.Handler
	repo    *testutil.FakeRepo
	blobs   *storage.MemoryBlobStore
	tenantA uuid.UUID
	tenantB uuid.UUID
}

type asyncResult struct {
	status int
	err    error
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	return newHarnessWith(t, nil)
}

func newHarnessWith(t *testing.T, configure func(*testutil.FakeRepo, *httpapi.Server)) *harness {
	t.Helper()
	repo := testutil.NewFakeRepo()
	blobs := storage.NewMemoryBlobStore("documents")
	tenantA := uuid.New()
	tenantB := uuid.New()
	repo.Keys["key-a"] = tenantA
	repo.Keys["key-b"] = tenantB

	server := &httpapi.Server{
		Docs: &app.Documents{
			Repo:           repo,
			Blobs:          blobs,
			MaxUploadBytes: 1 << 20,
		},
		Search:         &app.Search{Repo: repo, Embedder: &embed.Fake{Dim: 1536}},
		Auth:           repo,
		Metrics:        telemetry.NewMetrics(),
		MaxUploadBytes: 1 << 20,
	}
	if configure != nil {
		configure(repo, server)
	}
	handler := server.Routes()
	ts := httptest.NewServer(handler)
	t.Cleanup(ts.Close)
	return &harness{server: ts, handler: handler, repo: repo, blobs: blobs, tenantA: tenantA, tenantB: tenantB}
}

func multipartBody(t *testing.T, filename, contentType string, data []byte) (*bytes.Buffer, string) {
	t.Helper()
	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)
	header := make(textproto.MIMEHeader)
	header.Set("Content-Disposition", fmt.Sprintf(`form-data; name="file"; filename="%s"`, filename))
	header.Set("Content-Type", contentType)
	part, err := writer.CreatePart(header)
	if err != nil {
		t.Fatalf("create part: %v", err)
	}
	if _, err := part.Write(data); err != nil {
		t.Fatalf("write part: %v", err)
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("close writer: %v", err)
	}
	return &buf, writer.FormDataContentType()
}

func (h *harness) upload(t *testing.T, apiKey, idempotencyKey, filename string, data []byte) *http.Response {
	t.Helper()
	body, contentType := multipartBody(t, filename, "application/pdf", data)
	req, err := http.NewRequest(http.MethodPost, h.server.URL+"/v1/documents", body)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", contentType)
	req.Header.Set("X-API-Key", apiKey)
	if idempotencyKey != "" {
		req.Header.Set("Idempotency-Key", idempotencyKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	return resp
}

type gatedAuth struct {
	inner   httpapi.Authenticator
	entered chan struct{}
	release chan struct{}
	once    sync.Once
}

func newGatedAuth(t *testing.T, inner httpapi.Authenticator) *gatedAuth {
	t.Helper()
	g := &gatedAuth{
		inner:   inner,
		entered: make(chan struct{}, 16),
		release: make(chan struct{}),
	}
	t.Cleanup(g.open)
	return g
}

func (g *gatedAuth) open() {
	g.once.Do(func() { close(g.release) })
}

func (g *gatedAuth) Authenticate(ctx context.Context, key string) (uuid.UUID, error) {
	select {
	case g.entered <- struct{}{}:
	default:
	}
	<-g.release
	return g.inner.Authenticate(ctx, key)
}

func (h *harness) getDocument(t *testing.T, apiKey, id string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/"+id, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	return resp
}

func (h *harness) asyncGetDocument(t *testing.T, apiKey, id string) <-chan asyncResult {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/"+id, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("X-API-Key", apiKey)
	out := make(chan asyncResult, 1)
	go func() {
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			out <- asyncResult{err: err}
			return
		}
		resp.Body.Close()
		out <- asyncResult{status: resp.StatusCode}
	}()
	return out
}

func (h *harness) remove(t *testing.T, apiKey, id string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodDelete, h.server.URL+"/v1/documents/"+id, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("delete: %v", err)
	}
	return resp
}

func decode[T any](t *testing.T, resp *http.Response) T {
	t.Helper()
	defer resp.Body.Close()
	var out T
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatalf("decode: %v", err)
	}
	return out
}

func TestUploadRequiresAnAPIKey(t *testing.T) {
	h := newHarness(t)
	resp := h.upload(t, "", "idem-1", "a.pdf", []byte("%PDF-1.4"))
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", resp.StatusCode)
	}
}

func TestUnknownAPIKeyReturns401(t *testing.T) {
	h := newHarness(t)
	resp := h.upload(t, "not-a-key", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	assertProblem(t, resp, http.StatusUnauthorized, "unauthorized")
}

func TestUploadRequiresIdempotencyKey(t *testing.T) {
	h := newHarness(t)
	resp := h.upload(t, "key-a", "", "a.pdf", []byte("%PDF-1.4"))
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400", resp.StatusCode)
	}
}

func TestUploadThenReadDocument(t *testing.T) {
	h := newHarness(t)
	resp := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("status = %d, want 202", resp.StatusCode)
	}
	created := decode[struct {
		DocumentID uuid.UUID     `json:"document_id"`
		Status     domain.Status `json:"status"`
		Replayed   bool          `json:"replayed"`
	}](t, resp)
	if created.DocumentID == uuid.Nil || created.Status != domain.StatusPending || created.Replayed {
		t.Fatalf("unexpected response %+v", created)
	}
	if h.blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", h.blobs.ObjectCount())
	}

	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/"+created.DocumentID.String(), nil)
	req.Header.Set("X-API-Key", "key-a")
	got, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	if got.StatusCode != http.StatusOK {
		t.Fatalf("get status = %d, want 200", got.StatusCode)
	}
	doc := decode[map[string]any](t, got)
	if doc["status"] != "PENDING" {
		t.Fatalf("status = %v", doc["status"])
	}
	if _, ok := doc["extracted_meta"].(map[string]any); !ok {
		t.Fatalf("extracted_meta must be a JSON object, got %T", doc["extracted_meta"])
	}
}

func TestUploadReplayReturns200WithoutDuplicateRows(t *testing.T) {
	h := newHarness(t)
	first := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if first.StatusCode != http.StatusAccepted {
		t.Fatalf("first status = %d", first.StatusCode)
	}
	first.Body.Close()

	second := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if second.StatusCode != http.StatusOK {
		t.Fatalf("replay status = %d, want 200", second.StatusCode)
	}
	body := decode[map[string]any](t, second)
	if replayed, _ := body["replayed"].(bool); !replayed {
		t.Fatalf("replayed = %v", body["replayed"])
	}
	if len(h.repo.Outbox) != 1 {
		t.Fatalf("outbox rows = %d, want 1", len(h.repo.Outbox))
	}
	if h.blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", h.blobs.ObjectCount())
	}
}

func TestUploadRejectsKeyReuseWithDifferentBytes(t *testing.T) {
	h := newHarness(t)
	first := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 one"))
	first.Body.Close()

	second := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 two"))
	defer second.Body.Close()
	if second.StatusCode != http.StatusUnprocessableEntity {
		t.Fatalf("status = %d, want 422", second.StatusCode)
	}
}

func TestUploadRejectsUnsupportedMediaType(t *testing.T) {
	h := newHarness(t)
	body, contentType := multipartBody(t, "payload.exe", "application/octet-stream", []byte("MZ\x90\x00binary"))
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/documents", body)
	req.Header.Set("Content-Type", contentType)
	req.Header.Set("X-API-Key", "key-a")
	req.Header.Set("Idempotency-Key", "idem-1")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("upload: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusUnsupportedMediaType {
		t.Fatalf("status = %d, want 415", resp.StatusCode)
	}
}

func TestGetDocumentIsTenantScoped(t *testing.T) {
	h := newHarness(t)
	resp := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	created := decode[struct {
		DocumentID uuid.UUID `json:"document_id"`
	}](t, resp)

	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/"+created.DocumentID.String(), nil)
	req.Header.Set("X-API-Key", "key-b")
	got, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	defer got.Body.Close()
	if got.StatusCode != http.StatusNotFound {
		t.Fatalf("status = %d, want 404 for another tenant", got.StatusCode)
	}
}

func TestDeleteDocumentRemovesRowAndBlob(t *testing.T) {
	h := newHarness(t)
	created := decode[struct {
		DocumentID uuid.UUID `json:"document_id"`
	}](t, h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello")))
	if h.blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", h.blobs.ObjectCount())
	}

	resp := h.remove(t, "key-a", created.DocumentID.String())
	if resp.StatusCode != http.StatusNoContent {
		resp.Body.Close()
		t.Fatalf("status = %d, want 204", resp.StatusCode)
	}
	resp.Body.Close()
	if h.blobs.ObjectCount() != 0 {
		t.Fatalf("blobs = %d, want 0", h.blobs.ObjectCount())
	}
	if len(h.repo.Documents) != 0 {
		t.Fatalf("documents = %d, want 0", len(h.repo.Documents))
	}

	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/"+created.DocumentID.String(), nil)
	req.Header.Set("X-API-Key", "key-a")
	got, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	assertProblem(t, got, http.StatusNotFound, "not_found")

	assertProblem(t, h.remove(t, "key-a", created.DocumentID.String()), http.StatusNotFound, "not_found")
}

func TestDeleteDocumentIsTenantScoped(t *testing.T) {
	h := newHarness(t)
	created := decode[struct {
		DocumentID uuid.UUID `json:"document_id"`
	}](t, h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello")))

	assertProblem(t, h.remove(t, "key-b", created.DocumentID.String()), http.StatusNotFound, "not_found")
	if h.blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", h.blobs.ObjectCount())
	}
	if len(h.repo.Documents) != 1 {
		t.Fatalf("documents = %d, want 1", len(h.repo.Documents))
	}
}

func TestDeleteDocumentRejectsMalformedID(t *testing.T) {
	h := newHarness(t)
	assertProblem(t, h.remove(t, "key-a", "not-a-uuid"), http.StatusBadRequest, "invalid_id")
}

func TestDeleteDocumentRequiresAPIKey(t *testing.T) {
	h := newHarness(t)
	assertProblem(t, h.remove(t, "", uuid.NewString()), http.StatusUnauthorized, "unauthorized")
}

func TestGetDocumentRejectsMalformedID(t *testing.T) {
	h := newHarness(t)
	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/v1/documents/not-a-uuid", nil)
	req.Header.Set("X-API-Key", "key-a")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	assertProblem(t, resp, http.StatusBadRequest, "invalid_id")
}

func TestSearchReturnsFusedResults(t *testing.T) {
	h := newHarness(t)
	h.repo.VectorHits = []domain.SearchHit{{ChunkID: 1, DocumentID: uuid.New(), Content: "vector"}}
	h.repo.TextHits = []domain.SearchHit{{ChunkID: 1, DocumentID: uuid.New(), Content: "vector"}}

	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/search",
		strings.NewReader(`{"query":"invoice","limit":5}`))
	req.Header.Set("X-API-Key", "key-a")
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("search: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	body := decode[struct {
		Results []struct {
			ChunkID int64   `json:"chunk_id"`
			Score   float64 `json:"score"`
		} `json:"results"`
	}](t, resp)
	if len(body.Results) != 1 || body.Results[0].ChunkID != 1 || body.Results[0].Score <= 0 {
		t.Fatalf("unexpected results %+v", body.Results)
	}
}

func TestSearchRejectsEmptyQuery(t *testing.T) {
	h := newHarness(t)
	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/search", strings.NewReader(`{"query":""}`))
	req.Header.Set("X-API-Key", "key-a")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("search: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400", resp.StatusCode)
	}
}

func TestSearchRejectsExplicitZeroLimitAndDefaultsOmitted(t *testing.T) {
	h := newHarness(t)
	for i := int64(1); i <= 12; i++ {
		h.repo.VectorHits = append(h.repo.VectorHits, domain.SearchHit{ChunkID: i, DocumentID: uuid.New(), Content: "hit"})
	}

	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/search", strings.NewReader(`{"query":"hello","limit":0}`))
	req.Header.Set("X-API-Key", "key-a")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("search limit 0: %v", err)
	}
	assertProblem(t, resp, http.StatusBadRequest, "invalid_request")

	req, _ = http.NewRequest(http.MethodPost, h.server.URL+"/v1/search", strings.NewReader(`{"query":"hello"}`))
	req.Header.Set("X-API-Key", "key-a")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("search omitted limit: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	body := decode[struct {
		Results []struct {
			ChunkID int64 `json:"chunk_id"`
		} `json:"results"`
	}](t, resp)
	if len(body.Results) != 10 {
		t.Fatalf("omitted limit returned %d results, want 10", len(body.Results))
	}
}

func TestUploadLogsInternalErrorOn500(t *testing.T) {
	var buf bytes.Buffer
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, s *httpapi.Server) {
		repo.InsertErr = fmt.Errorf("db boom")
		s.Log = slog.New(slog.NewJSONHandler(&buf, nil))
	})
	resp := h.upload(t, "key-a", "idem-err", "doc.pdf", []byte("%PDF-1.4 hello"))
	assertProblem(t, resp, http.StatusInternalServerError, "internal_error")
	if !strings.Contains(buf.String(), "db boom") || !strings.Contains(buf.String(), "upload document") {
		t.Fatalf("expected upload 500 error in logs, got %s", buf.String())
	}
}

func TestReadyzReportsDatabaseFailure(t *testing.T) {
	h := newHarness(t)
	resp, err := http.Get(h.server.URL + "/readyz")
	if err != nil {
		t.Fatalf("readyz: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	resp.Body.Close()

	h.repo.PingErr = fmt.Errorf("database down")
	resp, err = http.Get(h.server.URL + "/readyz")
	if err != nil {
		t.Fatalf("readyz: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", resp.StatusCode)
	}
}

func TestCorrelationIDIsEchoed(t *testing.T) {
	h := newHarness(t)
	req, _ := http.NewRequest(http.MethodGet, h.server.URL+"/healthz", nil)
	req.Header.Set("X-Correlation-ID", "corr-123")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("healthz: %v", err)
	}
	defer resp.Body.Close()
	if got := resp.Header.Get("X-Correlation-ID"); got != "corr-123" {
		t.Fatalf("correlation header = %q", got)
	}
}

func TestHealthzReturnsOK(t *testing.T) {
	h := newHarness(t)
	resp, err := http.Get(h.server.URL + "/healthz")
	if err != nil {
		t.Fatalf("healthz: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	if got := resp.Header.Get("Content-Type"); got != "application/json" {
		resp.Body.Close()
		t.Fatalf("content type = %q, want application/json", got)
	}
	body := decode[map[string]string](t, resp)
	if body["status"] != "ok" {
		t.Fatalf("status body = %q, want ok", body["status"])
	}
}

func TestUnknownRouteReturnsProblemJSON(t *testing.T) {
	h := newHarness(t)
	resp, err := http.Get(h.server.URL + "/does-not-exist")
	if err != nil {
		t.Fatalf("unknown route: %v", err)
	}
	assertProblem(t, resp, http.StatusNotFound, "not_found")
}

func TestMethodNotAllowedReturnsProblemJSON(t *testing.T) {
	h := newHarness(t)
	req, _ := http.NewRequest(http.MethodDelete, h.server.URL+"/healthz", nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("wrong method: %v", err)
	}
	if got := resp.Header.Get("Allow"); got != "GET" {
		resp.Body.Close()
		t.Fatalf("Allow = %q, want GET", got)
	}
	assertProblem(t, resp, http.StatusMethodNotAllowed, "method_not_allowed")
}

func TestRequestsAreRateLimitedPerTenant(t *testing.T) {
	clock := func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) }
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		server.Limiter = &app.RateLimiter{
			Store:    repo,
			Requests: 1,
			Window:   time.Minute,
			Clock:    clock,
		}
	})

	first := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if first.StatusCode != http.StatusAccepted {
		first.Body.Close()
		t.Fatalf("first status = %d, want 202", first.StatusCode)
	}
	first.Body.Close()

	second := h.upload(t, "key-a", "idem-2", "a.pdf", []byte("%PDF-1.4 again"))
	if got := second.Header.Get("RateLimit-Limit"); got != "1" {
		second.Body.Close()
		t.Fatalf("RateLimit-Limit = %q, want 1", got)
	}
	if got := second.Header.Get("RateLimit-Remaining"); got != "0" {
		second.Body.Close()
		t.Fatalf("RateLimit-Remaining = %q, want 0", got)
	}
	if got := second.Header.Get("RateLimit-Reset"); got != "60" {
		second.Body.Close()
		t.Fatalf("RateLimit-Reset = %q, want 60", got)
	}
	if got := second.Header.Get("Retry-After"); got != "60" {
		second.Body.Close()
		t.Fatalf("Retry-After = %q, want 60", got)
	}
	assertProblem(t, second, http.StatusTooManyRequests, "rate_limited")

	other := h.upload(t, "key-b", "idem-1", "a.pdf", []byte("%PDF-1.4 other"))
	if other.StatusCode != http.StatusAccepted {
		other.Body.Close()
		t.Fatalf("other tenant status = %d, want 202", other.StatusCode)
	}
	other.Body.Close()
	if h.blobs.ObjectCount() != 2 {
		t.Fatalf("blobs = %d, want 2 (one per accepted tenant)", h.blobs.ObjectCount())
	}
}

func TestUploadQuotaExceededReturns429(t *testing.T) {
	h := newHarnessWith(t, func(_ *testutil.FakeRepo, server *httpapi.Server) {
		server.Docs.UploadQuota = domain.UploadQuota{MaxDocuments: 1}
	})

	first := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if first.StatusCode != http.StatusAccepted {
		first.Body.Close()
		t.Fatalf("first status = %d, want 202", first.StatusCode)
	}
	first.Body.Close()

	assertProblem(t, h.upload(t, "key-a", "idem-2", "a.pdf", []byte("%PDF-1.4 again")), http.StatusTooManyRequests, "upload_quota_exceeded")
	other := h.upload(t, "key-b", "idem-1", "a.pdf", []byte("%PDF-1.4 other"))
	if other.StatusCode != http.StatusAccepted {
		other.Body.Close()
		t.Fatalf("other tenant status = %d, want 202", other.StatusCode)
	}
	other.Body.Close()

	replay := h.upload(t, "key-a", "idem-1", "a.pdf", []byte("%PDF-1.4 hello"))
	if replay.StatusCode != http.StatusOK {
		replay.Body.Close()
		t.Fatalf("replay status = %d, want 200", replay.StatusCode)
	}
	replay.Body.Close()
}

func TestSearchReturns429WhenAISpendCapIsReached(t *testing.T) {
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		server.Search.Spend = repo
		server.Search.EmbeddingPriceMicros = 1_000_000
		server.Search.AIMonthlyBudgetMicros = 0
		server.Search.Clock = func() time.Time { return time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC) }
	})

	req, _ := http.NewRequest(http.MethodPost, h.server.URL+"/v1/search",
		strings.NewReader(`{"query":"invoice","limit":5}`))
	req.Header.Set("X-API-Key", "key-a")
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("search: %v", err)
	}
	assertProblem(t, resp, http.StatusTooManyRequests, "ai_spend_cap_exceeded")
}

func waitForAuthStart(t *testing.T, gate *gatedAuth) {
	t.Helper()
	select {
	case <-gate.entered:
	case <-time.After(2 * time.Second):
		t.Fatal("request did not reach authentication")
	}
}

func waitForResult(t *testing.T, results <-chan asyncResult, name string) asyncResult {
	t.Helper()
	select {
	case res := <-results:
		if res.err != nil {
			t.Fatalf("%s request: %v", name, res.err)
		}
		return res
	case <-time.After(2 * time.Second):
		t.Fatalf("%s request did not finish", name)
		return asyncResult{}
	}
}

func TestAuthOverloadIncrementsMetric(t *testing.T) {
	var gate *gatedAuth
	var metrics *telemetry.Metrics
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		gate = newGatedAuth(t, repo)
		metrics = server.Metrics
		server.Auth = gate
		server.AuthMaxConcurrency = 1
		server.AuthWaitTimeout = 50 * time.Millisecond
	})
	defer gate.open()

	if got := promtestutil.ToFloat64(metrics.AuthOverloaded); got != 0 {
		t.Fatalf("auth_overloaded_total before overload = %v, want 0", got)
	}

	first := h.asyncGetDocument(t, "key-a", uuid.NewString())
	waitForAuthStart(t, gate)

	second := h.getDocument(t, "key-a", uuid.NewString())
	if got := second.Header.Get("Retry-After"); got != "1" {
		second.Body.Close()
		t.Fatalf("Retry-After = %q, want 1", got)
	}
	assertProblem(t, second, http.StatusTooManyRequests, "auth_overloaded")
	if got := promtestutil.ToFloat64(metrics.AuthOverloaded); got != 1 {
		t.Fatalf("auth_overloaded_total after overload = %v, want 1", got)
	}
	metricsResp := httptest.NewRecorder()
	metrics.Handler().ServeHTTP(metricsResp, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if body := metricsResp.Body.String(); !strings.Contains(body, "auth_overloaded_total 1") {
		t.Fatalf("metrics handler does not expose auth_overloaded_total = 1:\n%s", body)
	}

	gate.open()
	if res := waitForResult(t, first, "first"); res.status != http.StatusNotFound {
		t.Fatalf("first request status = %d, want 404", res.status)
	}
	assertProblem(t, h.getDocument(t, "wrong-key", uuid.NewString()), http.StatusUnauthorized, "unauthorized")
	if got := promtestutil.ToFloat64(metrics.AuthOverloaded); got != 1 {
		t.Fatalf("auth_overloaded_total after unauthorized = %v, want 1", got)
	}
}

func TestAuthOverloadReturns429WithRetryAfter(t *testing.T) {
	var gate *gatedAuth
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		gate = newGatedAuth(t, repo)
		server.Auth = gate
		server.AuthMaxConcurrency = 1
		server.AuthWaitTimeout = 50 * time.Millisecond
	})
	defer gate.open()

	first := h.asyncGetDocument(t, "key-a", uuid.NewString())
	waitForAuthStart(t, gate)

	second := h.getDocument(t, "key-a", uuid.NewString())
	if got := second.Header.Get("Retry-After"); got != "1" {
		second.Body.Close()
		t.Fatalf("Retry-After = %q, want 1", got)
	}
	assertProblem(t, second, http.StatusTooManyRequests, "auth_overloaded")

	gate.open()
	if res := waitForResult(t, first, "first"); res.status != http.StatusNotFound {
		t.Fatalf("first request status = %d, want 404", res.status)
	}
}

func TestAuthWaitersProceedWhenSlotFrees(t *testing.T) {
	var gate *gatedAuth
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		gate = newGatedAuth(t, repo)
		server.Auth = gate
		server.AuthMaxConcurrency = 1
		server.AuthWaitTimeout = 2 * time.Second
	})
	defer gate.open()

	first := h.asyncGetDocument(t, "key-a", uuid.NewString())
	waitForAuthStart(t, gate)
	second := h.asyncGetDocument(t, "key-a", uuid.NewString())
	select {
	case <-gate.entered:
		t.Fatal("second request entered authentication while the only slot was busy")
	case <-time.After(50 * time.Millisecond):
	}

	gate.open()
	if res := waitForResult(t, first, "first"); res.status != http.StatusNotFound {
		t.Fatalf("first request status = %d, want 404", res.status)
	}
	if res := waitForResult(t, second, "second"); res.status != http.StatusNotFound {
		t.Fatalf("second request status = %d, want 404", res.status)
	}
}

func TestAuthWaitHonorsRequestCancel(t *testing.T) {
	var gate *gatedAuth
	h := newHarnessWith(t, func(repo *testutil.FakeRepo, server *httpapi.Server) {
		gate = newGatedAuth(t, repo)
		server.Auth = gate
		server.AuthMaxConcurrency = 1
		server.AuthWaitTimeout = 2 * time.Second
	})
	defer gate.open()

	first := h.asyncGetDocument(t, "key-a", uuid.NewString())
	waitForAuthStart(t, gate)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodGet,
		h.server.URL+"/v1/documents/"+uuid.NewString(),
		nil,
	)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("X-API-Key", "key-b")
	recorder := httptest.NewRecorder()
	done := make(chan struct{})
	go func() {
		h.handler.ServeHTTP(recorder, req)
		close(done)
	}()
	select {
	case <-done:
		t.Fatal("waiting request returned before its context was canceled")
	case <-time.After(50 * time.Millisecond):
	}
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("canceled request did not return")
	}
	if recorder.Body.Len() != 0 {
		t.Fatalf("canceled request wrote a response body: %s", recorder.Body.String())
	}

	gate.open()
	waitForResult(t, first, "first")
}

type failingAuth struct {
	err error
}

func (f failingAuth) Authenticate(context.Context, string) (uuid.UUID, error) {
	return uuid.Nil, f.err
}

func TestAuthUpstreamContextErrorReturns500(t *testing.T) {
	h := newHarnessWith(t, func(_ *testutil.FakeRepo, server *httpapi.Server) {
		server.Auth = failingAuth{err: context.DeadlineExceeded}
	})

	resp := h.getDocument(t, "key-a", uuid.NewString())
	assertProblem(t, resp, http.StatusInternalServerError, "internal_error")
}

func assertProblem(t *testing.T, resp *http.Response, wantStatus int, wantCode string) {
	t.Helper()
	defer resp.Body.Close()
	if resp.StatusCode != wantStatus {
		t.Fatalf("status = %d, want %d", resp.StatusCode, wantStatus)
	}
	if got := resp.Header.Get("Content-Type"); got != "application/problem+json" {
		t.Fatalf("content type = %q, want application/problem+json", got)
	}
	var body struct {
		Type   string `json:"type"`
		Title  string `json:"title"`
		Status int    `json:"status"`
		Detail string `json:"detail"`
		Code   string `json:"code"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		t.Fatalf("decode problem: %v", err)
	}
	if body.Status != wantStatus {
		t.Fatalf("problem status = %d, want %d", body.Status, wantStatus)
	}
	if body.Type == "" || body.Title == "" || body.Code == "" {
		t.Fatalf("problem is missing fields: %+v", body)
	}
	if body.Code != wantCode {
		t.Fatalf("problem code = %q, want %q", body.Code, wantCode)
	}
}
