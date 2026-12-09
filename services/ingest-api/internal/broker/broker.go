// Package broker is the portable event publisher port (ADR-001).
package broker

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// Event is one broker message. Key is the document ID so per-document order is
// preserved on partitioned topics.
type Event struct {
	ID            string
	Type          string
	Key           string
	TenantID      string
	CorrelationID string
	TraceParent   string
	Payload       []byte
	OccurredAt    time.Time
}

// Publisher is implemented by the Kafka and Azure Service Bus adapters.
// Publish is all-or-error; a partial success is retried by the relay.
type Publisher interface {
	Publish(ctx context.Context, events []Event) error
	Close() error
}

// Options selects the adapter.
type Options struct {
	Backend         string
	Brokers         []string
	Topic           string
	ServiceBusFQDN  string
	ServiceBusQueue string
}

// NewPublisher builds the adapter named by Options.Backend.
func NewPublisher(opts Options) (Publisher, error) {
	switch opts.Backend {
	case "kafka":
		return NewKafkaPublisher(opts.Brokers, opts.Topic)
	case "servicebus":
		return NewServiceBusPublisher(opts.ServiceBusFQDN, opts.ServiceBusQueue)
	default:
		return nil, fmt.Errorf("unknown broker backend %q", opts.Backend)
	}
}

// EventFromOutbox converts a stored row into a broker message.
func EventFromOutbox(e domain.OutboxEvent) Event {
	key := e.ID.String()
	var probe struct {
		Payload struct {
			DocumentID string `json:"document_id"`
		} `json:"payload"`
	}
	if err := json.Unmarshal(e.Payload, &probe); err == nil && probe.Payload.DocumentID != "" {
		key = probe.Payload.DocumentID
	}
	return Event{
		ID:            e.ID.String(),
		Type:          e.EventType,
		Key:           key,
		TenantID:      e.TenantID.String(),
		CorrelationID: e.CorrelationID,
		TraceParent:   e.TraceParent,
		Payload:       e.Payload,
		OccurredAt:    e.CreatedAt,
	}
}
