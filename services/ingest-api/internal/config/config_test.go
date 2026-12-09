package config_test

import (
	"strings"
	"testing"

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

func TestLoadRejectsNonPositiveUploadLimit(t *testing.T) {
	setValid(t)
	t.Setenv("MAX_UPLOAD_BYTES", "0")
	if _, err := config.Load(); err == nil {
		t.Fatal("expected an error")
	}
}
