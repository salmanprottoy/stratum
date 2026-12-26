// Package testutil holds hermetic doubles shared by the test packages.
package testutil

import (
	"context"
	"fmt"
	"sort"
	"sync"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// FakeRepo implements app.Repository in memory.
type FakeRepo struct {
	Documents map[uuid.UUID]domain.Document
	Outbox    []domain.OutboxEvent
	Keys      map[string]uuid.UUID

	InsertErr    error
	InsertWinner *domain.Document
	FindMisses   int
	FindCalls    int
	DeleteErr    error
	DeleteCalls  int
	RetryErr     error
	mu           sync.Mutex

	VectorHits []domain.SearchHit
	TextHits   []domain.SearchHit
	PingErr    error

	RateLimitWindows map[uuid.UUID]rateLimitWindow
	AISpent          map[string]int64
}

type rateLimitWindow struct {
	start time.Time
	count int
}

func NewFakeRepo() *FakeRepo {
	return &FakeRepo{
		Documents:        make(map[uuid.UUID]domain.Document),
		Keys:             make(map[string]uuid.UUID),
		RateLimitWindows: make(map[uuid.UUID]rateLimitWindow),
		AISpent:          make(map[string]int64),
	}
}

func key(tenantID uuid.UUID, idempotencyKey string) string {
	return tenantID.String() + ":" + idempotencyKey
}

func (f *FakeRepo) FindByIdempotencyKey(_ context.Context, tenantID uuid.UUID, idem string) (domain.Document, error) {
	f.FindCalls++
	if f.FindCalls <= f.FindMisses {
		return domain.Document{}, domain.ErrNotFound
	}
	for _, doc := range f.Documents {
		if doc.TenantID == tenantID && doc.IdempotencyKey == idem {
			return doc, nil
		}
	}
	return domain.Document{}, domain.ErrNotFound
}

func (f *FakeRepo) InsertDocumentWithOutbox(_ context.Context, doc domain.Document, ev domain.OutboxEvent, quota domain.UploadQuota) error {
	if f.InsertErr != nil {
		if f.InsertWinner != nil {
			f.Documents[f.InsertWinner.ID] = *f.InsertWinner
		}
		return f.InsertErr
	}
	if _, exists := f.Documents[doc.ID]; exists {
		return domain.ErrDuplicateKey
	}
	var count, used int64
	for _, existing := range f.Documents {
		if existing.TenantID == doc.TenantID && existing.IdempotencyKey == doc.IdempotencyKey {
			return domain.ErrDuplicateKey
		}
		if existing.TenantID == doc.TenantID {
			count++
			used += existing.ByteSize
		}
	}
	if (quota.MaxDocuments > 0 && count+1 > quota.MaxDocuments) ||
		(quota.MaxBytes > 0 && used+doc.ByteSize > quota.MaxBytes) {
		return domain.ErrUploadQuota
	}
	f.Documents[doc.ID] = doc
	f.Outbox = append(f.Outbox, ev)
	return nil
}

func (f *FakeRepo) GetDocument(_ context.Context, tenantID, documentID uuid.UUID) (domain.Document, error) {
	doc, ok := f.Documents[documentID]
	if !ok || doc.TenantID != tenantID {
		return domain.Document{}, domain.ErrNotFound
	}
	return doc, nil
}

func (f *FakeRepo) ListDocuments(_ context.Context, tenantID uuid.UUID, filter domain.DocumentListFilter) ([]domain.Document, error) {
	docs := make([]domain.Document, 0)
	for _, doc := range f.Documents {
		if doc.TenantID != tenantID {
			continue
		}
		if filter.Status != "" && doc.Status != filter.Status {
			continue
		}
		if filter.BeforeCreatedAt != nil && filter.BeforeID != nil {
			beforeAt := *filter.BeforeCreatedAt
			beforeID := *filter.BeforeID
			if !doc.CreatedAt.Before(beforeAt) && !(doc.CreatedAt.Equal(beforeAt) && doc.ID.String() < beforeID.String()) {
				continue
			}
		}
		docs = append(docs, doc)
	}
	sort.Slice(docs, func(i, j int) bool {
		if !docs[i].CreatedAt.Equal(docs[j].CreatedAt) {
			return docs[i].CreatedAt.After(docs[j].CreatedAt)
		}
		return docs[i].ID.String() > docs[j].ID.String()
	})
	if filter.Limit > 0 && len(docs) > filter.Limit {
		docs = docs[:filter.Limit]
	}
	return docs, nil
}

func (f *FakeRepo) RetryDocumentWithOutbox(_ context.Context, tenantID, documentID uuid.UUID, ev domain.OutboxEvent) (domain.Document, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.RetryErr != nil {
		return domain.Document{}, f.RetryErr
	}
	if ev.TenantID != tenantID {
		return domain.Document{}, domain.ErrInvalid
	}
	doc, ok := f.Documents[documentID]
	if !ok || doc.TenantID != tenantID {
		return domain.Document{}, domain.ErrNotFound
	}
	if doc.Status != domain.StatusFailed {
		return domain.Document{}, domain.ErrNotFailed
	}
	doc.Status = domain.StatusPending
	doc.ErrorCode = nil
	doc.UpdatedAt = ev.CreatedAt
	f.Documents[documentID] = doc
	f.Outbox = append(f.Outbox, ev)
	return doc, nil
}

func (f *FakeRepo) DeleteDocument(_ context.Context, tenantID, documentID uuid.UUID) error {
	f.DeleteCalls++
	if f.DeleteErr != nil {
		return f.DeleteErr
	}
	doc, ok := f.Documents[documentID]
	if !ok || doc.TenantID != tenantID {
		return domain.ErrNotFound
	}
	delete(f.Documents, documentID)
	return nil
}

func (f *FakeRepo) Authenticate(_ context.Context, apiKey string) (uuid.UUID, error) {
	id, ok := f.Keys[apiKey]
	if !ok {
		return uuid.Nil, domain.ErrNotFound
	}
	return id, nil
}

func (f *FakeRepo) SearchVector(_ context.Context, _ uuid.UUID, _ []float32, limit int) ([]domain.SearchHit, error) {
	return truncate(f.VectorHits, limit), nil
}

func (f *FakeRepo) SearchText(_ context.Context, _ uuid.UUID, _ string, limit int) ([]domain.SearchHit, error) {
	return truncate(f.TextHits, limit), nil
}

func (f *FakeRepo) Ping(_ context.Context) error { return f.PingErr }

func (f *FakeRepo) HitRateLimit(_ context.Context, tenantID uuid.UUID, windowStart time.Time, limit int) (int, bool, error) {
	if limit <= 0 {
		return 0, true, nil
	}
	if f.RateLimitWindows == nil {
		f.RateLimitWindows = make(map[uuid.UUID]rateLimitWindow)
	}
	state := f.RateLimitWindows[tenantID]
	if windowStart.After(state.start) {
		state = rateLimitWindow{start: windowStart}
	} else if windowStart.Before(state.start) {
		return limit, false, nil
	}
	if state.count >= limit {
		return state.count, false, nil
	}
	state.count++
	f.RateLimitWindows[tenantID] = state
	return state.count, true, nil
}

func (f *FakeRepo) aiSpendKey(tenantID uuid.UUID, periodStart time.Time) string {
	return tenantID.String() + ":" + periodStart.UTC().Format("2006-01-02")
}

func (f *FakeRepo) ReserveAISpend(_ context.Context, tenantID uuid.UUID, periodStart time.Time, amountMicros, capMicros int64) (bool, error) {
	if amountMicros < 0 || capMicros < 0 {
		return false, fmt.Errorf("ai spend amounts must be non-negative")
	}
	if amountMicros == 0 {
		return true, nil
	}
	if f.AISpent == nil {
		f.AISpent = make(map[string]int64)
	}
	key := f.aiSpendKey(tenantID, periodStart)
	if f.AISpent[key]+amountMicros > capMicros {
		return false, nil
	}
	f.AISpent[key] += amountMicros
	return true, nil
}

func (f *FakeRepo) SettleAISpend(_ context.Context, tenantID uuid.UUID, periodStart time.Time, reservedMicros, actualMicros int64) error {
	if reservedMicros < 0 || actualMicros < 0 {
		return fmt.Errorf("ai spend amounts must be non-negative")
	}
	if f.AISpent == nil {
		f.AISpent = make(map[string]int64)
	}
	key := f.aiSpendKey(tenantID, periodStart)
	next := f.AISpent[key] - reservedMicros + actualMicros
	if next < 0 {
		next = 0
	}
	f.AISpent[key] = next
	return nil
}

// AISpentFor returns the recorded spend for a tenant and month in microdollars.
func (f *FakeRepo) AISpentFor(tenantID uuid.UUID, periodStart time.Time) int64 {
	return f.AISpent[f.aiSpendKey(tenantID, periodStart)]
}

// Seed adds a document to the fake store. Tests use it to stage data.
func (f *FakeRepo) Seed(doc domain.Document) {
	f.Documents[doc.ID] = doc
}

func truncate(in []domain.SearchHit, limit int) []domain.SearchHit {
	if limit > 0 && len(in) > limit {
		return in[:limit]
	}
	return in
}

// String is useful in test failure messages.
func (f *FakeRepo) String() string {
	return fmt.Sprintf("FakeRepo{docs=%d, outbox=%d}", len(f.Documents), len(f.Outbox))
}
