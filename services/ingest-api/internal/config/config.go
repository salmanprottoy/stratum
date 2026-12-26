// Package config loads and validates environment configuration.
package config

import (
	"errors"
	"fmt"
	"math/big"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type Config struct {
	HTTPAddr    string
	MetricsAddr string
	DatabaseURL string

	BrokerBackend   string
	KafkaBrokers    []string
	KafkaTopic      string
	ServiceBusFQDN  string
	ServiceBusQueue string

	StorageBackend          string
	StorageConnectionString string
	StorageAccountURL       string
	BlobContainer           string

	EmbeddingProvider string
	EmbeddingBaseURL  string
	EmbeddingAPIKey   string
	EmbeddingModel    string
	EmbeddingDim      int

	OTLPEndpoint string

	MaxUploadBytes    int64
	RelayBatchSize    int
	RelayPollInterval time.Duration
	OutboxRetention   time.Duration
	MigrationsDir     string

	RateLimitRequests     int
	RateLimitWindow       time.Duration
	TenantMaxDocuments    int64
	TenantMaxStorageBytes int64
	AIMonthlyBudgetMicros int64
	EmbeddingPriceMicros  int64
}

// Load reads and validates the full configuration for the API.
func Load() (Config, error) {
	cfg, err := fromEnv()
	if err != nil {
		return Config{}, err
	}
	if err := cfg.loadLimitEnv(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateDatabaseAndBroker(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateStorage(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateEmbedding(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateLimits(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// LoadAPI validates everything the HTTP API needs without requiring unused
// broker settings.
func LoadAPI() (Config, error) {
	cfg, err := fromEnv()
	if err != nil {
		return Config{}, err
	}
	if err := cfg.loadLimitEnv(); err != nil {
		return Config{}, err
	}
	if cfg.DatabaseURL == "" {
		return Config{}, errors.New("DATABASE_URL is required")
	}
	if err := cfg.validateStorage(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateEmbedding(); err != nil {
		return Config{}, err
	}
	if err := cfg.validateLimits(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// LoadRelay validates only the database and broker settings. The relay never
// touches blob storage or an embedding provider, so a relay-only deployment
// must not fail because those variables are absent.
func LoadRelay() (Config, error) {
	cfg, err := fromEnv()
	if err != nil {
		return Config{}, err
	}
	if err := cfg.validateDatabaseAndBroker(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// LoadDatabase reads only what the migrate and seed commands need.
func LoadDatabase() (string, string, error) {
	dsn := os.Getenv("DATABASE_URL")
	if dsn == "" {
		return "", "", errors.New("DATABASE_URL is required")
	}
	return dsn, env("MIGRATIONS_DIR", "migrations"), nil
}

func fromEnv() (Config, error) {
	cfg := Config{
		HTTPAddr:                env("HTTP_ADDR", ":8080"),
		MetricsAddr:             env("METRICS_ADDR", ":9090"),
		DatabaseURL:             os.Getenv("DATABASE_URL"),
		BrokerBackend:           env("BROKER_BACKEND", "kafka"),
		KafkaBrokers:            splitList(env("KAFKA_BROKERS", "localhost:19092")),
		KafkaTopic:              env("KAFKA_TOPIC", "documents.uploaded.v1"),
		ServiceBusFQDN:          os.Getenv("SERVICEBUS_FQDN"),
		ServiceBusQueue:         env("SERVICEBUS_QUEUE", "documents"),
		StorageBackend:          env("STORAGE_BACKEND", "azurite"),
		StorageConnectionString: os.Getenv("STORAGE_CONNECTION_STRING"),
		StorageAccountURL:       os.Getenv("STORAGE_ACCOUNT_URL"),
		BlobContainer:           env("BLOB_CONTAINER", "documents"),
		EmbeddingProvider:       env("EMBEDDING_PROVIDER", "fake"),
		EmbeddingBaseURL:        env("EMBEDDING_BASE_URL", "https://api.openai.com/v1"),
		EmbeddingAPIKey:         os.Getenv("EMBEDDING_API_KEY"),
		EmbeddingModel:          env("EMBEDDING_MODEL", "text-embedding-3-small"),
		EmbeddingDim:            1536,
		OTLPEndpoint:            os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT"),
		MaxUploadBytes:          32 << 20,
		RelayBatchSize:          50,
		RelayPollInterval:       500 * time.Millisecond,
		OutboxRetention:         720 * time.Hour,
		MigrationsDir:           env("MIGRATIONS_DIR", "migrations"),
	}
	if raw := os.Getenv("MAX_UPLOAD_BYTES"); raw != "" {
		n, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || n <= 0 {
			return Config{}, errors.New("MAX_UPLOAD_BYTES must be a positive integer")
		}
		cfg.MaxUploadBytes = n
	}
	if raw := os.Getenv("RELAY_BATCH_SIZE"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n <= 0 {
			return Config{}, errors.New("RELAY_BATCH_SIZE must be a positive integer")
		}
		cfg.RelayBatchSize = n
	}
	if raw := os.Getenv("RELAY_POLL_INTERVAL"); raw != "" {
		d, err := time.ParseDuration(raw)
		if err != nil || d <= 0 {
			return Config{}, errors.New("RELAY_POLL_INTERVAL must be a positive duration")
		}
		cfg.RelayPollInterval = d
	}
	if raw := os.Getenv("OUTBOX_RETENTION"); raw != "" {
		d, err := time.ParseDuration(raw)
		if err != nil || d < 0 {
			return Config{}, errors.New("OUTBOX_RETENTION must be a non-negative duration")
		}
		cfg.OutboxRetention = d
	}
	return cfg, nil
}

// loadLimitEnv applies API limit defaults and overrides. Other commands must
// not fail because an API-only limit variable is invalid.
func (c *Config) loadLimitEnv() error {
	c.RateLimitRequests = 600
	c.RateLimitWindow = time.Minute
	c.TenantMaxDocuments = 1000
	c.TenantMaxStorageBytes = 1 << 30
	c.AIMonthlyBudgetMicros = 10_000_000
	c.EmbeddingPriceMicros = 20_000
	if raw := os.Getenv("RATE_LIMIT_REQUESTS"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 0 {
			return errors.New("RATE_LIMIT_REQUESTS must be a non-negative integer")
		}
		c.RateLimitRequests = n
	}
	if raw := os.Getenv("RATE_LIMIT_WINDOW"); raw != "" {
		d, err := time.ParseDuration(raw)
		if err != nil || d <= 0 {
			return errors.New("RATE_LIMIT_WINDOW must be a positive duration")
		}
		c.RateLimitWindow = d
	}
	if raw := os.Getenv("TENANT_MAX_DOCUMENTS"); raw != "" {
		n, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || n < 0 {
			return errors.New("TENANT_MAX_DOCUMENTS must be a non-negative integer")
		}
		c.TenantMaxDocuments = n
	}
	if raw := os.Getenv("TENANT_MAX_STORAGE_BYTES"); raw != "" {
		n, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || n < 0 {
			return errors.New("TENANT_MAX_STORAGE_BYTES must be a non-negative integer")
		}
		c.TenantMaxStorageBytes = n
	}
	if raw := os.Getenv("AI_MONTHLY_BUDGET_USD"); raw != "" {
		m, err := parseUSDMicros(raw)
		if err != nil {
			return errors.New("AI_MONTHLY_BUDGET_USD must be a non-negative USD amount")
		}
		c.AIMonthlyBudgetMicros = m
	}
	if raw := os.Getenv("EMBEDDING_PRICE_PER_MILLION_TOKENS"); raw != "" {
		m, err := parseUSDMicros(raw)
		if err != nil {
			return errors.New("EMBEDDING_PRICE_PER_MILLION_TOKENS must be a non-negative USD amount")
		}
		c.EmbeddingPriceMicros = m
	}
	return nil
}

func (c Config) Validate() error {
	if err := c.validateDatabaseAndBroker(); err != nil {
		return err
	}
	if err := c.validateStorage(); err != nil {
		return err
	}
	if err := c.validateEmbedding(); err != nil {
		return err
	}
	return c.validateLimits()
}

func (c Config) validateLimits() error {
	if c.RateLimitRequests < 0 {
		return errors.New("RATE_LIMIT_REQUESTS must be a non-negative integer")
	}
	if c.RateLimitWindow < 0 {
		return errors.New("RATE_LIMIT_WINDOW must be a non-negative duration")
	}
	if c.TenantMaxDocuments < 0 {
		return errors.New("TENANT_MAX_DOCUMENTS must be a non-negative integer")
	}
	if c.TenantMaxStorageBytes < 0 {
		return errors.New("TENANT_MAX_STORAGE_BYTES must be a non-negative integer")
	}
	if c.AIMonthlyBudgetMicros < 0 || c.EmbeddingPriceMicros < 0 {
		return errors.New("AI spend settings must be non-negative")
	}
	return nil
}

var usdAmountPattern = regexp.MustCompile(`^(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$`)

func parseUSDMicros(raw string) (int64, error) {
	s := strings.TrimSpace(raw)
	if !usdAmountPattern.MatchString(s) {
		return 0, errors.New("invalid USD amount")
	}
	r, ok := new(big.Rat).SetString(s)
	if !ok || r.Sign() < 0 {
		return 0, errors.New("invalid USD amount")
	}
	r.Mul(r, big.NewRat(1_000_000, 1))
	q, rem := new(big.Int), new(big.Int)
	q.QuoRem(r.Num(), r.Denom(), rem)
	if new(big.Int).Lsh(rem, 1).Cmp(r.Denom()) >= 0 {
		q.Add(q, big.NewInt(1))
	}
	const maxMicros = int64(1) << 62
	if !q.IsInt64() || q.Int64() > maxMicros {
		return 0, errors.New("USD amount is too large")
	}
	return q.Int64(), nil
}

func (c Config) validateDatabaseAndBroker() error {
	if c.DatabaseURL == "" {
		return errors.New("DATABASE_URL is required")
	}
	switch c.BrokerBackend {
	case "kafka":
		if len(c.KafkaBrokers) == 0 {
			return errors.New("KAFKA_BROKERS is required for the kafka backend")
		}
		if c.KafkaTopic == "" {
			return errors.New("KAFKA_TOPIC is required for the kafka backend")
		}
	case "servicebus":
		if c.ServiceBusFQDN == "" {
			return errors.New("SERVICEBUS_FQDN is required for the servicebus backend")
		}
		if c.ServiceBusQueue == "" {
			return errors.New("SERVICEBUS_QUEUE is required for the servicebus backend")
		}
	default:
		return fmt.Errorf("BROKER_BACKEND must be kafka or servicebus, got %q", c.BrokerBackend)
	}
	return nil
}

func (c Config) validateStorage() error {
	switch c.StorageBackend {
	case "azurite":
		if c.StorageConnectionString == "" {
			return errors.New("STORAGE_CONNECTION_STRING is required for the azurite backend")
		}
	case "azure":
		if c.StorageAccountURL == "" {
			return errors.New("STORAGE_ACCOUNT_URL is required for the azure backend")
		}
	default:
		return fmt.Errorf("STORAGE_BACKEND must be azurite or azure, got %q", c.StorageBackend)
	}
	if c.BlobContainer == "" {
		return errors.New("BLOB_CONTAINER is required")
	}
	return nil
}

func (c Config) validateEmbedding() error {
	switch c.EmbeddingProvider {
	case "fake":
	case "openai":
		if c.EmbeddingBaseURL == "" || c.EmbeddingModel == "" {
			return errors.New("EMBEDDING_BASE_URL and EMBEDDING_MODEL are required for the openai provider")
		}
	default:
		return fmt.Errorf("EMBEDDING_PROVIDER must be fake or openai, got %q", c.EmbeddingProvider)
	}
	if c.EmbeddingDim != 1536 {
		return fmt.Errorf("EMBEDDING_DIM must be 1536, got %d", c.EmbeddingDim)
	}
	return nil
}

func env(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func splitList(v string) []string {
	parts := strings.Split(v, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}
