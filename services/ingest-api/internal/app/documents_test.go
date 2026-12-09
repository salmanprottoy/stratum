package app_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/storage"
	"github.com/stratum-project/stratum/services/ingest-api/internal/testutil"
)

func newDocuments(t *testing.T) (*app.Documents, *testutil.FakeRepo, *storage.MemoryBlobStore) {
	t.Helper()
	repo := testutil.NewFakeRepo()
	blobs := storage.NewMemoryBlobStore("documents")
	return &app.Documents{
		Repo:           repo,
		Blobs:          blobs,
		MaxUploadBytes: 1 << 20,
		Clock:          func() time.Time { return time.Date(2026, 12, 9, 12, 0, 0, 0, time.UTC) },
	}, repo, blobs
}

func command(tenantID uuid.UUID, body string) app.UploadCommand {
	return app.UploadCommand{
		TenantID:       tenantID,
		IdempotencyKey: "key-1",
		Filename:       "brief.pdf",
		ContentType:    "application/pdf",
		Body:           strings.NewReader(body),
		CorrelationID:  "corr-1",
	}
}

func TestUploadStoresBlobDocumentAndOutboxAtomically(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	tenantID := uuid.New()

	doc, replayed, err := docs.Upload(context.Background(), command(tenantID, "%PDF-1.4 hello"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}
	if replayed {
		t.Fatal("first upload must not be a replay")
	}
	if doc.Status != domain.StatusPending {
		t.Fatalf("status = %q, want PENDING", doc.Status)
	}
	if len(repo.Outbox) != 1 {
		t.Fatalf("outbox rows = %d, want 1", len(repo.Outbox))
	}
	if repo.Outbox[0].EventType != "document.uploaded.v1" {
		t.Fatalf("event type = %q", repo.Outbox[0].EventType)
	}
	if repo.Outbox[0].TraceParent != "" && repo.Outbox[0].TraceParent != "00-00000000000000000000000000000000-0000000000000000-00" {
		// Empty input trace is valid; this branch only guards accidental junk.
		t.Fatalf("unexpected traceparent %q", repo.Outbox[0].TraceParent)
	}
	if blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", blobs.ObjectCount())
	}
	if !strings.Contains(doc.BlobURI, tenantID.String()) || !strings.Contains(doc.BlobURI, doc.ID.String()) {
		t.Fatalf("blob URI %q does not contain tenant and document IDs", doc.BlobURI)
	}
	if doc.ContentSHA256 == "" {
		t.Fatal("content checksum is empty")
	}
}

func TestUploadReplaysTheSameKeyWithoutDuplicateWork(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	tenantID := uuid.New()

	first, _, err := docs.Upload(context.Background(), command(tenantID, "same bytes"))
	if err != nil {
		t.Fatalf("first upload: %v", err)
	}
	second, replayed, err := docs.Upload(context.Background(), command(tenantID, "same bytes"))
	if err != nil {
		t.Fatalf("replay: %v", err)
	}
	if !replayed {
		t.Fatal("second upload must be marked replayed")
	}
	if second.ID != first.ID {
		t.Fatalf("replayed ID = %s, want %s", second.ID, first.ID)
	}
	if len(repo.Outbox) != 1 {
		t.Fatalf("outbox rows = %d, want 1", len(repo.Outbox))
	}
	if blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", blobs.ObjectCount())
	}
}

func TestUploadRejectsKeyReuseWithDifferentContent(t *testing.T) {
	docs, _, _ := newDocuments(t)
	tenantID := uuid.New()

	if _, _, err := docs.Upload(context.Background(), command(tenantID, "first")); err != nil {
		t.Fatalf("first upload: %v", err)
	}
	_, _, err := docs.Upload(context.Background(), command(tenantID, "second"))
	if !errors.Is(err, domain.ErrIdempotencyConflict) {
		t.Fatalf("err = %v, want ErrIdempotencyConflict", err)
	}
}

func TestUploadCompensatesWhenInsertLosesTheUniqueRace(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	tenantID := uuid.New()
	winner := domain.Document{
		ID:             uuid.New(),
		TenantID:       tenantID,
		IdempotencyKey: "key-1",
		ContentSHA256:  checksum("racing bytes"),
		Status:         domain.StatusPending,
	}
	repo.FindMisses = 1
	repo.InsertErr = domain.ErrDuplicateKey
	repo.InsertWinner = &winner

	doc, replayed, err := docs.Upload(context.Background(), command(tenantID, "racing bytes"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}
	if !replayed || doc.ID != winner.ID {
		t.Fatalf("got id=%s replayed=%v, want winner %s", doc.ID, replayed, winner.ID)
	}
	if blobs.ObjectCount() != 0 {
		t.Fatalf("orphan blobs = %d, want 0", blobs.ObjectCount())
	}
}

func TestUploadRejectsOversizedAndEmptyFiles(t *testing.T) {
	docs, _, _ := newDocuments(t)
	tenantID := uuid.New()
	docs.MaxUploadBytes = 4

	_, _, err := docs.Upload(context.Background(), command(tenantID, "12345"))
	if !errors.Is(err, domain.ErrTooLarge) {
		t.Fatalf("oversized err = %v, want ErrTooLarge", err)
	}

	_, _, err = docs.Upload(context.Background(), command(tenantID, ""))
	if !errors.Is(err, domain.ErrInvalid) {
		t.Fatalf("empty err = %v, want ErrInvalid", err)
	}
}

func TestUploadRequiresIdempotencyKey(t *testing.T) {
	docs, _, _ := newDocuments(t)
	cmd := command(uuid.New(), "data")
	cmd.IdempotencyKey = ""

	_, _, err := docs.Upload(context.Background(), cmd)
	if !errors.Is(err, domain.ErrInvalid) {
		t.Fatalf("err = %v, want ErrInvalid", err)
	}
}

func TestUploadSanitizesPathTraversalInFilename(t *testing.T) {
	docs, _, blobs := newDocuments(t)
	cmd := command(uuid.New(), "data")
	cmd.Filename = "../../etc/passwd"

	doc, _, err := docs.Upload(context.Background(), cmd)
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}
	for key := range blobs.Objects {
		if strings.Contains(key, "..") {
			t.Fatalf("blob key %q contains path traversal", key)
		}
	}
	if !strings.HasSuffix(doc.BlobURI, "passwd") {
		t.Fatalf("blob URI %q lost the base filename", doc.BlobURI)
	}
}

func checksum(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}
