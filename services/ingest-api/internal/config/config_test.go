package config_test

import (
	"strings"
	"testing"
	"time"

	"github.com/stratum-project/stratum/services/ingest-api/internal/config"
)

func setValid(t *testing.T) {
	t.Helper()
	t.Setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
	t.Setenv("BROKER_BACKEND", "kafka")
	t.Setenv("KAFKA_BROKERS", "localhost:19092")
	t.Setenv("STORAGE_BACKEND", "azurite")
	t.Setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
	t.Setenv("EMBEDDING_PROVIDER", "fake")
}

func TestLoadAcceptsTheLocalDefaults(t *testing.T) {
	setValid(t)
	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.KafkaTopic != "documents.uploaded.v1" {
		t.Fatalf("topic = %q", cfg.KafkaTopic)
	}
	if cfg.EmbeddingDim != 1536 {
		t.Fatalf("dim = %d", cfg.EmbeddingDim)
	}
	if cfg.MaxUploadBytes != 32<<20 {
		t.Fatalf("max upload = %d", cfg.MaxUploadBytes)
	}
	if cfg.OutboxRetention != 720*time.Hour {
		t.Fatalf("outbox retention = %v, want 720h", cfg.OutboxRetention)
	}
}

func TestLoadRelayReadsOutboxRetention(t *testing.T) {
	setValid(t)
	t.Setenv("OUTBOX_RETENTION", "24h")

	cfg, err := config.LoadRelay()
	if err != nil {
		t.Fatalf("LoadRelay: %v", err)
	}
	if cfg.OutboxRetention != 24*time.Hour {
		t.Fatalf("outbox retention = %v, want 24h", cfg.OutboxRetention)
	}
}

func TestLoadRelayRejectsInvalidOutboxRetention(t *testing.T) {
	setValid(t)
	t.Setenv("OUTBOX_RETENTION", "soon")

	if _, err := config.LoadRelay(); err == nil || !strings.Contains(err.Error(), "OUTBOX_RETENTION") {
		t.Fatalf("err = %v", err)
	}
}

func TestLoadRelayIgnoresInvalidAPILimitSettings(t *testing.T) {
	setValid(t)
	t.Setenv("RATE_LIMIT_REQUESTS", "not-a-number")
	t.Setenv("TENANT_MAX_DOCUMENTS", "-1")

	if _, err := config.LoadRelay(); err != nil {
		t.Fatalf("LoadRelay: %v", err)
	}
}

func TestLoadRejectsMissingDatabaseURL(t *testing.T) {
	setValid(t)
	t.Setenv("DATABASE_URL", "")
	if _, err := config.Load(); err == nil || !strings.Contains(err.Error(), "DATABASE_URL") {
		t.Fatalf("err = %v", err)
	}
}

func TestLoadRejectsUnknownBroker(t *testing.T) {
	setValid(t)
	t.Setenv("BROKER_BACKEND", "rabbitmq")
	if _, err := config.Load(); err == nil || !strings.Contains(err.Error(), "BROKER_BACKEND") {
		t.Fatalf("err = %v", err)
	}
}

func TestLoadRequiresServiceBusNamespace(t *testing.T) {
	setValid(t)
	t.Setenv("BROKER_BACKEND", "servicebus")
	if _, err := config.Load(); err == nil || !strings.Contains(err.Error(), "SERVICEBUS_FQDN") {
		t.Fatalf("err = %v", err)
	}
}

func TestLoadReadsTenantLimitsAndSpendSettings(t *testing.T) {
	setValid(t)
	t.Setenv("RATE_LIMIT_REQUESTS", "2")
	t.Setenv("RATE_LIMIT_WINDOW", "30s")
	t.Setenv("TENANT_MAX_DOCUMENTS", "3")
	t.Setenv("TENANT_MAX_STORAGE_BYTES", "100")
	t.Setenv("AI_MONTHLY_BUDGET_USD", "1.5")
	t.Setenv("EMBEDDING_PRICE_PER_MILLION_TOKENS", "0.02")

	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.RateLimitRequests != 2 || cfg.RateLimitWindow != 30*time.Second {
		t.Fatalf("rate limit = %d/%v", cfg.RateLimitRequests, cfg.RateLimitWindow)
	}
	if cfg.TenantMaxDocuments != 3 || cfg.TenantMaxStorageBytes != 100 {
		t.Fatalf("quota = %d docs, %d bytes", cfg.TenantMaxDocuments, cfg.TenantMaxStorageBytes)
	}
	if cfg.AIMonthlyBudgetMicros != 1_500_000 {
		t.Fatalf("ai budget = %d micros", cfg.AIMonthlyBudgetMicros)
	}
	if cfg.EmbeddingPriceMicros != 20_000 {
		t.Fatalf("embedding price = %d micros", cfg.EmbeddingPriceMicros)
	}
}

func TestLoadRoundsUSDMicrosHalfUpLikeTheWorker(t *testing.T) {
	setValid(t)
	t.Setenv("AI_MONTHLY_BUDGET_USD", "0.0001245")
	t.Setenv("EMBEDDING_PRICE_PER_MILLION_TOKENS", "1.2345675")

	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.AIMonthlyBudgetMicros != 125 {
		t.Fatalf("ai budget = %d micros, want 125", cfg.AIMonthlyBudgetMicros)
	}
	if cfg.EmbeddingPriceMicros != 1_234_568 {
		t.Fatalf("embedding price = %d micros, want 1234568", cfg.EmbeddingPriceMicros)
	}
}

func TestLoadUsesExactHalfUpRoundingForLongDecimals(t *testing.T) {
	setValid(t)
	t.Setenv("AI_MONTHLY_BUDGET_USD", "0.00000049999999999999999999999999999")
	t.Setenv("EMBEDDING_PRICE_PER_MILLION_TOKENS", "0.0000005")

	cfg, err := config.Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.AIMonthlyBudgetMicros != 0 {
		t.Fatalf("ai budget = %d micros, want 0", cfg.AIMonthlyBudgetMicros)
	}
	if cfg.EmbeddingPriceMicros != 1 {
		t.Fatalf("embedding price = %d micros, want 1", cfg.EmbeddingPriceMicros)
	}
}

func TestLoadRejectsMalformedOrOversizedUSDAmounts(t *testing.T) {
	for _, raw := range []string{"1/2", "5000000000000"} {
		t.Run(raw, func(t *testing.T) {
			setValid(t)
			t.Setenv("AI_MONTHLY_BUDGET_USD", raw)
			if _, err := config.Load(); err == nil || !strings.Contains(err.Error(), "AI_MONTHLY_BUDGET_USD") {
				t.Fatalf("err = %v, want error naming AI_MONTHLY_BUDGET_USD", err)
			}
		})
	}
}

func TestLoadRejectsInvalidTenantLimits(t *testing.T) {
	cases := []struct {
		name string
		key  string
		val  string
	}{
		{"negative rate limit", "RATE_LIMIT_REQUESTS", "-1"},
		{"zero rate window", "RATE_LIMIT_WINDOW", "0s"},
		{"negative document quota", "TENANT_MAX_DOCUMENTS", "-1"},
		{"negative byte quota", "TENANT_MAX_STORAGE_BYTES", "-1"},
		{"negative budget", "AI_MONTHLY_BUDGET_USD", "-0.01"},
		{"nan budget", "AI_MONTHLY_BUDGET_USD", "NaN"},
		{"negative price", "EMBEDDING_PRICE_PER_MILLION_TOKENS", "-1"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			setValid(t)
			t.Setenv(tc.key, tc.val)
			if _, err := config.Load(); err == nil || !strings.Contains(err.Error(), tc.key) {
				t.Fatalf("err = %v, want error naming %s", err, tc.key)
			}
		})
	}
}

func TestLoadRejectsNonPositiveUploadLimit(t *testing.T) {
	setValid(t)
	t.Setenv("MAX_UPLOAD_BYTES", "0")
	if _, err := config.Load(); err == nil {
		t.Fatal("expected an error")
	}
}

func TestLoadAPIDoesNotRequireBrokerEnvVars(t *testing.T) {
	t.Setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
	t.Setenv("BROKER_BACKEND", "servicebus")
	t.Setenv("SERVICEBUS_FQDN", "")
	t.Setenv("KAFKA_BROKERS", "")
	t.Setenv("STORAGE_BACKEND", "azurite")
	t.Setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
	t.Setenv("EMBEDDING_PROVIDER", "fake")

	if _, err := config.LoadAPI(); err != nil {
		t.Fatalf("LoadAPI should not require broker settings: %v", err)
	}
}
