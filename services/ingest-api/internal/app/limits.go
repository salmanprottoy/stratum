package app

import (
	"context"
	"fmt"
	"time"

	"github.com/google/uuid"
)

// RateLimitStore atomically counts one request in a tenant's fixed window.
type RateLimitStore interface {
	HitRateLimit(ctx context.Context, tenantID uuid.UUID, windowStart time.Time, limit int) (count int, allowed bool, err error)
}

// RateLimitResult describes the tenant's state after one request.
type RateLimitResult struct {
	Allowed    bool
	Limit      int
	Remaining  int
	ResetAfter time.Duration
}

// RateLimiter enforces a fixed-window request budget per tenant. The store
// keeps the window shared across API replicas.
type RateLimiter struct {
	Store    RateLimitStore
	Requests int
	Window   time.Duration
	Clock    func() time.Time
}

// Allow counts one request for the tenant and reports whether it may proceed.
func (l *RateLimiter) Allow(ctx context.Context, tenantID uuid.UUID) (RateLimitResult, error) {
	if l == nil || l.Requests <= 0 {
		return RateLimitResult{Allowed: true}, nil
	}
	window := l.Window
	if window <= 0 {
		window = time.Minute
	}
	if l.Store == nil {
		return RateLimitResult{}, fmt.Errorf("rate limit store is not configured")
	}
	clockNow := func() time.Time {
		now := time.Now().UTC()
		if l.Clock != nil {
			now = l.Clock().UTC()
		}
		return now
	}
	now := clockNow()
	windowStart := now.Truncate(window)
	count, allowed, err := l.Store.HitRateLimit(ctx, tenantID, windowStart, l.Requests)
	if err != nil {
		return RateLimitResult{}, fmt.Errorf("rate limit: %w", err)
	}
	after := clockNow()
	if count > l.Requests {
		count = l.Requests
	}
	remaining := l.Requests - count
	if remaining < 0 {
		remaining = 0
	}
	return RateLimitResult{
		Allowed:    allowed,
		Limit:      l.Requests,
		Remaining:  remaining,
		ResetAfter: windowStart.Add(window).Sub(after),
	}, nil
}
