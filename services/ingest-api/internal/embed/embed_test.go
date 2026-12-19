package embed_test

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/stratum-project/stratum/services/ingest-api/internal/embed"
)

func TestFakeIsDeterministicAndNormalized(t *testing.T) {
	f := &embed.Fake{Dim: 1536}
	ctx := context.Background()

	first, err := f.Embed(ctx, []string{"alpha", "beta"})
	if err != nil {
		t.Fatalf("Embed: %v", err)
	}
	second, err := f.Embed(ctx, []string{"alpha"})
	if err != nil {
		t.Fatalf("Embed: %v", err)
	}
	if len(first) != 2 || len(first[0]) != 1536 {
		t.Fatalf("shape = %d x %d", len(first), len(first[0]))
	}
	if first[0][0] != second[0][0] || first[0][100] != second[0][100] {
		t.Fatal("same text produced different vectors")
	}
	var norm float64
	for _, v := range first[0] {
		norm += float64(v) * float64(v)
	}
	if math.Abs(norm-1) > 1e-4 {
		t.Fatalf("norm = %f, want 1", norm)
	}
	if first[0][0] == first[1][0] {
		t.Fatal("different texts produced identical vectors")
	}
}

func TestOpenAIAdapterParsesVectors(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/embeddings" {
			t.Errorf("path = %s", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer test-key" {
			t.Errorf("authorization = %q", got)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": []map[string]any{
				{"index": 0, "embedding": []float32{0.1, 0.2, 0.3}},
			},
		})
	}))
	defer server.Close()

	client, err := embed.New(embed.Config{
		Provider: "openai",
		BaseURL:  server.URL,
		APIKey:   "test-key",
		Model:    "test-model",
		Dim:      3,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	vectors, err := client.Embed(context.Background(), []string{"hello"})
	if err != nil {
		t.Fatalf("Embed: %v", err)
	}
	if len(vectors) != 1 || len(vectors[0]) != 3 || vectors[0][2] != 0.3 {
		t.Fatalf("vectors = %+v", vectors)
	}
}

func TestOpenAIAdapterReportsTokenUsage(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data":  []map[string]any{{"index": 0, "embedding": []float32{0.1, 0.2, 0.3}}},
			"usage": map[string]any{"prompt_tokens": 7, "total_tokens": 7},
		})
	}))
	defer server.Close()

	client, err := embed.New(embed.Config{
		Provider: "openai",
		BaseURL:  server.URL,
		APIKey:   "test-key",
		Model:    "test-model",
		Dim:      3,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	usageClient, ok := client.(interface {
		EmbedWithUsage(context.Context, []string) ([][]float32, int, error)
	})
	if !ok {
		t.Fatal("OpenAI embedder does not report token usage")
	}
	vectors, tokens, err := usageClient.EmbedWithUsage(context.Background(), []string{"hello"})
	if err != nil {
		t.Fatalf("EmbedWithUsage: %v", err)
	}
	if len(vectors) != 1 || tokens != 7 {
		t.Fatalf("vectors = %d, tokens = %d, want 1 and 7", len(vectors), tokens)
	}
}

func TestOpenAIAdapterRejectsWrongDimension(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": []map[string]any{{"index": 0, "embedding": []float32{0.1, 0.2}}},
		})
	}))
	defer server.Close()

	client, err := embed.New(embed.Config{
		Provider: "openai",
		BaseURL:  server.URL,
		Model:    "test-model",
		Dim:      1536,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if _, err := client.Embed(context.Background(), []string{"hello"}); err == nil {
		t.Fatal("expected a dimension mismatch error")
	} else if !embed.IsPermanent(err) {
		t.Fatalf("err = %v, want a permanent error", err)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("provider calls = %d, want 1 for a permanent response", got)
	}
}

func TestOpenAIAdapterMarksServerErrorsTransient(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer server.Close()

	client, err := embed.New(embed.Config{
		Provider: "openai",
		BaseURL:  server.URL,
		Model:    "test-model",
		Dim:      1536,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if _, err := client.Embed(context.Background(), []string{"hello"}); err == nil {
		t.Fatal("expected an error")
	} else if embed.IsPermanent(err) {
		t.Fatalf("err = %v, want a transient error", err)
	}
	if got := calls.Load(); got != 3 {
		t.Fatalf("provider calls = %d, want 3 retries", got)
	}
}
