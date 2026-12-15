//go:build integration

package broker

import (
	"context"
	"encoding/json"
	"os"
	"testing"
	"time"

	"github.com/Azure/azure-sdk-for-go/sdk/messaging/azservicebus"
	"github.com/google/uuid"
	jsonschema "github.com/santhosh-tekuri/jsonschema/v5"

	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

// TestServiceBusPublisherContract uses the local Service Bus emulator, which
// accepts only its static test connection string. Production config and
// NewServiceBusPublisher still authenticate with workload identity (ADR-003).
func TestServiceBusPublisherContract(t *testing.T) {
	connectionString := os.Getenv("TEST_SERVICEBUS_CONNECTION_STRING")
	if connectionString == "" {
		t.Skip("TEST_SERVICEBUS_CONNECTION_STRING is not set; run make test-servicebus")
	}
	queue := os.Getenv("TEST_SERVICEBUS_QUEUE")
	if queue == "" {
		queue = "documents"
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	client, err := azservicebus.NewClientFromConnectionString(connectionString, nil)
	if err != nil {
		t.Fatalf("client: %v", err)
	}
	sender, err := client.NewSender(queue, nil)
	if err != nil {
		_ = client.Close(context.Background())
		t.Fatalf("sender: %v", err)
	}
	publisher := &ServiceBusPublisher{client: client, sender: sender}
	defer func() { _ = publisher.Close() }()

	receiver, err := client.NewReceiverForQueue(queue, nil)
	if err != nil {
		t.Fatalf("receiver: %v", err)
	}
	defer func() { _ = receiver.Close(context.Background()) }()

	eventID := uuid.NewString()
	tenantID := uuid.NewString()
	documentID := uuid.NewString()
	correlationID := "corr-" + eventID
	traceParent := "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
	occurredAt := time.Now().UTC().Truncate(time.Second)

	envelope, err := events.NewUploaded(
		eventID,
		tenantID,
		correlationID,
		traceParent,
		occurredAt,
		events.UploadedPayload{
			DocumentID:    documentID,
			BlobURI:       "az://documents/tenant-a/" + documentID + ".txt",
			Filename:      "doc.txt",
			ContentType:   "text/plain",
			ByteSize:      5,
			ContentSHA256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
		},
	)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	payload, err := envelope.Marshal()
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}

	event := Event{
		ID:            eventID,
		Type:          events.UploadedType,
		Key:           documentID,
		TenantID:      tenantID,
		CorrelationID: correlationID,
		TraceParent:   traceParent,
		Payload:       payload,
		OccurredAt:    occurredAt,
	}
	if err := publisher.Publish(ctx, []Event{event}); err != nil {
		t.Fatalf("Publish: %v", err)
	}

	var received *azservicebus.ReceivedMessage
	for received == nil {
		batch, err := receiver.ReceiveMessages(ctx, 1, nil)
		if err != nil {
			t.Fatalf("receive: %v", err)
		}
		for _, message := range batch {
			if message.MessageID == eventID {
				received = message
				continue
			}
			// Complete any stale message left by an earlier local run.
			_ = receiver.CompleteMessage(ctx, message, nil)
		}
	}

	if got := string(received.Body); got != string(payload) {
		t.Errorf("body = %s, want %s", got, payload)
	}
	validateUploadedEnvelope(t, received.Body)
	if received.ContentType == nil || *received.ContentType != "application/json" {
		t.Errorf("content type = %v, want application/json", received.ContentType)
	}
	if received.CorrelationID == nil || *received.CorrelationID != correlationID {
		t.Errorf("correlation ID = %v, want %q", received.CorrelationID, correlationID)
	}
	if received.DeliveryCount != 1 {
		t.Errorf("delivery count = %d, want 1", received.DeliveryCount)
	}
	assertApplicationProperty(t, received.ApplicationProperties, "event_type", events.UploadedType)
	assertApplicationProperty(t, received.ApplicationProperties, "tenant_id", tenantID)
	assertApplicationProperty(t, received.ApplicationProperties, "traceparent", traceParent)
	assertApplicationProperty(t, received.ApplicationProperties, "correlation_id", correlationID)

	if err := receiver.CompleteMessage(ctx, received, nil); err != nil {
		t.Fatalf("complete: %v", err)
	}
}

func validateUploadedEnvelope(t *testing.T, raw []byte) {
	t.Helper()
	compiler := jsonschema.NewCompiler()
	schema, err := compiler.Compile("../../../../contracts/events/document_uploaded.v1.json")
	if err != nil {
		t.Fatalf("compile envelope schema: %v", err)
	}
	var instance any
	if err := json.Unmarshal(raw, &instance); err != nil {
		t.Fatalf("unmarshal published envelope: %v", err)
	}
	if err := schema.Validate(instance); err != nil {
		t.Errorf("published envelope does not match its schema: %v", err)
	}
}

func assertApplicationProperty(t *testing.T, properties map[string]any, key, want string) {
	t.Helper()
	raw, ok := properties[key]
	if !ok {
		t.Errorf("application property %q is missing", key)
		return
	}
	got, ok := raw.(string)
	if !ok || got != want {
		t.Errorf("application property %q = %#v, want %q", key, raw, want)
	}
}
