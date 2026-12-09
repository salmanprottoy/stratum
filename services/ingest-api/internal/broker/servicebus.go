package broker

import (
	"context"
	"fmt"

	"github.com/Azure/azure-sdk-for-go/sdk/azidentity"
	"github.com/Azure/azure-sdk-for-go/sdk/messaging/azservicebus"
)

// ServiceBusPublisher sends to an Azure Service Bus queue with a federated
// token. No connection string is read (ADR-003).
type ServiceBusPublisher struct {
	client *azservicebus.Client
	sender *azservicebus.Sender
}

func NewServiceBusPublisher(fullyQualifiedNamespace, queue string) (*ServiceBusPublisher, error) {
	if fullyQualifiedNamespace == "" || queue == "" {
		return nil, fmt.Errorf("servicebus: namespace and queue are required")
	}
	cred, err := azidentity.NewDefaultAzureCredential(nil)
	if err != nil {
		return nil, fmt.Errorf("servicebus credential: %w", err)
	}
	client, err := azservicebus.NewClient(fullyQualifiedNamespace, cred, nil)
	if err != nil {
		return nil, fmt.Errorf("servicebus client: %w", err)
	}
	sender, err := client.NewSender(queue, nil)
	if err != nil {
		_ = client.Close(context.Background())
		return nil, fmt.Errorf("servicebus sender: %w", err)
	}
	return &ServiceBusPublisher{client: client, sender: sender}, nil
}

func (p *ServiceBusPublisher) Publish(ctx context.Context, events []Event) error {
	for _, e := range events {
		msg := &azservicebus.Message{
			Body:          e.Payload,
			ContentType:   stringPtr("application/json"),
			CorrelationID: stringPtr(e.CorrelationID),
			MessageID:     stringPtr(e.ID),
			ApplicationProperties: map[string]any{
				"event_type":     e.Type,
				"tenant_id":      e.TenantID,
				"traceparent":    e.TraceParent,
				"correlation_id": e.CorrelationID,
			},
		}
		if err := p.sender.SendMessage(ctx, msg, nil); err != nil {
			return err
		}
	}
	return nil
}

func (p *ServiceBusPublisher) Close() error {
	ctx := context.Background()
	_ = p.sender.Close(ctx)
	return p.client.Close(ctx)
}

func stringPtr(v string) *string { return &v }
