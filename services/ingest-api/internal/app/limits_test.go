package app_test

import (
	"context"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/stratum-project/stratum/services/ingest-api/internal/app"
	"github.com/stratum-project/stratum/services/ingest-api/internal/testutil"
)

type advancingRateStore struct {
	repo  *testutil.FakeRepo
	now   *time.Time
	delay time.Duration
}

func (s advancingRateStore) HitRateLimit(ctx context.Context, tenantID uuid.UUID, windowStart time.Time, limit int) (int, bool, error) {
	count, allowed, err := s.repo.HitRateLimit(ctx, tenantID, windowStart, limit)
	*s.now = s.now.Add(s.delay)
	return count, allowed, err
}

func TestRateLimiterExcludesStoreLatencyFromResetAfter(t *testing.T) {
	repo := testutil.NewFakeRepo()
	now := time.Date(2026, 12, 19, 12, 0, 30, 0, time.UTC)
	limiter := &app.RateLimiter{
		Store: advancingRateStore{
			repo:  repo,
			now:   &now,
			delay: 10 * time.Second,
		},
		Requests: 1,
		Window:   time.Minute,
		Clock:    func() time.Time { return now },
	}

	result, err := limiter.Allow(context.Background(), uuid.New())
	if err != nil {
		t.Fatalf("Allow: %v", err)
	}
	if !result.Allowed || result.ResetAfter != 20*time.Second {
		t.Fatalf("result = %+v, want reset after 20s excluding store latency", result)
	}
}

func TestRateLimiterAllowsUpToTheLimitThenResets(t *testing.T) {
	repo := testutil.NewFakeRepo()
	now := time.Date(2026, 12, 19, 12, 0, 30, 0, time.UTC)
	limiter := &app.RateLimiter{
		Store:    repo,
		Requests: 2,
		Window:   time.Minute,
		Clock:    func() time.Time { return now },
	}
	tenantID := uuid.New()

	first, err := limiter.Allow(context.Background(), tenantID)
	if err != nil {
		t.Fatalf("first Allow: %v", err)
	}
	if !first.Allowed || first.Limit != 2 || first.Remaining != 1 || first.ResetAfter != 30*time.Second {
		t.Fatalf("first result = %+v", first)
	}
	second, err := limiter.Allow(context.Background(), tenantID)
	if err != nil {
		t.Fatalf("second Allow: %v", err)
	}
	if !second.Allowed || second.Remaining != 0 {
		t.Fatalf("second result = %+v", second)
	}
	third, err := limiter.Allow(context.Background(), tenantID)
	if err != nil {
		t.Fatalf("third Allow: %v", err)
	}
	if third.Allowed || third.Remaining != 0 {
		t.Fatalf("third result = %+v, want denied", third)
	}

	now = now.Add(time.Minute)
	next, err := limiter.Allow(context.Background(), tenantID)
	if err != nil {
		t.Fatalf("next window Allow: %v", err)
	}
	if !next.Allowed || next.Remaining != 1 {
		t.Fatalf("next window result = %+v", next)
	}
}

func TestRateLimiterKeepsTenantsSeparate(t *testing.T) {
	repo := testutil.NewFakeRepo()
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	limiter := &app.RateLimiter{
		Store:    repo,
		Requests: 1,
		Window:   time.Minute,
		Clock:    func() time.Time { return now },
	}
	firstTenant := uuid.New()
	secondTenant := uuid.New()

	if result, err := limiter.Allow(context.Background(), firstTenant); err != nil || !result.Allowed {
		t.Fatalf("first tenant first request = %+v, %v", result, err)
	}
	if result, err := limiter.Allow(context.Background(), firstTenant); err != nil || result.Allowed {
		t.Fatalf("first tenant second request = %+v, %v, want denied", result, err)
	}
	if result, err := limiter.Allow(context.Background(), secondTenant); err != nil || !result.Allowed {
		t.Fatalf("second tenant request = %+v, %v, want allowed", result, err)
	}
}

func TestHitRateLimitDoesNotResetANewerWindow(t *testing.T) {
	repo := testutil.NewFakeRepo()
	tenantID := uuid.New()
	ctx := context.Background()
	newer := time.Date(2026, 12, 19, 12, 1, 0, 0, time.UTC)
	older := newer.Add(-time.Minute)

	for want := 1; want <= 2; want++ {
		count, allowed, err := repo.HitRateLimit(ctx, tenantID, newer, 2)
		if err != nil || !allowed || count != want {
			t.Fatalf("newer hit %d = %d, %v, %v", want, count, allowed, err)
		}
	}
	if _, allowed, err := repo.HitRateLimit(ctx, tenantID, older, 2); err != nil || allowed {
		t.Fatalf("older window = allowed %v, err %v, want denied", allowed, err)
	}
	if _, allowed, err := repo.HitRateLimit(ctx, tenantID, newer, 2); err != nil || allowed {
		t.Fatalf("newer window after stale hit = allowed %v, err %v, want still denied", allowed, err)
	}
}

func TestRateLimiterIsDisabledWhenRequestsIsZero(t *testing.T) {
	limiter := &app.RateLimiter{Requests: 0, Window: time.Minute}
	result, err := limiter.Allow(context.Background(), uuid.New())
	if err != nil || !result.Allowed || result.Limit != 0 {
		t.Fatalf("result = %+v, err = %v", result, err)
	}
}
