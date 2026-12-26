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

func TestUploadRejectsWhenTheDocumentQuotaIsReached(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	docs.UploadQuota = domain.UploadQuota{MaxDocuments: 1}
	tenantID := uuid.New()

	firstCmd := command(tenantID, "first")
	first, _, err := docs.Upload(context.Background(), firstCmd)
	if err != nil {
		t.Fatalf("first Upload: %v", err)
	}
	secondCmd := command(tenantID, "second")
	secondCmd.IdempotencyKey = "key-2"
	if _, _, err := docs.Upload(context.Background(), secondCmd); !errors.Is(err, domain.ErrUploadQuota) {
		t.Fatalf("second Upload err = %v, want ErrUploadQuota", err)
	}
	if len(repo.Documents) != 1 || len(repo.Outbox) != 1 {
		t.Fatalf("documents = %d, outbox = %d, want 1 and 1", len(repo.Documents), len(repo.Outbox))
	}
	if blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1 after compensating the rejected upload", blobs.ObjectCount())
	}

	replayCmd := command(tenantID, "first")
	replayed, replayedFlag, err := docs.Upload(context.Background(), replayCmd)
	if err != nil {
		t.Fatalf("replay Upload: %v", err)
	}
	if !replayedFlag || replayed.ID != first.ID {
		t.Fatalf("replay = %+v, %v; want %s", replayed, replayedFlag, first.ID)
	}

	conflictCmd := command(tenantID, "different")
	if _, _, err := docs.Upload(context.Background(), conflictCmd); !errors.Is(err, domain.ErrIdempotencyConflict) {
		t.Fatalf("different replay err = %v, want ErrIdempotencyConflict", err)
	}
	if blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1 after conflicting replay", blobs.ObjectCount())
	}
}

func TestUploadQuotaFreesAfterDelete(t *testing.T) {
	docs, _, _ := newDocuments(t)
	docs.UploadQuota = domain.UploadQuota{MaxDocuments: 1}
	tenantID := uuid.New()

	first, _, err := docs.Upload(context.Background(), command(tenantID, "first"))
	if err != nil {
		t.Fatalf("first Upload: %v", err)
	}
	if err := docs.Delete(context.Background(), tenantID, first.ID); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	secondCmd := command(tenantID, "second")
	secondCmd.IdempotencyKey = "key-2"
	if _, _, err := docs.Upload(context.Background(), secondCmd); err != nil {
		t.Fatalf("Upload after delete: %v", err)
	}
}

func TestUploadRejectsWhenTheByteQuotaIsReached(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	docs.UploadQuota = domain.UploadQuota{MaxBytes: 4}
	tenantID := uuid.New()

	if _, _, err := docs.Upload(context.Background(), command(tenantID, "1234")); err != nil {
		t.Fatalf("first Upload: %v", err)
	}
	secondCmd := command(tenantID, "5")
	secondCmd.IdempotencyKey = "key-2"
	if _, _, err := docs.Upload(context.Background(), secondCmd); !errors.Is(err, domain.ErrUploadQuota) {
		t.Fatalf("second Upload err = %v, want ErrUploadQuota", err)
	}
	if len(repo.Documents) != 1 || blobs.ObjectCount() != 1 {
		t.Fatalf("documents = %d, blobs = %d, want 1 and 1", len(repo.Documents), blobs.ObjectCount())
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

func TestUploadRejectsFilenameLongerThan512Runes(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	cmd := command(uuid.New(), "data")
	cmd.Filename = strings.Repeat("é", 513)

	_, _, err := docs.Upload(context.Background(), cmd)
	if !errors.Is(err, domain.ErrInvalid) {
		t.Fatalf("err = %v, want ErrInvalid", err)
	}
	if len(repo.Documents) != 0 || len(repo.Outbox) != 0 || blobs.ObjectCount() != 0 {
		t.Fatalf("expected no document, outbox event or blob; got docs=%d outbox=%d blobs=%d",
			len(repo.Documents), len(repo.Outbox), blobs.ObjectCount())
	}
}

func TestUploadAcceptsFilenameOf512Runes(t *testing.T) {
	docs, _, _ := newDocuments(t)
	cmd := command(uuid.New(), "data")
	cmd.Filename = strings.Repeat("é", 512)

	if _, _, err := docs.Upload(context.Background(), cmd); err != nil {
		t.Fatalf("Upload 512-rune filename: %v", err)
	}
}

func TestDeleteRemovesDocumentAndBlob(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	doc, _, err := docs.Upload(context.Background(), command(uuid.New(), "data"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}

	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	if _, ok := repo.Documents[doc.ID]; ok {
		t.Fatal("document row still exists")
	}
	if blobs.ObjectCount() != 0 {
		t.Fatalf("blobs = %d, want 0", blobs.ObjectCount())
	}
	if repo.DeleteCalls != 1 {
		t.Fatalf("DeleteDocument calls = %d, want 1", repo.DeleteCalls)
	}
}

func TestDeleteMissingDocumentReturnsNotFound(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	err := docs.Delete(context.Background(), uuid.New(), uuid.New())
	if !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("err = %v, want ErrNotFound", err)
	}
	if repo.DeleteCalls != 0 {
		t.Fatalf("DeleteDocument calls = %d, want 0", repo.DeleteCalls)
	}
	if blobs.ObjectCount() != 0 {
		t.Fatalf("blobs = %d, want 0", blobs.ObjectCount())
	}
}

func TestDeleteIsTenantScoped(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	doc, _, err := docs.Upload(context.Background(), command(uuid.New(), "data"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}

	err = docs.Delete(context.Background(), uuid.New(), doc.ID)
	if !errors.Is(err, domain.ErrNotFound) {
		t.Fatalf("err = %v, want ErrNotFound", err)
	}
	if _, ok := repo.Documents[doc.ID]; !ok {
		t.Fatal("document row was removed for another tenant")
	}
	if blobs.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", blobs.ObjectCount())
	}
	if repo.DeleteCalls != 0 {
		t.Fatalf("DeleteDocument calls = %d, want 0", repo.DeleteCalls)
	}
}

func TestDeleteKeepsTheRowWhenTheBlobDeleteFails(t *testing.T) {
	repo := testutil.NewFakeRepo()
	base := storage.NewMemoryBlobStore("documents")
	docs := &app.Documents{
		Repo:           repo,
		Blobs:          failingBlobStore{MemoryBlobStore: base, err: errors.New("blob unavailable")},
		MaxUploadBytes: 1 << 20,
	}
	doc, _, err := docs.Upload(context.Background(), command(uuid.New(), "data"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}

	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err == nil {
		t.Fatal("Delete succeeded while the blob store was down")
	}
	if _, ok := repo.Documents[doc.ID]; !ok {
		t.Fatal("document row was removed before the blob delete succeeded")
	}
	if base.ObjectCount() != 1 {
		t.Fatalf("blobs = %d, want 1", base.ObjectCount())
	}

	docs.Blobs = base
	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err != nil {
		t.Fatalf("retry Delete: %v", err)
	}
	if _, ok := repo.Documents[doc.ID]; ok {
		t.Fatal("document row still exists after retry")
	}
	if base.ObjectCount() != 0 {
		t.Fatalf("blobs = %d, want 0", base.ObjectCount())
	}
}

func TestDeleteKeepsTheRowWhenTheRowDeleteFails(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	doc, _, err := docs.Upload(context.Background(), command(uuid.New(), "data"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}

	repo.DeleteErr = errors.New("database unavailable")
	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err == nil {
		t.Fatal("Delete succeeded while the row delete failed")
	}
	if _, ok := repo.Documents[doc.ID]; !ok {
		t.Fatal("document row was removed despite the row delete failure")
	}
	if blobs.ObjectCount() != 0 {
		t.Fatalf("blobs = %d, want 0 after the blob delete", blobs.ObjectCount())
	}

	repo.DeleteErr = nil
	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err != nil {
		t.Fatalf("retry Delete: %v", err)
	}
	if _, ok := repo.Documents[doc.ID]; ok {
		t.Fatal("document row still exists after retry")
	}
}

func TestDeleteSucceedsWhenTheBlobIsAlreadyGone(t *testing.T) {
	docs, repo, blobs := newDocuments(t)
	doc, _, err := docs.Upload(context.Background(), command(uuid.New(), "data"))
	if err != nil {
		t.Fatalf("Upload: %v", err)
	}
	for key := range blobs.Objects {
		if err := blobs.Delete(context.Background(), key); err != nil {
			t.Fatalf("remove blob: %v", err)
		}
	}

	if err := docs.Delete(context.Background(), doc.TenantID, doc.ID); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	if _, ok := repo.Documents[doc.ID]; ok {
		t.Fatal("document row still exists")
	}
}

func TestDeleteRejectsMalformedBlobURI(t *testing.T) {
	docs, repo, _ := newDocuments(t)
	tenantID := uuid.New()
	documentID := uuid.New()
	repo.Seed(domain.Document{ID: documentID, TenantID: tenantID, BlobURI: "not-a-uri"})

	if err := docs.Delete(context.Background(), tenantID, documentID); err == nil {
		t.Fatal("Delete accepted a malformed blob URI")
	}
	if _, ok := repo.Documents[documentID]; !ok {
		t.Fatal("document row was removed after a malformed blob URI")
	}
	if repo.DeleteCalls != 0 {
		t.Fatalf("DeleteDocument calls = %d, want 0", repo.DeleteCalls)
	}
}

type failingBlobStore struct {
	*storage.MemoryBlobStore
	err error
}

func (f failingBlobStore) DeleteURI(context.Context, string) error { return f.err }

func checksum(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}
