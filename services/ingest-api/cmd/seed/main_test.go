package main

import (
	"strings"
	"testing"
)

func TestResolveAPIKey(t *testing.T) {
	t.Run("flag takes precedence over env", func(t *testing.T) {
		got, err := resolveAPIKey("sk_flag", "sk_env")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if got != "sk_flag" {
			t.Fatalf("got %q, want %q", got, "sk_flag")
		}
	})

	t.Run("falls back to env when flag is empty", func(t *testing.T) {
		got, err := resolveAPIKey("", "sk_env")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if got != "sk_env" {
			t.Fatalf("got %q, want %q", got, "sk_env")
		}
	})

	t.Run("generates random key when both are empty", func(t *testing.T) {
		got, err := resolveAPIKey("", "")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if !strings.HasPrefix(got, "sk_stratum_") || len(got) <= len("sk_stratum_") {
			t.Fatalf("unexpected generated key: %q", got)
		}
	})
}
