package store

import "testing"

func TestTextDottedAction(t *testing.T) {
	cases := []struct {
		name  string
		query string
		want  string
	}{
		{"event name", "documents.uploaded.v1.retry", "retry"},
		{"trailing words", "documents.uploaded.v1.retry what happens?", "retry"},
		{"uppercase action", "Documents.Uploaded.V1.Retry", "Retry"},
		{"sentence period", "How does the consumer retry work.", ""},
		{"abbreviation", "use e.g. this example", ""},
		{"dotted abbreviation", "M.Sc. admission", ""},
		{"decimal", "version 0.5 is old", ""},
		{"version number", "release 17.12 now", ""},
		{"ip address", "connect to 127.0.0.1 now", ""},
		{"single segment", "kafka/redpanda", ""},
		{"empty segment", "foo..bar", ""},
		{"short action", "stream.v1.x", ""},
		{"numeric action", "schema.v1.2", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := textDottedAction(tc.query); got != tc.want {
				t.Fatalf("textDottedAction(%q) = %q, want %q", tc.query, got, tc.want)
			}
		})
	}
}
