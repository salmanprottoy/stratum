package contract_test

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/getkin/kin-openapi/openapi3"
	jsonschema "github.com/santhosh-tekuri/jsonschema/v5"

	"github.com/stratum-project/stratum/services/ingest-api/internal/events"
)

const root = "../../../../contracts/"

func TestOpenAPISpecLoadsAndValidates(t *testing.T) {
	loader := openapi3.NewLoader()
	doc, err := loader.LoadFromFile(root + "openapi.yaml")
	if err != nil {
		t.Fatalf("load openapi: %v", err)
	}
	if err := doc.Validate(context.Background()); err != nil {
		t.Fatalf("validate openapi: %v", err)
	}
	for _, path := range []string{
		"/v1/documents",
		"/v1/documents/{id}",
		"/v1/documents/{id}/retry",
		"/v1/search",
	} {
		if doc.Paths.Find(path) == nil {
			t.Errorf("missing path %s", path)
		}
	}
	if doc.Paths.Find("/v1/documents").Get == nil {
		t.Fatal("GET /v1/documents is missing")
	}
	if doc.Paths.Find("/v1/documents").Post == nil {
		t.Fatal("POST /v1/documents is missing")
	}
	if doc.Paths.Find("/v1/documents/{id}").Delete == nil {
		t.Fatal("DELETE /v1/documents/{id} is missing")
	}
	if doc.Paths.Find("/v1/documents/{id}/retry").Post == nil {
		t.Fatal("POST /v1/documents/{id}/retry is missing")
	}
	if doc.Paths.Find("/v1/search").Post == nil {
		t.Fatal("POST /v1/search is missing")
	}
	if _, ok := doc.Components.SecuritySchemes["ApiKeyAuth"]; !ok {
		t.Fatal("ApiKeyAuth security scheme is missing")
	}
	if _, ok := doc.Components.SecuritySchemes["BearerAuth"]; !ok {
		t.Fatal("BearerAuth security scheme is missing")
	}
	getDoc := doc.Paths.Find("/v1/documents/{id}").Get
	if getDoc == nil {
		t.Fatal("GET /v1/documents/{id} is missing")
	}
	for _, status := range []int{200, 400, 401, 404, 429, 500} {
		if getDoc.Responses.Status(status) == nil {
			t.Errorf("GET /v1/documents/{id} is missing the %d response", status)
		}
	}
	for _, path := range []string{
		"/v1/documents",
		"/v1/documents/{id}",
		"/v1/documents/{id}/retry",
		"/v1/search",
	} {
		item := doc.Paths.Find(path)
		if item.Post != nil && item.Post.Responses.Status(429) == nil {
			t.Errorf("POST %s is missing the 429 response", path)
		}
		if item.Get != nil && item.Get.Responses.Status(429) == nil {
			t.Errorf("GET %s is missing the 429 response", path)
		}
		if item.Delete != nil && item.Delete.Responses.Status(429) == nil {
			t.Errorf("DELETE %s is missing the 429 response", path)
		}
	}
}

func TestOpenAPIDocumentsListAndRetryContract(t *testing.T) {
	loader := openapi3.NewLoader()
	doc, err := loader.LoadFromFile(root + "openapi.yaml")
	if err != nil {
		t.Fatalf("load openapi: %v", err)
	}
	if err := doc.Validate(context.Background()); err != nil {
		t.Fatalf("validate openapi: %v", err)
	}

	list := doc.Paths.Find("/v1/documents").Get
	if list == nil {
		t.Fatal("GET /v1/documents is missing")
	}
	if list.Responses.Status(200) == nil || list.Responses.Status(400) == nil || list.Responses.Status(401) == nil || list.Responses.Status(429) == nil {
		t.Fatalf("GET /v1/documents responses are incomplete")
	}
	params := map[string]bool{}
	for _, param := range list.Parameters {
		if param.Value != nil {
			params[param.Value.In+":"+param.Value.Name] = true
		}
	}
	for _, want := range []string{"query:status", "query:limit", "query:cursor"} {
		if !params[want] {
			t.Errorf("GET /v1/documents is missing parameter %s", want)
		}
	}

	retry := doc.Paths.Find("/v1/documents/{id}/retry").Post
	if retry == nil {
		t.Fatal("POST /v1/documents/{id}/retry is missing")
	}
	for _, status := range []int{202, 400, 401, 404, 409, 429} {
		if retry.Responses.Status(status) == nil {
			t.Errorf("POST /v1/documents/{id}/retry is missing the %d response", status)
		}
	}
	retryParams := map[string]bool{}
	for _, param := range retry.Parameters {
		if param.Value != nil {
			retryParams[param.Value.In+":"+param.Value.Name] = true
		}
	}
	if !retryParams["header:X-Correlation-ID"] {
		t.Error("POST /v1/documents/{id}/retry is missing header parameter X-Correlation-ID")
	}
	for _, schema := range []string{"DocumentList", "RetryAccepted"} {
		if doc.Components.Schemas[schema] == nil {
			t.Errorf("schema %s is missing", schema)
		}
	}
}

func TestUploadedEnvelopeMatchesItsSchema(t *testing.T) {
	compiler := jsonschema.NewCompiler()
	schema, err := compiler.Compile(root + "events/document_uploaded.v1.json")
	if err != nil {
		t.Fatalf("compile schema: %v", err)
	}

	envelope, err := events.NewUploaded(
		"550e8400-e29b-41d4-a716-446655440000",
		"2c8d1b5c-7d3e-4d4a-9c52-1a2b3c4d5e6f",
		"req-91a8b2c4",
		"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
		time.Date(2026, 12, 9, 14, 0, 0, 0, time.UTC),
		events.UploadedPayload{
			DocumentID:    "8a1c3f90-2d1a-4c32-a910-771122334455",
			BlobURI:       "az://documents/tenant-a/8a1c3f90.pdf",
			Filename:      "8a1c3f90.pdf",
			ContentType:   "application/pdf",
			ByteSize:      248192,
			ContentSHA256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
		},
	)
	if err != nil {
		t.Fatalf("build envelope: %v", err)
	}
	raw, err := envelope.Marshal()
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}

	var instance any
	if err := json.Unmarshal(raw, &instance); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if err := schema.Validate(instance); err != nil {
		t.Fatalf("envelope does not match its schema: %v\n%s", err, raw)
	}
}

func TestIndexedSchemaCompiles(t *testing.T) {
	compiler := jsonschema.NewCompiler()
	if _, err := compiler.Compile(root + "events/document_indexed.v1.json"); err != nil {
		t.Fatalf("compile indexed schema: %v", err)
	}
}
