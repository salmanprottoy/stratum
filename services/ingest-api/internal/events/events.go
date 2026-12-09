// Package events builds the versioned event envelopes defined in contracts/.
package events

import (
	"encoding/json"
	"time"
)

const (
	// UploadedType is the routing key for a newly stored document.
	UploadedType = "document.uploaded.v1"
	// SchemaVersion is the envelope schema version.
	SchemaVersion = "1.0"
)

// UploadedPayload is payload of document.uploaded.v1.
type UploadedPayload struct {
	DocumentID    string `json:"document_id"`
	BlobURI       string `json:"blob_uri"`
	Filename      string `json:"filename"`
	ContentType   string `json:"content_type"`
	ByteSize      int64  `json:"byte_size"`
	ContentSHA256 string `json:"content_sha256"`
}

// Envelope is the wire format shared by both brokers.
type Envelope struct {
	EventID       string          `json:"event_id"`
	EventType     string          `json:"event_type"`
	SchemaVersion string          `json:"schema_version"`
	TenantID      string          `json:"tenant_id"`
	CorrelationID string          `json:"correlation_id"`
	TraceParent   string          `json:"traceparent,omitempty"`
	OccurredAt    time.Time       `json:"occurred_at"`
	Payload       json.RawMessage `json:"payload"`
}

// NewUploaded builds a document.uploaded.v1 envelope. The caller supplies the
// event ID so it can be reused as the outbox primary key.
func NewUploaded(eventID, tenantID, correlationID, traceParent string, at time.Time, payload UploadedPayload) (Envelope, error) {
	raw, err := json.Marshal(payload)
	if err != nil {
		return Envelope{}, err
	}
	return Envelope{
		EventID:       eventID,
		EventType:     UploadedType,
		SchemaVersion: SchemaVersion,
		TenantID:      tenantID,
		CorrelationID: correlationID,
		TraceParent:   traceParent,
		OccurredAt:    at.UTC(),
		Payload:       raw,
	}, nil
}

// Marshal encodes the envelope. Times use RFC 3339 in UTC.
func (e Envelope) Marshal() ([]byte, error) {
	return json.Marshal(e)
}
