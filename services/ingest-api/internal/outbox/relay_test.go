package outbox_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/outbox"
)

type fakeStore struct {
	batch       *outbox.Batch
	lockErr     error
	markErr     error
	marked      bool
	released    bool
	unpublished int64
}

func (s *fakeStore) LockBatch(context.Context, int) (*outbox.Batch, error) {
	return s.batch, s.lockErr
}

func (s *fakeStore) MarkPublished(context.Context, *outbox.Batch) error {
	s.marked = true
	return s.markErr
}

func (s *fakeStore) Release(context.Context, *outbox.Batch) { s.released = true }

func (s *fakeStore) Unpublished(context.Context) (int64, error) { return s.unpublished, nil }

type fakePublisher struct {
	events []broker.Event
	err    error
}

func (p *fakePublisher) Publish(_ context.Context, events []broker.Event) error {
	if p.err != nil {
		return p.err
	}
	p.events = append(p.events, events...)
	return nil
}

func (p *fakePublisher) Close() error { return nil }

func event() domain.OutboxEvent {
	return domain.OutboxEvent{
		ID:            uuid.New(),
		TenantID:      uuid.New(),
		EventType:     "document.uploaded.v1",
		CorrelationID: "corr",
		Payload:       []byte(`{"payload":{"document_id":"8a1c3f90-2d1a-4c32-a910-771122334455"}}`),
		CreatedAt:     time.Now(),
	}
}

func TestTickPublishesAndMarksTheBatch(t *testing.T) {
	store := &fakeStore{batch: &outbox.Batch{Events: []domain.OutboxEvent{event()}}, unpublished: 1}
	pub := &fakePublisher{}
	relay := &outbox.Relay{Store: store, Publisher: pub, BatchSize: 10}

	n, err := relay.Tick(context.Background())
	if err != nil {
		t.Fatalf("Tick: %v", err)
	}
	if n != 1 {
		t.Fatalf("published = %d, want 1", n)
	}
	if len(pub.events) != 1 {
		t.Fatalf("publisher events = %d, want 1", len(pub.events))
	}
	if !store.marked {
		t.Fatal("batch was not marked published")
	}
	if store.released {
		t.Fatal("batch must not be released after success")
	}
	if pub.events[0].Key != "8a1c3f90-2d1a-4c32-a910-771122334455" {
		t.Fatalf("partition key = %q, want the document ID", pub.events[0].Key)
	}
}

func TestTickReleasesTheBatchWhenPublishFails(t *testing.T) {
	store := &fakeStore{batch: &outbox.Batch{Events: []domain.OutboxEvent{event()}}}
	pub := &fakePublisher{err: errors.New("broker down")}
	relay := &outbox.Relay{Store: store, Publisher: pub, BatchSize: 10}

	if _, err := relay.Tick(context.Background()); err == nil {
		t.Fatal("expected an error")
	}
	if store.marked {
		t.Fatal("failed batch must not be marked")
	}
	if !store.released {
		t.Fatal("failed batch must be released so rows stay pending")
	}
}

func TestTickWithEmptyBatchDoesNoWork(t *testing.T) {
	store := &fakeStore{batch: &outbox.Batch{}}
	pub := &fakePublisher{}
	relay := &outbox.Relay{Store: store, Publisher: pub, BatchSize: 10}

	n, err := relay.Tick(context.Background())
	if err != nil || n != 0 {
		t.Fatalf("Tick = %d, %v; want 0, nil", n, err)
	}
	if len(pub.events) != 0 {
		t.Fatal("published events for an empty batch")
	}
}

func TestTickReportsLockErrors(t *testing.T) {
	store := &fakeStore{lockErr: errors.New("db down")}
	relay := &outbox.Relay{Store: store, Publisher: &fakePublisher{}, BatchSize: 10}
	if _, err := relay.Tick(context.Background()); err == nil {
		t.Fatal("expected the lock error")
	}
}
