// Package app implements the use cases. It depends only on interfaces so the
// tests can run without PostgreSQL, a broker or blob storage.
package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"path"
	"strings"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

// Repository is the persistence port used by the use cases.
type Repository interface {
	FindByIdempotencyKey(ctx context.Context, tenantID uuid.UUID, key string) (domain.Document, error)
	InsertDocumentWithOutbox(ctx context.Context, doc domain.Document, ev domain.OutboxEvent, quota domain.UploadQuota) error
	GetDocument(ctx context.Context, tenantID, documentID uuid.UUID) (domain.Document, error)
	DeleteDocument(ctx context.Context, tenantID, documentID uuid.UUID) error
	Authenticate(ctx context.Context, apiKey string) (uuid.UUID, error)
	SearchVector(ctx context.Context, tenantID uuid.UUID, embedding []float32, limit int) ([]domain.SearchHit, error)
	SearchText(ctx context.Context, tenantID uuid.UUID, query string, limit int) ([]domain.SearchHit, error)
	Ping(ctx context.Context) error
}

// BlobStore is the object storage port.
type BlobStore interface {
	Put(ctx context.Context, key string, r io.Reader, contentType string, size int64) (uri string, err error)
	// Delete removes one key. Upload compensation retries it, so it is
	// idempotent: a missing key is not an error.
	Delete(ctx context.Context, key string) error
	// DeleteURI checks that uri belongs to this store's container, then calls
	// Delete. Document deletion uses it so a forged URI cannot reach another
	// container.
	DeleteURI(ctx context.Context, uri string) error
}

// Embedder turns text into vectors. It is an interface so tests and local runs
// never call a paid provider.
type Embedder interface {
	Embed(ctx context.Context, texts []string) ([][]float32, error)
}

// Clock is injectable so tests can assert timestamps.
type Clock func() time.Time

// Documents implements upload and read use cases.
type Documents struct {
	Repo           Repository
	Blobs          BlobStore
	Clock          Clock
	MaxUploadBytes int64
	UploadQuota    domain.UploadQuota
}

// UploadCommand is one POST /v1/documents request.
type UploadCommand struct {
	TenantID       uuid.UUID
	IdempotencyKey string
	Filename       string
	ContentType    string
	Body           io.Reader
	CorrelationID  string
	TraceParent    string
}

// Upload stores the blob and commits the document and outbox event together.
// The bool result is true when the call replayed an earlier upload.
func (d *Documents) Upload(ctx context.Context, cmd UploadCommand) (domain.Document, bool, error) {
	if cmd.IdempotencyKey == "" {
		return domain.Document{}, false, fmt.Errorf("%w: Idempotency-Key header is required", domain.ErrInvalid)
	}
	if len(cmd.IdempotencyKey) > 255 {
		return domain.Document{}, false, fmt.Errorf("%w: Idempotency-Key is longer than 255 characters", domain.ErrInvalid)
	}
	if cmd.Filename == "" {
		return domain.Document{}, false, fmt.Errorf("%w: filename is required", domain.ErrInvalid)
	}
	limit := d.MaxUploadBytes
	if limit <= 0 {
		limit = 32 << 20
	}

	body, err := io.ReadAll(io.LimitReader(cmd.Body, limit+1))
	if err != nil {
		return domain.Document{}, false, fmt.Errorf("read upload: %w", err)
	}
	if int64(len(body)) > limit {
		return domain.Document{}, false, domain.ErrTooLarge
	}
	if len(body) == 0 {
		return domain.Document{}, false, fmt.Errorf("%w: file is empty", domain.ErrInvalid)
	}

	sum := sha256.Sum256(body)
	checksum := hex.EncodeToString(sum[:])

	existing, err := d.Repo.FindByIdempotencyKey(ctx, cmd.TenantID, cmd.IdempotencyKey)
	switch {
	case err == nil:
		if existing.ContentSHA256 != checksum {
			return domain.Document{}, false, domain.ErrIdempotencyConflict
		}
		return existing, true, nil
	case !errorsIsNotFound(err):
		return domain.Document{}, false, err
	}

	documentID := uuid.New()
	key := blobKey(cmd.TenantID, documentID, cmd.Filename)
	uri, err := d.Blobs.Put(ctx, key, bytes.NewReader(body), cmd.ContentType, int64(len(body)))
	if err != nil {
		return domain.Document{}, false, fmt.Errorf("store blob: %w", err)
	}

	now := time.Now().UTC()
	if d.Clock != nil {
		now = d.Clock().UTC()
	}

	envelope, err := events.NewUploaded(
		uuid.NewString(),
		cmd.TenantID.String(),
		cmd.CorrelationID,
		cmd.TraceParent,
		now,
		events.UploadedPayload{
			DocumentID:    documentID.String(),
			BlobURI:       uri,
			Filename:      cmd.Filename,
			ContentType:   cmd.ContentType,
			ByteSize:      int64(len(body)),
			ContentSHA256: checksum,
		},
	)
	if err != nil {
		_ = d.Blobs.Delete(ctx, key)
		return domain.Document{}, false, fmt.Errorf("build event: %w", err)
	}
	payload, err := envelope.Marshal()
	if err != nil {
		_ = d.Blobs.Delete(ctx, key)
		return domain.Document{}, false, fmt.Errorf("encode event: %w", err)
	}
	eventID := uuid.MustParse(envelope.EventID)

	doc := domain.Document{
		ID:             documentID,
		TenantID:       cmd.TenantID,
		IdempotencyKey: cmd.IdempotencyKey,
		Filename:       cmd.Filename,
		ContentType:    cmd.ContentType,
		ByteSize:       int64(len(body)),
		ContentSHA256:  checksum,
		BlobURI:        uri,
		Status:         domain.StatusPending,
		ExtractedMeta:  []byte(`{}`),
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	ev := domain.OutboxEvent{
		ID:            eventID,
		TenantID:      cmd.TenantID,
		EventType:     events.UploadedType,
		CorrelationID: cmd.CorrelationID,
		TraceParent:   cmd.TraceParent,
		Payload:       payload,
		CreatedAt:     now,
	}

	if err := d.Repo.InsertDocumentWithOutbox(ctx, doc, ev, d.UploadQuota); err != nil {
		// Compensate the blob write. If the insert lost the unique-key race,
		// the winner's document is the truth; delete our orphan and replay it.
		_ = d.Blobs.Delete(ctx, key)
		if errorsIsDuplicate(err) {
			winner, findErr := d.Repo.FindByIdempotencyKey(ctx, cmd.TenantID, cmd.IdempotencyKey)
			if findErr != nil {
				return domain.Document{}, false, findErr
			}
			if winner.ContentSHA256 != checksum {
				return domain.Document{}, false, domain.ErrIdempotencyConflict
			}
			return winner, true, nil
		}
		return domain.Document{}, false, fmt.Errorf("persist document: %w", err)
	}

	return doc, false, nil
}

// Get returns one document scoped to the tenant.
func (d *Documents) Get(ctx context.Context, tenantID, documentID uuid.UUID) (domain.Document, error) {
	return d.Repo.GetDocument(ctx, tenantID, documentID)
}

// Delete removes the blob, then the document row. The chunks go with the row
// through the ON DELETE CASCADE foreign key. The blob goes first so a failed
// row delete can be retried; blob deletes are idempotent.
func (d *Documents) Delete(ctx context.Context, tenantID, documentID uuid.UUID) error {
	doc, err := d.Repo.GetDocument(ctx, tenantID, documentID)
	if err != nil {
		return err
	}
	if err := d.Blobs.DeleteURI(ctx, doc.BlobURI); err != nil {
		return fmt.Errorf("delete blob: %w", err)
	}
	return d.Repo.DeleteDocument(ctx, tenantID, documentID)
}

func blobKey(tenantID, documentID uuid.UUID, filename string) string {
	return fmt.Sprintf("%s/%s/%s", tenantID, documentID, safeFilename(filename))
}

func safeFilename(name string) string {
	base := path.Base(strings.ReplaceAll(name, "\\", "/"))
	base = strings.Map(func(r rune) rune {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9':
			return r
		case r == '.', r == '-', r == '_':
			return r
		default:
			return '_'
		}
	}, base)
	base = strings.Trim(base, ".")
	if base == "" {
		return "upload.bin"
	}
	if len(base) > 120 {
		base = base[len(base)-120:]
	}
	return base
}
