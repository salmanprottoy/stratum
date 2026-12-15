package outbox_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/outbox"
)

type fakeStore struct {
	batch        *outbox.Batch
	lockErr      error
	markErr      error
	marked       bool
	released     bool
	unpublished  int64
	prunedBefore time.Time
	pruneCalls   int
	pruned       chan time.Time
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

func (s *fakeStore) PrunePublished(_ context.Context, before time.Time) (int64, error) {
	s.pruneCalls++
	s.prunedBefore = before
	if s.pruned != nil {
		s.pruned <- before
	}
	return 3, nil
}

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

func TestTickPublishesASpanForEveryEventTrace(t *testing.T) {
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	previousProvider := otel.GetTracerProvider()
	previousPropagator := otel.GetTextMapPropagator()
	otel.SetTracerProvider(provider)
	otel.SetTextMapPropagator(propagation.TraceContext{})
	t.Cleanup(func() {
		_ = provider.Shutdown(context.Background())
		otel.SetTracerProvider(previousProvider)
		otel.SetTextMapPropagator(previousPropagator)
	})

	firstTrace := "11111111111111111111111111111111"
	secondTrace := "22222222222222222222222222222222"
	first := event()
	first.TraceParent = "00-" + firstTrace + "-1111111111111111-01"
	second := event()
	second.TraceParent = "00-" + secondTrace + "-2222222222222222-01"
	store := &fakeStore{batch: &outbox.Batch{Events: []domain.OutboxEvent{first, second}}}
	relay := &outbox.Relay{Store: store, Publisher: &fakePublisher{}, BatchSize: 10}

	if _, err := relay.Tick(context.Background()); err != nil {
		t.Fatalf("Tick: %v", err)
	}
	byTrace := map[trace.TraceID]int{}
	for _, span := range recorder.Ended() {
		if span.Name() != "outbox.publish" {
			continue
		}
		byTrace[span.SpanContext().TraceID()]++
	}
	firstID, err := trace.TraceIDFromHex(firstTrace)
	if err != nil {
		t.Fatalf("first trace ID: %v", err)
	}
	secondID, err := trace.TraceIDFromHex(secondTrace)
	if err != nil {
		t.Fatalf("second trace ID: %v", err)
	}
	if byTrace[firstID] != 1 || byTrace[secondID] != 1 {
		t.Fatalf("outbox.publish spans by trace = %v, want one span for each event trace", byTrace)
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

func TestPruneOnceUsesTheRetentionWindow(t *testing.T) {
	store := &fakeStore{}
	relay := &outbox.Relay{Store: store, Publisher: &fakePublisher{}, Retention: 24 * time.Hour}

	n, err := relay.PruneOnce(context.Background())
	if err != nil || n != 3 {
		t.Fatalf("PruneOnce = %d, %v; want 3, nil", n, err)
	}
	if store.pruneCalls != 1 {
		t.Fatalf("prune calls = %d, want 1", store.pruneCalls)
	}
	want := time.Now().Add(-24 * time.Hour)
	if delta := store.prunedBefore.Sub(want); delta < -time.Minute || delta > time.Minute {
		t.Fatalf("cutoff = %v, want about %v", store.prunedBefore, want)
	}
}

func TestPruneOnceIsDisabledWithoutRetention(t *testing.T) {
	store := &fakeStore{}
	relay := &outbox.Relay{Store: store, Publisher: &fakePublisher{}}

	n, err := relay.PruneOnce(context.Background())
	if err != nil || n != 0 {
		t.Fatalf("PruneOnce = %d, %v; want 0, nil", n, err)
	}
	if store.pruneCalls != 0 {
		t.Fatalf("prune calls = %d, want 0", store.pruneCalls)
	}
}

func TestRunPrunesOnStart(t *testing.T) {
	store := &fakeStore{pruned: make(chan time.Time, 1)}
	relay := &outbox.Relay{
		Store:     store,
		Publisher: &fakePublisher{},
		Retention: time.Hour,
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- relay.Run(ctx) }()

	select {
	case <-store.pruned:
	case <-time.After(2 * time.Second):
		cancel()
		t.Fatal("relay did not prune at startup")
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("Run: %v", err)
	}
}
