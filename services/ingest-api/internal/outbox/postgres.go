package outbox

import (
	"context"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// PGStore locks outbox rows with FOR UPDATE SKIP LOCKED.
type PGStore struct {
	Pool *pgxpool.Pool
}

func (s *PGStore) LockBatch(ctx context.Context, limit int) (*Batch, error) {
	tx, err := s.Pool.Begin(ctx)
	if err != nil {
		return nil, err
	}

	rows, err := tx.Query(ctx, `
		SELECT id, tenant_id, event_type, correlation_id, trace_parent, payload, created_at
		FROM outbox_events
		WHERE published_at IS NULL
		ORDER BY created_at ASC, id ASC
		LIMIT $1
		FOR UPDATE SKIP LOCKED`, limit)
	if err != nil {
		_ = tx.Rollback(ctx)
		return nil, err
	}
	defer rows.Close()

	var events []domain.OutboxEvent
	for rows.Next() {
		var e domain.OutboxEvent
		if err := rows.Scan(&e.ID, &e.TenantID, &e.EventType, &e.CorrelationID, &e.TraceParent, &e.Payload, &e.CreatedAt); err != nil {
			_ = tx.Rollback(ctx)
			return nil, err
		}
		events = append(events, e)
	}
	if err := rows.Err(); err != nil {
		_ = tx.Rollback(ctx)
		return nil, err
	}
	if len(events) == 0 {
		_ = tx.Rollback(ctx)
		return &Batch{}, nil
	}
	return &Batch{TX: tx, Events: events}, nil
}

func (s *PGStore) MarkPublished(ctx context.Context, b *Batch) error {
	if b == nil || b.TX == nil {
		return nil
	}
	ids := make([]uuid.UUID, 0, len(b.Events))
	for _, e := range b.Events {
		ids = append(ids, e.ID)
	}
	if _, err := b.TX.Exec(ctx,
		`UPDATE outbox_events SET published_at = NOW() WHERE id = ANY($1::uuid[])`, ids); err != nil {
		_ = b.TX.Rollback(ctx)
		return err
	}
	return b.TX.Commit(ctx)
}

func (s *PGStore) Release(ctx context.Context, b *Batch) {
	if b != nil && b.TX != nil {
		_ = b.TX.Rollback(ctx)
	}
}

func (s *PGStore) Unpublished(ctx context.Context) (int64, error) {
	var n int64
	err := s.Pool.QueryRow(ctx,
		`SELECT count(*) FROM outbox_events WHERE published_at IS NULL`).Scan(&n)
	return n, err
}

// PrunePublished deletes audit rows older than the cutoff. Unpublished rows
// are never deleted, even when they are old.
func (s *PGStore) PrunePublished(ctx context.Context, before time.Time) (int64, error) {
	tag, err := s.Pool.Exec(ctx,
		`DELETE FROM outbox_events WHERE published_at IS NOT NULL AND published_at < $1`,
		before)
	if err != nil {
		return 0, err
	}
	return tag.RowsAffected(), nil
}
