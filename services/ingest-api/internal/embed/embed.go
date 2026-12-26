// Package embed provides deterministic local embeddings and an
// OpenAI-compatible HTTP adapter.
package embed

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"strings"
	"time"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// Config selects the provider.
type Config struct {
	Provider string // fake | openai
	BaseURL  string
	APIKey   string
	Model    string
	Dim      int
}

// New returns the configured embedder.
func New(cfg Config) (Embedder, error) {
	provider := cfg.Provider
	if provider == "" {
		provider = "fake"
	}
	switch provider {
	case "fake":
		dim := cfg.Dim
		if dim <= 0 {
			dim = 1536
		}
		return &Fake{Dim: dim}, nil
	case "openai":
		if cfg.BaseURL == "" {
			return nil, fmt.Errorf("embedding: base URL is required")
		}
		if cfg.Model == "" {
			return nil, fmt.Errorf("embedding: model is required")
		}
		dim := cfg.Dim
		if dim <= 0 {
			dim = 1536
		}
		return &OpenAI{
			BaseURL: strings.TrimRight(cfg.BaseURL, "/"),
			APIKey:  cfg.APIKey,
			Model:   cfg.Model,
			Dim:     dim,
			Client:  &http.Client{Timeout: 30 * time.Second},
		}, nil
	default:
		return nil, fmt.Errorf("embedding: unknown provider %q", provider)
	}
}

// Embedder is the port.
type Embedder interface {
	Embed(ctx context.Context, texts []string) ([][]float32, error)
}

// PermanentError marks a provider failure that a retry cannot fix. The
// provider may already have billed the response, so callers keep the spend
// reservation charged.
type PermanentError struct {
	Err error
}

func (e *PermanentError) Error() string {
	if e == nil || e.Err == nil {
		return "permanent embedding error"
	}
	return e.Err.Error()
}

func (e *PermanentError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.Err
}

// Is lets application code match permanent provider failures via domain errors.
func (e *PermanentError) Is(target error) bool {
	return target == domain.ErrProviderPermanent
}

// IsPermanent reports whether err is a permanent provider failure.
func IsPermanent(err error) bool {
	var permanent *PermanentError
	return errors.As(err, &permanent)
}

func permanentf(format string, args ...any) error {
	return &PermanentError{Err: fmt.Errorf(format, args...)}
}

// UnknownUsageError marks a provider failure where an attempt may have been
// billed but its usage could not be read.
type UnknownUsageError struct {
	Err error
}

func (e *UnknownUsageError) Error() string {
	if e == nil || e.Err == nil {
		return "embedding provider usage is unknown"
	}
	return e.Err.Error()
}

func (e *UnknownUsageError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.Err
}

// Is lets application code match unknown-usage failures via domain errors.
func (e *UnknownUsageError) Is(target error) bool {
	return target == domain.ErrProviderUnknownUsage
}

// IsUnknownUsage reports whether err may represent a billed provider attempt
// with unknown token usage.
func IsUnknownUsage(err error) bool {
	var unknown *UnknownUsageError
	return errors.As(err, &unknown)
}

// Fake produces stable vectors from SHA-256 so tests and €0 local runs work.
type Fake struct {
	Dim int
}

func (f *Fake) Embed(_ context.Context, texts []string) ([][]float32, error) {
	out := make([][]float32, 0, len(texts))
	for _, text := range texts {
		out = append(out, fakeVector(text, f.Dim))
	}
	return out, nil
}

func fakeVector(text string, dim int) []float32 {
	if dim <= 0 {
		dim = 1536
	}
	seed := sha256Sum(text)
	v := make([]float32, dim)
	var norm float64
	for i := range v {
		x := math.Sin((float64(seed[i%32])+1)*0.017 + float64(i)*0.731)
		v[i] = float32(x)
		norm += x * x
	}
	if norm == 0 {
		v[0] = 1
		return v
	}
	scale := float32(1 / math.Sqrt(norm))
	for i := range v {
		v[i] *= scale
	}
	return v
}

// OpenAI calls an OpenAI-compatible /embeddings endpoint.
type OpenAI struct {
	BaseURL     string
	APIKey      string
	Model       string
	Dim         int
	Client      *http.Client
	MaxAttempts int
}

// Attempts returns the maximum number of provider calls for one Embed call.
func (o *OpenAI) Attempts() int {
	if o.MaxAttempts > 0 {
		return o.MaxAttempts
	}
	return 3
}

func (o *OpenAI) Embed(ctx context.Context, texts []string) ([][]float32, error) {
	vectors, _, err := o.EmbedWithUsage(ctx, texts)
	return vectors, err
}

// EmbedWithUsage also returns the provider's reported token count when present.
// It returns zero tokens when any attempt may have been billed but its usage
// is unknown, so callers keep the full conservative reservation charged.
func (o *OpenAI) EmbedWithUsage(ctx context.Context, texts []string) ([][]float32, int, error) {
	if len(texts) == 0 {
		return nil, 0, nil
	}
	body, err := json.Marshal(map[string]any{"model": o.Model, "input": texts})
	if err != nil {
		return nil, 0, err
	}
	var lastErr error
	var billedTokens int
	unknownUsage := false
	for attempt := 0; attempt < o.Attempts(); attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				if unknownUsage {
					return nil, 0, &UnknownUsageError{Err: ctx.Err()}
				}
				return nil, billedTokens, ctx.Err()
			case <-time.After(time.Duration(attempt) * 250 * time.Millisecond):
			}
		}
		vectors, tokens, ambiguous, err := o.once(ctx, body)
		if ambiguous {
			unknownUsage = true
		}
		if tokens > 0 {
			billedTokens += tokens
		}
		if err == nil {
			if unknownUsage {
				return vectors, 0, nil
			}
			return vectors, billedTokens, nil
		}
		lastErr = err
		if IsPermanent(err) {
			break
		}
	}
	if unknownUsage {
		return nil, 0, &UnknownUsageError{Err: lastErr}
	}
	return nil, billedTokens, lastErr
}

func (o *OpenAI) once(ctx context.Context, body []byte) ([][]float32, int, bool, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, o.BaseURL+"/embeddings", bytes.NewReader(body))
	if err != nil {
		return nil, 0, false, err
	}
	req.Header.Set("Content-Type", "application/json")
	if o.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+o.APIKey)
	}
	resp, err := o.Client.Do(req)
	if err != nil {
		return nil, 0, requestMayHaveBeenBilled(err), err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 32<<20))
	if err != nil {
		if resp.StatusCode >= 200 && resp.StatusCode <= 299 {
			return nil, 0, true, err
		}
		return nil, 0, false, statusError(resp.StatusCode, nil)
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return nil, 0, false, statusError(resp.StatusCode, payload)
	}
	var parsed struct {
		Data []struct {
			Embedding []float32 `json:"embedding"`
			Index     int       `json:"index"`
		} `json:"data"`
		Usage struct {
			PromptTokens int `json:"prompt_tokens"`
			TotalTokens  int `json:"total_tokens"`
		} `json:"usage"`
	}
	if err := json.Unmarshal(payload, &parsed); err != nil {
		return nil, 0, true, &PermanentError{Err: err}
	}
	tokens := parsed.Usage.TotalTokens
	if tokens == 0 {
		tokens = parsed.Usage.PromptTokens
	}
	if len(parsed.Data) == 0 {
		return nil, tokens, false, permanentf("embedding provider returned no vectors")
	}
	out := make([][]float32, len(parsed.Data))
	for _, item := range parsed.Data {
		if item.Index < 0 || item.Index >= len(out) {
			return nil, tokens, false, permanentf("embedding provider returned index %d for %d vectors", item.Index, len(out))
		}
		if len(item.Embedding) != o.Dim {
			return nil, tokens, false, permanentf("embedding dimension %d does not match configured %d", len(item.Embedding), o.Dim)
		}
		out[item.Index] = item.Embedding
	}
	return out, tokens, false, nil
}

func statusError(statusCode int, payload []byte) error {
	err := fmt.Errorf("embedding provider status %d: %s", statusCode, string(payload))
	if statusCode >= 400 && statusCode < 500 &&
		statusCode != http.StatusRequestTimeout &&
		statusCode != http.StatusTooManyRequests {
		return &PermanentError{Err: err}
	}
	return err
}

func requestMayHaveBeenBilled(err error) bool {
	var opErr *net.OpError
	if errors.As(err, &opErr) && opErr.Op == "dial" {
		return false
	}
	return true
}
