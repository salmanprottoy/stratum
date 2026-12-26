// Package telemetry wires OpenTelemetry traces and Prometheus metrics.
package telemetry

import (
	"context"
	"net/http"
	"strings"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracegrpc"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

// Setup installs the global propagator and, when endpoint is set, an OTLP
// tracer provider. An empty endpoint keeps the default no-op provider.
func Setup(ctx context.Context, serviceName, endpoint string) (func(context.Context) error, error) {
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(
		propagation.TraceContext{}, propagation.Baggage{},
	))
	if endpoint == "" {
		return func(context.Context) error { return nil }, nil
	}
	host := strings.TrimPrefix(strings.TrimPrefix(endpoint, "http://"), "https://")
	exporter, err := otlptracegrpc.New(ctx,
		otlptracegrpc.WithEndpoint(host),
		otlptracegrpc.WithInsecure(),
	)
	if err != nil {
		return nil, err
	}
	provider := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter),
		sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", serviceName))),
	)
	otel.SetTracerProvider(provider)
	return provider.Shutdown, nil
}

// ExtractTraceparent continues an incoming W3C trace.
func ExtractTraceparent(ctx context.Context, traceparent string) context.Context {
	if traceparent == "" {
		return ctx
	}
	carrier := propagation.MapCarrier{"traceparent": traceparent}
	return otel.GetTextMapPropagator().Extract(ctx, carrier)
}

// Traceparent renders the active span as a W3C header value.
func Traceparent(ctx context.Context) string {
	carrier := propagation.MapCarrier{}
	otel.GetTextMapPropagator().Inject(ctx, carrier)
	return carrier.Get("traceparent")
}

// Metrics is the process metric set.
type Metrics struct {
	Registry          *prometheus.Registry
	IngestRequests    *prometheus.CounterVec
	AuthOverloaded    prometheus.Counter
	HTTPDuration      *prometheus.HistogramVec
	SearchDuration    prometheus.Histogram
	OutboxUnpublished prometheus.Gauge
	OutboxPublished   prometheus.Counter
	OutboxErrors      prometheus.Counter
}

// NewMetrics registers every collector on a private registry.
func NewMetrics() *Metrics {
	registry := prometheus.NewRegistry()
	m := &Metrics{
		Registry: registry,
		IngestRequests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "ingest_requests_total",
			Help: "HTTP requests served by the ingest API, labelled by status class.",
		}, []string{"status"}),
		AuthOverloaded: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "auth_overloaded_total",
			Help: "Requests rejected with auth_overloaded because API-key lookups are saturated.",
		}),
		HTTPDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "ingest_request_duration_seconds",
			Help:    "Ingest API request duration.",
			Buckets: prometheus.DefBuckets,
		}, []string{"route", "method"}),
		SearchDuration: prometheus.NewHistogram(prometheus.HistogramOpts{
			Name:    "search_request_duration_seconds",
			Help:    "Search request duration, API side only (see ADR-009).",
			Buckets: []float64{0.01, 0.025, 0.05, 0.1, 0.2, 0.5, 1, 2, 5},
		}),
		OutboxUnpublished: prometheus.NewGauge(prometheus.GaugeOpts{
			Name: "outbox_unpublished_count",
			Help: "Outbox rows waiting for publication.",
		}),
		OutboxPublished: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "outbox_published_total",
			Help: "Outbox events published to the broker.",
		}),
		OutboxErrors: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "outbox_publish_errors_total",
			Help: "Failed outbox publish attempts.",
		}),
	}
	registry.MustRegister(m.IngestRequests, m.AuthOverloaded, m.HTTPDuration, m.SearchDuration,
		m.OutboxUnpublished, m.OutboxPublished, m.OutboxErrors)
	return m
}

// ObservePublished implements the outbox metrics port.
func (m *Metrics) ObservePublished(n int) { m.OutboxPublished.Add(float64(n)) }

// ObserveError implements the outbox metrics port.
func (m *Metrics) ObserveError() { m.OutboxErrors.Inc() }

// ObserveBacklog implements the outbox metrics port.
func (m *Metrics) ObserveBacklog(n int64) { m.OutboxUnpublished.Set(float64(n)) }

// RegisterPool exposes pool saturation. pgxpool has no live waiter gauge, so
// the pair is acquired connections plus the cumulative empty-acquire count.
func (m *Metrics) RegisterPool(pool *pgxpool.Pool) {
	if pool == nil {
		return
	}
	m.Registry.MustRegister(
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: "pg_pool_acquired_connections",
			Help: "Connections currently acquired from the pool.",
		}, func() float64 { return float64(pool.Stat().AcquiredConns()) }),
		prometheus.NewCounterFunc(prometheus.CounterOpts{
			Name: "pg_pool_empty_acquires_total",
			Help: "Acquire attempts that had to wait for a connection.",
		}, func() float64 { return float64(pool.Stat().EmptyAcquireCount()) }),
	)
}

// Handler serves the registry in Prometheus text format.
func (m *Metrics) Handler() http.Handler {
	return promhttp.HandlerFor(m.Registry, promhttp.HandlerOpts{})
}
