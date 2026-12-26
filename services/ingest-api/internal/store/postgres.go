// Package store implements the persistence port with PostgreSQL and pgx.
package store

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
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

// ListDocuments returns one tenant-scoped page ordered by (created_at, id)
// descending. The optional keyset cursor keeps pages stable across inserts.
func (s *Store) ListDocuments(ctx context.Context, tenantID uuid.UUID, filter domain.DocumentListFilter) ([]domain.Document, error) {
	if filter.Limit < 1 {
		return nil, fmt.Errorf("%w: limit must be at least 1", domain.ErrInvalid)
	}
	if (filter.BeforeCreatedAt == nil) != (filter.BeforeID == nil) {
		return nil, fmt.Errorf("%w: cursor must include both time and ID", domain.ErrInvalid)
	}
	var query strings.Builder
	query.WriteString(`SELECT ` + documentColumns + ` FROM documents WHERE tenant_id = $1`)
	args := []any{tenantID}
	if filter.Status != "" {
		args = append(args, string(filter.Status))
		fmt.Fprintf(&query, ` AND status = $%d`, len(args))
	}
	if filter.BeforeCreatedAt != nil {
		args = append(args, *filter.BeforeCreatedAt, *filter.BeforeID)
		fmt.Fprintf(&query, ` AND (created_at, id) < ($%d, $%d)`, len(args)-1, len(args))
	}
	args = append(args, filter.Limit)
	fmt.Fprintf(&query, ` ORDER BY created_at DESC, id DESC LIMIT $%d`, len(args))

	rows, err := s.pool.Query(ctx, query.String(), args...)
	if err != nil {
		return nil, fmt.Errorf("list documents query: %w", err)
	}
	defer rows.Close()
	docs := make([]domain.Document, 0, filter.Limit)
	for rows.Next() {
		doc, err := scanDocument(rows)
		if err != nil {
			return nil, fmt.Errorf("list documents scan: %w", err)
		}
		docs = append(docs, doc)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("list documents iterate: %w", err)
	}
	return docs, nil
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
func (s *Store) InsertDocumentWithOutbox(ctx context.Context, doc domain.Document, ev domain.OutboxEvent, quota domain.UploadQuota) error {
	meta := doc.ExtractedMeta
	if len(meta) == 0 {
		meta = []byte(`{}`)
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback(ctx) }()

	if quota.MaxDocuments > 0 || quota.MaxBytes > 0 {
		var locked uuid.UUID
		if err := tx.QueryRow(ctx, `SELECT id FROM tenants WHERE id = $1 FOR UPDATE`, doc.TenantID).Scan(&locked); err != nil {
			if errors.Is(err, pgx.ErrNoRows) {
				return domain.ErrNotFound
			}
			return err
		}
		var count, used int64
		if err := tx.QueryRow(ctx, `
			SELECT count(*), COALESCE(sum(byte_size), 0)::bigint
			  FROM documents
			 WHERE tenant_id = $1`, doc.TenantID).Scan(&count, &used); err != nil {
			return err
		}
		if (quota.MaxDocuments > 0 && count+1 > quota.MaxDocuments) ||
			(quota.MaxBytes > 0 && used+doc.ByteSize > quota.MaxBytes) {
			var replay bool
			if err := tx.QueryRow(ctx, `
				SELECT EXISTS (
					SELECT 1 FROM documents WHERE tenant_id = $1 AND idempotency_key = $2
				)`, doc.TenantID, doc.IdempotencyKey).Scan(&replay); err != nil {
				return err
			}
			if replay {
				return domain.ErrDuplicateKey
			}
			return domain.ErrUploadQuota
		}
	}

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

// RetryDocumentWithOutbox returns a tenant's FAILED document to PENDING and
// inserts its new outbox event in one transaction. A lock on the row makes
// concurrent retries queue at most one event.
func (s *Store) RetryDocumentWithOutbox(ctx context.Context, tenantID, documentID uuid.UUID, ev domain.OutboxEvent) (domain.Document, error) {
	if ev.TenantID != tenantID {
		return domain.Document{}, fmt.Errorf("%w: event tenant does not match document tenant", domain.ErrInvalid)
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return domain.Document{}, fmt.Errorf("retry document begin: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()

	var status string
	err = tx.QueryRow(ctx,
		`SELECT status FROM documents WHERE tenant_id = $1 AND id = $2 FOR UPDATE`,
		tenantID, documentID).Scan(&status)
	if errors.Is(err, pgx.ErrNoRows) {
		return domain.Document{}, domain.ErrNotFound
	}
	if err != nil {
		return domain.Document{}, fmt.Errorf("retry document lock: %w", err)
	}
	if domain.Status(status) != domain.StatusFailed {
		return domain.Document{}, domain.ErrNotFailed
	}

	row := tx.QueryRow(ctx, `
		UPDATE documents
		   SET status = 'PENDING',
		       processing_started_at = NULL,
		       error_code = NULL,
		       claim_token = NULL
		 WHERE tenant_id = $1 AND id = $2
		RETURNING `+documentColumns,
		tenantID, documentID)
	doc, err := scanDocument(row)
	if err != nil {
		return domain.Document{}, fmt.Errorf("retry document update: %w", err)
	}
	_, err = tx.Exec(ctx, `
		INSERT INTO outbox_events (id, tenant_id, event_type, correlation_id, trace_parent, payload)
		VALUES ($1, $2, $3, $4, $5, $6::jsonb)`,
		ev.ID, tenantID, ev.EventType, ev.CorrelationID, ev.TraceParent, string(ev.Payload))
	if err != nil {
		return domain.Document{}, fmt.Errorf("retry document outbox insert: %w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return domain.Document{}, fmt.Errorf("retry document commit: %w", err)
	}
	return doc, nil
}

// HitRateLimit atomically counts one request in a fixed tenant window. It
// returns allowed=false when the limit is already reached.
func (s *Store) HitRateLimit(ctx context.Context, tenantID uuid.UUID, windowStart time.Time, limit int) (int, bool, error) {
	if limit <= 0 {
		return 0, true, nil
	}
	var count int
	err := s.pool.QueryRow(ctx, `
		INSERT INTO tenant_rate_limit_state (tenant_id, window_start, request_count)
		VALUES ($1, $2, 1)
		ON CONFLICT (tenant_id) DO UPDATE
		   SET window_start = EXCLUDED.window_start,
		       request_count = CASE
		           WHEN tenant_rate_limit_state.window_start = EXCLUDED.window_start
		               THEN tenant_rate_limit_state.request_count + 1
		           ELSE 1
		       END,
		       updated_at = NOW()
		 WHERE tenant_rate_limit_state.window_start < EXCLUDED.window_start
		    OR (tenant_rate_limit_state.window_start = EXCLUDED.window_start
		        AND tenant_rate_limit_state.request_count < $3)
		RETURNING request_count`, tenantID, windowStart, limit).Scan(&count)
	if errors.Is(err, pgx.ErrNoRows) {
		return limit, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	return count, true, nil
}

// ReserveAISpend atomically adds a conservative reservation when the tenant's
// monthly spend stays within capMicros.
func (s *Store) ReserveAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, amountMicros, capMicros int64) (bool, error) {
	if amountMicros < 0 || capMicros < 0 {
		return false, fmt.Errorf("ai spend amounts must be non-negative")
	}
	if amountMicros == 0 {
		return true, nil
	}
	if amountMicros > capMicros {
		return false, nil
	}
	var spent int64
	err := s.pool.QueryRow(ctx, `
		INSERT INTO tenant_ai_spend (tenant_id, period_start, spent_microdollars)
		SELECT $1::uuid, $2::date, $3::bigint
		 WHERE $3::bigint <= $4::bigint
		ON CONFLICT (tenant_id, period_start) DO UPDATE
		   SET spent_microdollars = tenant_ai_spend.spent_microdollars + EXCLUDED.spent_microdollars,
		       updated_at = NOW()
		 WHERE tenant_ai_spend.spent_microdollars + EXCLUDED.spent_microdollars <= $4
		RETURNING spent_microdollars`,
		tenantID, periodStart.UTC().Format("2006-01-02"), amountMicros, capMicros).Scan(&spent)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

// SettleAISpend replaces a reservation with its actual cost. A provider error
// calls it with actualMicros=0 to release the reservation.
func (s *Store) SettleAISpend(ctx context.Context, tenantID uuid.UUID, periodStart time.Time, reservedMicros, actualMicros int64) error {
	if reservedMicros < 0 || actualMicros < 0 {
		return fmt.Errorf("ai spend amounts must be non-negative")
	}
	_, err := s.pool.Exec(ctx, `
		UPDATE tenant_ai_spend
		   SET spent_microdollars = GREATEST(spent_microdollars - $3 + $4, 0),
		       updated_at = NOW()
		 WHERE tenant_id = $1 AND period_start = $2::date`,
		tenantID, periodStart.UTC().Format("2006-01-02"), reservedMicros, actualMicros)
	return err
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

// SearchText normalizes the query to English lexemes and ORs them. The
// plainto_tsquery form is added as an all-term rank boost, so short keyword
// queries still put chunks that contain every term first. The text search
// configuration removes stop words. A query with only stop words returns no
// hits. The OR query uses the simple configuration so lexemes already produced
// by to_tsvector are not stemmed a second time. Dotted identifiers such as
// documents.uploaded.v1.retry are one lexeme
// in PostgreSQL, so the query also contributes lexemes from the dot-split form.
// This keeps the raw slash form (for example kafka/redpanda) and lets a dotted
// event name match prose that uses "retry".
//
// Dotted queries use ts_rank and a small count boost for the last segment. The
// last segment is the action (retry, dlq), and a direct prose explanation often
// repeats it more than a checklist that only mentions it. Other queries keep
// the cover-density rank used by the existing keyword and paraphrase paths.
func (s *Store) SearchText(ctx context.Context, tenantID uuid.UUID, query string, limit int) ([]domain.SearchHit, error) {
	action := textDottedAction(query)
	rows, err := s.pool.Query(ctx, `
		WITH params AS (
			SELECT $2::text AS query
		), terms AS (
			SELECT lexeme
			FROM params, unnest(tsvector_to_array(to_tsvector('english', params.query))) AS lexeme
			UNION
			SELECT lexeme
			FROM params, unnest(tsvector_to_array(to_tsvector('english', replace(params.query, '.', ' ')))) AS lexeme
		), q AS (
			SELECT
				to_tsquery('simple', string_agg(quote_literal(lexeme), ' | ')) AS any_terms,
				plainto_tsquery('english', (SELECT query FROM params)) AS all_terms
			FROM terms
		)
		SELECT id, document_id, content,
			CASE WHEN $3 <> '' THEN
				ts_rank(search_vector, q.any_terms)
				+ ts_rank(search_vector, q.all_terms)
				+ 0.01 * (length(lower(content)) - length(replace(lower(content), lower($3), '')))
					/ length($3)
			ELSE
				ts_rank_cd(search_vector, q.any_terms)
				+ ts_rank_cd(search_vector, q.all_terms)
			END AS score
		FROM document_chunks, q
		WHERE tenant_id = $1
		  AND q.any_terms IS NOT NULL
		  AND search_vector @@ q.any_terms
		ORDER BY score DESC, id ASC
		LIMIT $4`,
		tenantID, query, action, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	return scanHits(rows)
}

var (
	dottedIdentifier = regexp.MustCompile(`^[A-Za-z0-9_-]{2,}(?:\.[A-Za-z0-9_-]{2,})+$`)
	dottedAction     = regexp.MustCompile(`^[A-Za-z]{2,}$`)
)

// textDottedAction returns the action segment of a valid dotted identifier in
// the query, for example "retry" from documents.uploaded.v1.retry. Every
// segment must be at least two characters, and the final segment must be an
// alphabetic word of at least two letters. A sentence
// period, decimal, version number, IP address, abbreviation, or malformed
// segment does not activate the dotted ranking path.
func textDottedAction(query string) string {
	for _, field := range strings.Fields(query) {
		token := strings.Trim(field, `.,;:!?()[]{}<>"'`)
		if !dottedIdentifier.MatchString(token) {
			continue
		}
		action := token[strings.LastIndex(token, ".")+1:]
		if dottedAction.MatchString(action) {
			return action
		}
	}
	return ""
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
