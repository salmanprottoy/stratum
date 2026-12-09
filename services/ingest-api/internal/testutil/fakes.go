// Package testutil holds hermetic doubles shared by the test packages.
package testutil

import (
	"context"
	"fmt"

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

	VectorHits []domain.SearchHit
	TextHits   []domain.SearchHit
	PingErr    error
}

func NewFakeRepo() *FakeRepo {
	return &FakeRepo{
		Documents: make(map[uuid.UUID]domain.Document),
		Keys:      make(map[string]uuid.UUID),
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

func (f *FakeRepo) InsertDocumentWithOutbox(_ context.Context, doc domain.Document, ev domain.OutboxEvent) error {
	if f.InsertErr != nil {
		if f.InsertWinner != nil {
			f.Documents[f.InsertWinner.ID] = *f.InsertWinner
		}
		return f.InsertErr
	}
	if _, exists := f.Documents[doc.ID]; exists {
		return domain.ErrDuplicateKey
	}
	for _, existing := range f.Documents {
		if existing.TenantID == doc.TenantID && existing.IdempotencyKey == doc.IdempotencyKey {
			return domain.ErrDuplicateKey
		}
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
