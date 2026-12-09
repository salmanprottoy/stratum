package broker_test

import (
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

func TestEventFromOutboxKeysByDocumentID(t *testing.T) {
	tenantID := uuid.New()
	eventID := uuid.New()
	documentID := "8a1c3f90-2d1a-4c32-a910-771122334455"
	e := domain.OutboxEvent{
		ID:            eventID,
		TenantID:      tenantID,
		EventType:     "document.uploaded.v1",
		CorrelationID: "corr-1",
		TraceParent:   "00-trace-span-01",
		Payload:       []byte(`{"event_id":"x","payload":{"document_id":"` + documentID + `"}}`),
		CreatedAt:     time.Now(),
	}

	got := broker.EventFromOutbox(e)
	if got.Key != documentID {
		t.Fatalf("key = %q, want document ID", got.Key)
	}
	if got.ID != eventID.String() {
		t.Fatalf("id = %q", got.ID)
	}
	if got.TenantID != tenantID.String() {
		t.Fatalf("tenant = %q", got.TenantID)
	}
	if got.CorrelationID != "corr-1" || got.TraceParent != "00-trace-span-01" {
		t.Fatalf("trace context lost: %+v", got)
	}
}

func TestEventFromOutboxFallsBackToEventID(t *testing.T) {
	e := domain.OutboxEvent{
		ID:      uuid.New(),
		Payload: []byte(`not json`),
	}
	got := broker.EventFromOutbox(e)
	if got.Key != e.ID.String() {
		t.Fatalf("key = %q, want %q", got.Key, e.ID.String())
	}
}

func TestNewPublisherRejectsUnknownBackend(t *testing.T) {
	if _, err := broker.NewPublisher(broker.Options{Backend: "rabbitmq"}); err == nil {
		t.Fatal("expected an error for an unknown backend")
	}
}
