// Package outbox publishes committed events with at-least-once delivery.
package outbox

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"

	"github.com/stratum-project/stratum/services/ingest-api/internal/broker"
	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
	"github.com/stratum-project/stratum/services/ingest-api/internal/telemetry"
)

// Batch is a locked set of unpublished rows. The transaction holds the
// FOR UPDATE SKIP LOCKED locks until MarkPublished commits or Release rolls
// back.
type Batch struct {
	TX     pgx.Tx
	Events []domain.OutboxEvent
}

// Store is the relay's persistence port.
type Store interface {
	LockBatch(ctx context.Context, limit int) (*Batch, error)
	MarkPublished(ctx context.Context, b *Batch) error
	Release(ctx context.Context, b *Batch)
	Unpublished(ctx context.Context) (int64, error)
	PrunePublished(ctx context.Context, before time.Time) (int64, error)
}

// Observer receives relay metrics without coupling the loop to Prometheus.
type Observer interface {
	ObservePublished(n int)
	ObserveError()
	ObserveBacklog(n int64)
}

// Relay polls the outbox and publishes each batch.
type Relay struct {
	Store      Store
	Publisher  broker.Publisher
	BatchSize  int
	Interval   time.Duration
	Log        *slog.Logger
	Observer   Observer
	MaxBackoff time.Duration
	// Retention deletes published rows older than this. Zero keeps every row.
	Retention     time.Duration
	PruneInterval time.Duration
}

// Run ticks until the context is cancelled.
func (r *Relay) Run(ctx context.Context) error {
	if r.BatchSize <= 0 {
		r.BatchSize = 50
	}
	if r.Interval <= 0 {
		r.Interval = 500 * time.Millisecond
	}
	if r.MaxBackoff <= 0 {
		r.MaxBackoff = 30 * time.Second
	}
	log := r.Log
	if log == nil {
		log = slog.Default()
	}

	if r.Retention > 0 {
		if n, err := r.PruneOnce(ctx); err != nil {
			log.Error("outbox prune failed", "error", err)
		} else if n > 0 {
			log.Info("outbox pruned", "rows", n, "retention", r.Retention)
		}
		interval := r.PruneInterval
		if interval <= 0 {
			interval = time.Hour
		}
		go r.pruneLoop(ctx, interval, log)
	}

	backoff := r.Interval
	for {
		if ctx.Err() != nil {
			return nil
		}
		n, err := r.Tick(ctx)
		if err != nil {
			if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
				return nil
			}
			log.Error("outbox publish failed", "error", err, "retry_in", backoff)
			if r.Observer != nil {
				r.Observer.ObserveError()
			}
			select {
			case <-ctx.Done():
				return nil
			case <-time.After(backoff):
			}
			if backoff < r.MaxBackoff {
				backoff *= 2
				if backoff > r.MaxBackoff {
					backoff = r.MaxBackoff
				}
			}
			continue
		}
		backoff = r.Interval
		if n == 0 {
			select {
			case <-ctx.Done():
				return nil
			case <-time.After(r.Interval):
			}
		}
	}
}

// PruneOnce deletes published rows older than the retention window.
func (r *Relay) PruneOnce(ctx context.Context) (int64, error) {
	if r.Retention <= 0 {
		return 0, nil
	}
	return r.Store.PrunePublished(ctx, time.Now().UTC().Add(-r.Retention))
}

func (r *Relay) pruneLoop(ctx context.Context, interval time.Duration, log *slog.Logger) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if _, err := r.PruneOnce(ctx); err != nil && ctx.Err() == nil {
				log.Error("outbox prune failed", "error", err)
			}
		}
	}
}

// Tick publishes one batch. It is exported so tests can drive the loop.
func (r *Relay) Tick(ctx context.Context) (int, error) {
	limit := r.BatchSize
	if limit <= 0 {
		limit = 50
	}
	if r.Observer != nil {
		if backlog, err := r.Store.Unpublished(ctx); err == nil {
			r.Observer.ObserveBacklog(backlog)
		}
	}

	batch, err := r.Store.LockBatch(ctx, limit)
	if err != nil {
		return 0, err
	}
	if batch == nil || len(batch.Events) == 0 {
		r.Store.Release(ctx, batch)
		return 0, nil
	}

	events := make([]broker.Event, 0, len(batch.Events))
	for _, e := range batch.Events {
		events = append(events, broker.EventFromOutbox(e))
	}

	// Every event in a batch may carry a different traceparent. Create one
	// publish span per event so every upload trace has its publish span,
	// independent of where the event falls in the relay batch.
	tracer := otel.Tracer("stratum/outbox-relay")
	spans := make([]trace.Span, 0, len(batch.Events))
	for _, event := range batch.Events {
		_, span := tracer.Start(
			telemetry.ExtractTraceparent(ctx, event.TraceParent),
			"outbox.publish",
		)
		span.SetAttributes(
			attribute.Int("outbox.batch_size", len(events)),
			attribute.String("outbox.event_id", event.ID.String()),
		)
		spans = append(spans, span)
	}
	defer func() {
		for _, span := range spans {
			span.End()
		}
	}()

	if err := r.Publisher.Publish(ctx, events); err != nil {
		// Rollback keeps every row unpublished. A partial broker success is
		// retried, which is why consumers must be idempotent.
		r.Store.Release(ctx, batch)
		return 0, err
	}
	if err := r.Store.MarkPublished(ctx, batch); err != nil {
		return 0, err
	}
	if r.Observer != nil {
		r.Observer.ObservePublished(len(events))
	}
	return len(events), nil
}
