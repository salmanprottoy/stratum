// Package domain holds the types and invariants shared by every Stratum
// application component. It imports nothing from the adapters.
package domain

import (
	"encoding/json"
	"errors"
	"time"

	"github.com/google/uuid"
)

var (
	// ErrNotFound maps to HTTP 404 and never leaks whether a row exists for
	// another tenant.
	ErrNotFound = errors.New("not found")
	// ErrDuplicateKey means a unique constraint rejected the insert. The
	// caller must treat it as a replay, not as a server failure.
	ErrDuplicateKey = errors.New("duplicate key")
	// ErrIdempotencyConflict means the key was reused with different content.
	ErrIdempotencyConflict = errors.New("idempotency key reused with different content")
	// ErrTooLarge means the upload exceeds the configured limit.
	ErrTooLarge = errors.New("payload too large")
	// ErrUploadQuota means the tenant has reached its stored document or byte quota.
	ErrUploadQuota = errors.New("upload quota exceeded")
	// ErrAISpendCap means the tenant has reached its monthly AI spend cap.
	ErrAISpendCap = errors.New("ai spend cap exceeded")
	// ErrInvalid means the request failed validation.
	ErrInvalid = errors.New("invalid request")
	// ErrNotFailed means a document is not in the FAILED state that retry requires.
	ErrNotFailed = errors.New("document is not FAILED")
	// ErrProviderPermanent marks a provider failure that retrying cannot fix.
	// The provider may already have billed the call, so spend reservations stay charged.
	ErrProviderPermanent = errors.New("permanent provider failure")
	// ErrProviderUnknownUsage marks a provider failure whose billing usage is unknown.
	ErrProviderUnknownUsage = errors.New("provider usage unknown")
)

// UploadQuota limits the documents and bytes one tenant may store. A zero
// value disables that part of the quota.
type UploadQuota struct {
	MaxDocuments int64
	MaxBytes     int64
}

// Status is the document lifecycle state stored in PostgreSQL.
type Status string

const (
	StatusPending    Status = "PENDING"
	StatusProcessing Status = "PROCESSING"
	StatusIndexed    Status = "INDEXED"
	StatusFailed     Status = "FAILED"
)

// DocumentListFilter selects one tenant's document page. Limit is required.
// When BeforeCreatedAt and BeforeID are set, the query returns rows after that
// keyset cursor in descending (created_at, id) order.
type DocumentListFilter struct {
	Status          Status
	Limit           int
	BeforeCreatedAt *time.Time
	BeforeID        *uuid.UUID
}

// Document is one uploaded file owned by exactly one tenant.
type Document struct {
	ID             uuid.UUID
	TenantID       uuid.UUID
	IdempotencyKey string
	Filename       string
	ContentType    string
	ByteSize       int64
	ContentSHA256  string
	BlobURI        string
	Status         Status
	ErrorCode      *string
	ExtractedMeta  json.RawMessage
	CreatedAt      time.Time
	UpdatedAt      time.Time
}

// OutboxEvent is one row of the transactional outbox. Payload is the full
// versioned event envelope, ready to publish.
type OutboxEvent struct {
	ID            uuid.UUID
	TenantID      uuid.UUID
	EventType     string
	CorrelationID string
	TraceParent   string
	Payload       []byte
	CreatedAt     time.Time
}

// SearchHit is one chunk returned by hybrid search.
type SearchHit struct {
	ChunkID    int64
	DocumentID uuid.UUID
	Content    string
	Score      float64
	VectorRank *int
	TextRank   *int
}
