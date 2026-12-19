package embed_test

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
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

type failingBodyReader struct{}

func (failingBodyReader) Read([]byte) (int, error) {
	return 0, errors.New("body read failed")
}

type scriptedTransport struct {
	calls           int
	successOnSecond bool
}

func (t *scriptedTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	t.calls++
	if t.successOnSecond && t.calls > 1 {
		body := `{"data":[{"index":0,"embedding":[0.1,0.2,0.3]}],"usage":{"prompt_tokens":7,"total_tokens":7}}`
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     make(http.Header),
			Body:       io.NopCloser(strings.NewReader(body)),
			Request:    req,
		}, nil
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     make(http.Header),
		Body:       io.NopCloser(failingBodyReader{}),
		Request:    req,
	}, nil
}

type errorTransport struct{ err error }

func (t errorTransport) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, t.err
}

func TestOpenAIAdapterKeepsUnknownUsageAfterBodyReadFailure(t *testing.T) {
	transport := &scriptedTransport{successOnSecond: true}
	client := &embed.OpenAI{
		BaseURL:     "http://provider",
		Model:       "test-model",
		Dim:         3,
		Client:      &http.Client{Transport: transport},
		MaxAttempts: 2,
	}
	vectors, tokens, err := client.EmbedWithUsage(context.Background(), []string{"hello"})
	if err != nil {
		t.Fatalf("EmbedWithUsage: %v", err)
	}
	if len(vectors) != 1 || tokens != 0 {
		t.Fatalf("vectors = %d, tokens = %d, want 1 and 0 for an unknown paid attempt", len(vectors), tokens)
	}
	if transport.calls != 2 {
		t.Fatalf("provider calls = %d, want 2", transport.calls)
	}
}

func TestOpenAIAdapterReportsUnknownUsageAfterExhaustedReadFailures(t *testing.T) {
	client := &embed.OpenAI{
		BaseURL:     "http://provider",
		Model:       "test-model",
		Dim:         3,
		Client:      &http.Client{Transport: &scriptedTransport{}},
		MaxAttempts: 1,
	}
	_, tokens, err := client.EmbedWithUsage(context.Background(), []string{"hello"})
	if err == nil {
		t.Fatal("expected a read failure")
	}
	if tokens != 0 {
		t.Fatalf("tokens = %d, want 0 for unknown usage", tokens)
	}
	if !embed.IsUnknownUsage(err) {
		t.Fatalf("err = %v, want an unknown-usage error", err)
	}
	if embed.IsPermanent(err) {
		t.Fatalf("err = %v, want a transient unknown-usage error", err)
	}
}

func TestOpenAIAdapterMarksAmbiguousTransportFailureUnknownUsage(t *testing.T) {
	client := &embed.OpenAI{
		BaseURL:     "http://provider",
		Model:       "test-model",
		Dim:         3,
		Client:      &http.Client{Transport: errorTransport{err: errors.New("connection reset")}},
		MaxAttempts: 1,
	}
	_, _, err := client.EmbedWithUsage(context.Background(), []string{"hello"})
	if err == nil || !embed.IsUnknownUsage(err) {
		t.Fatalf("err = %v, want an unknown-usage error", err)
	}
}

func TestOpenAIAdapterTreatsDialFailureAsUnbilled(t *testing.T) {
	client := &embed.OpenAI{
		BaseURL: "http://provider",
		Model:   "test-model",
		Dim:     3,
		Client: &http.Client{Transport: errorTransport{err: &net.OpError{
			Op:  "dial",
			Err: errors.New("connection refused"),
		}}},
		MaxAttempts: 1,
	}
	_, _, err := client.EmbedWithUsage(context.Background(), []string{"hello"})
	if err == nil {
		t.Fatal("expected a dial failure")
	}
	if embed.IsUnknownUsage(err) {
		t.Fatalf("err = %v, want a known-unbilled dial failure", err)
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
