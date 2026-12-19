package app

import (
	"math"
	"testing"
)

func TestTokenCostMicrosRoundsUp(t *testing.T) {
	cases := []struct {
		tokens int
		price  int64
		want   int64
	}{
		{0, 20_000, 0},
		{7, 20_000, 1},
		{1_000_000, 20_000, 20_000},
		{1, 1, 1},
		{1, 1_000_001, 2},
	}
	for _, tc := range cases {
		if got := tokenCostMicros(tc.tokens, tc.price); got != tc.want {
			t.Fatalf("tokenCostMicros(%d, %d) = %d, want %d", tc.tokens, tc.price, got, tc.want)
		}
	}
}

func TestTokenCostMicrosDoesNotOverflow(t *testing.T) {
	if got, want := tokenCostMicros(4, 1<<62), int64(18_446_744_073_710); got != want {
		t.Fatalf("tokenCostMicros(4, 1<<62) = %d, want %d", got, want)
	}
	if got := tokenCostMicros(4_000_000, 1<<62); got != math.MaxInt64 {
		t.Fatalf("oversized token cost = %d, want MaxInt64", got)
	}
}

func TestReservationCostMicrosClampsOverflow(t *testing.T) {
	maxInt := int(^uint(0) >> 1)
	if got := reservationCostMicros(2, maxInt/2+1, 1<<62); got != math.MaxInt64 {
		t.Fatalf("overflowing retry reservation = %d, want MaxInt64", got)
	}
	if got, want := reservationCostMicros(10, 0, 20_000), tokenCostMicros(10, 20_000); got != want {
		t.Fatalf("reservation with invalid attempts = %d, want single-attempt cost %d", got, want)
	}
}
