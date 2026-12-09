// Package tenant stores the authenticated tenant on the request context.
package tenant

import (
	"context"

	"github.com/google/uuid"
)

type contextKey struct{}

// WithID returns a context that carries the authenticated tenant ID.
func WithID(ctx context.Context, id uuid.UUID) context.Context {
	return context.WithValue(ctx, contextKey{}, id)
}

// IDFrom returns the authenticated tenant ID. The auth middleware always sets
// it before a tenant-scoped handler runs.
func IDFrom(ctx context.Context) (uuid.UUID, bool) {
	id, ok := ctx.Value(contextKey{}).(uuid.UUID)
	return id, ok
}
