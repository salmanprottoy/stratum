package broker

import (
	"context"
	"fmt"
	"time"

	"github.com/twmb/franz-go/pkg/kgo"
)

// KafkaPublisher writes to a Kafka-compatible topic (Redpanda locally).
type KafkaPublisher struct {
	client *kgo.Client
	topic  string
}

func NewKafkaPublisher(brokers []string, topic string) (*KafkaPublisher, error) {
	if len(brokers) == 0 {
		return nil, fmt.Errorf("kafka: at least one broker is required")
	}
	if topic == "" {
		return nil, fmt.Errorf("kafka: topic is required")
	}
	client, err := kgo.NewClient(
		kgo.SeedBrokers(brokers...),
		kgo.AllowAutoTopicCreation(),
		kgo.ProducerLinger(5*time.Millisecond),
		kgo.MaxBufferedRecords(2048),
		kgo.RequiredAcks(kgo.AllISRAcks()),
		// Gzip is readable by the Python worker without a native snappy
		// library. Keep the producer and consumer codecs aligned.
		kgo.ProducerBatchCompression(kgo.GzipCompression()),
	)
	if err != nil {
		return nil, err
	}
	return &KafkaPublisher{client: client, topic: topic}, nil
}

func (p *KafkaPublisher) Publish(ctx context.Context, events []Event) error {
	if len(events) == 0 {
		return nil
	}
	records := make([]*kgo.Record, 0, len(events))
	for _, e := range events {
		record := &kgo.Record{
			Topic:     p.topic,
			Key:       []byte(e.Key),
			Value:     e.Payload,
			Timestamp: time.Now().UTC(),
		}
		record.Headers = append(record.Headers,
			kgo.RecordHeader{Key: "traceparent", Value: []byte(e.TraceParent)},
			kgo.RecordHeader{Key: "x-event-id", Value: []byte(e.ID)},
			kgo.RecordHeader{Key: "x-event-type", Value: []byte(e.Type)},
			kgo.RecordHeader{Key: "x-tenant-id", Value: []byte(e.TenantID)},
			kgo.RecordHeader{Key: "x-correlation-id", Value: []byte(e.CorrelationID)},
		)
		records = append(records, record)
	}
	return p.client.ProduceSync(ctx, records...).FirstErr()
}

func (p *KafkaPublisher) Close() error {
	p.client.Close()
	return nil
}
