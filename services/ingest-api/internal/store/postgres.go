// Package store implements the persistence port with PostgreSQL and pgx.
package store

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

type Store struct {
	pool *pgxpool.Pool
}

// New opens a pooled connection. Callers must pass a DSN that works through
// PgBouncer transaction pooling (PgBouncer >= 1.21 with prepared statements).
func New(ctx context.Context, dsn string) (*Store, error) {
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil, fmt.Errorf("parse DATABASE_URL: %w", err)
	}
	cfg.MaxConns = 10
	cfg.MinConns = 1
	cfg.MaxConnLifetime = 30 * time.Minute
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, fmt.Errorf("connect: %w", err)
	}
	return &Store{pool: pool}, nil
}

func (s *Store) Close() { s.pool.Close() }

func (s *Store) Pool() *pgxpool.Pool { return s.pool }

func (s *Store) Ping(ctx context.Context) error { return s.pool.Ping(ctx) }

const documentColumns = `id, tenant_id, idempotency_key, filename, content_type, byte_size,
	content_sha256, blob_uri, status, error_code, extracted_meta, created_at, updated_at`

func scanDocument(row pgx.Row) (domain.Document, error) {
	var (
		doc     domain.Document
		status  string
		errCode *string
		meta    []byte
	)
	err := row.Scan(
		&doc.ID, &doc.TenantID, &doc.IdempotencyKey, &doc.Filename, &doc.ContentType,
		&doc.ByteSize, &doc.ContentSHA256, &doc.BlobURI, &status, &errCode, &meta,
		&doc.CreatedAt, &doc.UpdatedAt,
	)
	if err != nil {
		return domain.Document{}, err
	}
	doc.Status = domain.Status(status)
	doc.ErrorCode = errCode
	doc.ExtractedMeta = meta
	return doc, nil
}

func (s *Store) FindByIdempotencyKey(ctx context.Context, tenantID uuid.UUID, key string) (domain.Document, error) {
	row := s.pool.QueryRow(ctx,
		`SELECT `+documentColumns+` FROM documents WHERE tenant_id = $1 AND idempotency_key = $2`,
		tenantID, key)
	doc, err := scanDocument(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return domain.Document{}, domain.ErrNotFound
	}
	return doc, err
}

func (s *Store) GetDocument(ctx context.Context, tenantID, documentID uuid.UUID) (domain.Document, error) {
	row := s.pool.QueryRow(ctx,
		`SELECT `+documentColumns+` FROM documents WHERE tenant_id = $1 AND id = $2`,
		tenantID, documentID)
	doc, err := scanDocument(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return domain.Document{}, domain.ErrNotFound
	}
	return doc, err
}

// DeleteDocument removes the row and, through the foreign key, its chunks.
func (s *Store) DeleteDocument(ctx context.Context, tenantID, documentID uuid.UUID) error {
	tag, err := s.pool.Exec(ctx,
		`DELETE FROM documents WHERE tenant_id = $1 AND id = $2`, tenantID, documentID)
	if err != nil {
		return err
	}
	if tag.RowsAffected() == 0 {
		return domain.ErrNotFound
	}
	return nil
}

// InsertDocumentWithOutbox commits the document and the event in one
// transaction. A unique violation on (tenant_id, idempotency_key) returns
// domain.ErrDuplicateKey so the use case can replay the winner.
func (s *Store) InsertDocumentWithOutbox(ctx context.Context, doc domain.Document, ev domain.OutboxEvent) error {
	meta := doc.ExtractedMeta
	if len(meta) == 0 {
		meta = []byte(`{}`)
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback(ctx) }()

	_, err = tx.Exec(ctx, `
		INSERT INTO documents
			(id, tenant_id, idempotency_key, filename, content_type, byte_size,
			 content_sha256, blob_uri, status, extracted_meta)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)`,
		doc.ID, doc.TenantID, doc.IdempotencyKey, doc.Filename, doc.ContentType,
		doc.ByteSize, doc.ContentSHA256, doc.BlobURI, string(doc.Status), string(meta))
	if err != nil {
		if isUniqueViolation(err) {
			return domain.ErrDuplicateKey
		}
		return err
	}

	_, err = tx.Exec(ctx, `
		INSERT INTO outbox_events (id, tenant_id, event_type, correlation_id, trace_parent, payload)
		VALUES ($1, $2, $3, $4, $5, $6::jsonb)`,
		ev.ID, ev.TenantID, ev.EventType, ev.CorrelationID, ev.TraceParent, string(ev.Payload))
	if err != nil {
		return err
	}
	return tx.Commit(ctx)
}

func (s *Store) Authenticate(ctx context.Context, apiKey string) (uuid.UUID, error) {
	hash := sha256.Sum256([]byte(apiKey))
	var tenantID uuid.UUID
	err := s.pool.QueryRow(ctx,
		`SELECT tenant_id FROM tenant_api_keys WHERE key_hash = $1`,
		hex.EncodeToString(hash[:])).Scan(&tenantID)
	if errors.Is(err, pgx.ErrNoRows) {
		return uuid.Nil, domain.ErrNotFound
	}
	return tenantID, err
}

// SearchVector runs an approximate nearest-neighbour query scoped to one
// tenant. pgvector >= 0.8 lets us request iterative scans so the post-filter
// does not silently shrink the result set (gap 5).
func (s *Store) SearchVector(ctx context.Context, tenantID uuid.UUID, embedding []float32, limit int) ([]domain.SearchHit, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback(ctx) }()

	if err := configureANN(ctx, tx); err != nil {
		return nil, err
	}

	rows, err := tx.Query(ctx, `
		SELECT id, document_id, content, 1 - (embedding <=> $2::halfvec) AS score
		FROM document_chunks
		WHERE tenant_id = $1
		ORDER BY embedding <=> $2::halfvec
		LIMIT $3`,
		tenantID, encodeHalfvec(embedding), limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	hits, err := scanHits(rows)
	if err != nil {
		return nil, err
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, err
	}
	return hits, nil
}

func (s *Store) SearchText(ctx context.Context, tenantID uuid.UUID, query string, limit int) ([]domain.SearchHit, error) {
	rows, err := s.pool.Query(ctx, `
		SELECT id, document_id, content, ts_rank_cd(search_vector, plainto_tsquery('english', $2)) AS score
		FROM document_chunks
		WHERE tenant_id = $1
		  AND search_vector @@ plainto_tsquery('english', $2)
		ORDER BY score DESC, id ASC
		LIMIT $3`,
		tenantID, query, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	return scanHits(rows)
}

func scanHits(rows pgx.Rows) ([]domain.SearchHit, error) {
	var hits []domain.SearchHit
	for rows.Next() {
		var hit domain.SearchHit
		if err := rows.Scan(&hit.ChunkID, &hit.DocumentID, &hit.Content, &hit.Score); err != nil {
			return nil, err
		}
		hits = append(hits, hit)
	}
	return hits, rows.Err()
}

// configureANN enables iterative index scans when the extension supports them.
// Older pgvector versions do not define the GUC, so the check is a no-op there.
func configureANN(ctx context.Context, tx pgx.Tx) error {
	var setting pgtype.Text
	if err := tx.QueryRow(ctx, `SELECT current_setting('hnsw.iterative_scan', true)`).Scan(&setting); err != nil {
		return err
	}
	if !setting.Valid {
		return nil
	}
	if _, err := tx.Exec(ctx, `SET LOCAL hnsw.iterative_scan = strict_order`); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `SET LOCAL hnsw.ef_search = 100`); err != nil {
		return err
	}
	return nil
}

// encodeHalfvec renders a float32 slice as a halfvec literal. Sending text
// avoids a driver dependency and works through PgBouncer.
func encodeHalfvec(v []float32) string {
	var b strings.Builder
	b.Grow(len(v)*8 + 2)
	b.WriteByte('[')
	for i, f := range v {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(strconv.FormatFloat(float64(f), 'g', -1, 32))
	}
	b.WriteByte(']')
	return b.String()
}

func isUniqueViolation(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "23505"
}
