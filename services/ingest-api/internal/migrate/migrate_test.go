package migrate

import (
	"reflect"
	"testing"
)

func TestIsNoTransaction(t *testing.T) {
	cases := []struct {
		name string
		sql  string
		want bool
	}{
		{"plain", "CREATE TABLE x (id INT);", false},
		{"directive first line", "-- migrate:no-transaction\nCREATE INDEX CONCURRENTLY a ON t (id);", true},
		{"directive after blank lines", "\n  -- migrate:no-transaction  \nDROP INDEX CONCURRENTLY a;", true},
		{"directive buried after sql", "CREATE TABLE x (id INT);\n-- migrate:no-transaction\n", false},
		{"other comment first", "-- regular comment\n-- migrate:no-transaction\n", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isNoTransaction(tc.sql); got != tc.want {
				t.Fatalf("isNoTransaction() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestSplitStatements(t *testing.T) {
	sql := `
-- migrate:no-transaction
-- First index; ignore semicolon in comment.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_a
    ON documents (tenant_id, created_at DESC);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_b
    ON documents (tenant_id, status, created_at DESC, id DESC);
-- trailing comment
DROP INDEX CONCURRENTLY IF EXISTS idx_old;
`
	want := []string{
		"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_a\n    ON documents (tenant_id, created_at DESC)",
		"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_b\n    ON documents (tenant_id, status, created_at DESC, id DESC)",
		"DROP INDEX CONCURRENTLY IF EXISTS idx_old",
	}
	got := splitStatements(sql)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("splitStatements() mismatch:\ngot:  %#v\nwant: %#v", got, want)
	}
}

func TestSplitStatementsPreservesQuotedSemicolon(t *testing.T) {
	sql := "SELECT 'a;b'; SELECT 'it''s;fine';"
	want := []string{"SELECT 'a;b'", "SELECT 'it''s;fine'"}
	got := splitStatements(sql)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("splitStatements() mismatch:\ngot:  %#v\nwant: %#v", got, want)
	}
}

func TestConcurrentIndexName(t *testing.T) {
	cases := []struct {
		stmt string
		want string
		ok   bool
	}{
		{"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_docs ON documents (id)", "idx_docs", true},
		{"CREATE UNIQUE INDEX CONCURRENTLY idx_u ON documents (id)", "idx_u", true},
		{"CREATE INDEX IF NOT EXISTS idx_non_concurrent ON documents (id)", "", false},
		{"DROP INDEX CONCURRENTLY IF EXISTS idx_old", "", false},
		{"create index concurrently if not exists idx_lower on documents (id)", "idx_lower", true},
	}
	for _, tc := range cases {
		got, ok := concurrentIndexName(tc.stmt)
		if got != tc.want || ok != tc.ok {
			t.Fatalf("concurrentIndexName(%q) = (%q, %v), want (%q, %v)", tc.stmt, got, ok, tc.want, tc.ok)
		}
	}
}
