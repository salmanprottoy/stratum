package store

import (
	"go/ast"
	"go/parser"
	"go/token"
	"regexp"
	"strings"
	"testing"
)

// TestTenantScopedQueriesKeepTheirPredicate guards the invariant that every
// repository query on a tenant-scoped table carries the tenant filter. It
// parses the production source, so removing a predicate from any SQL literal
// fails the unit suite without needing a database.
func TestTenantScopedQueriesKeepTheirPredicate(t *testing.T) {
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "postgres.go", nil, 0)
	if err != nil {
		t.Fatalf("parse postgres.go: %v", err)
	}
	tenantTable := regexp.MustCompile(`\b(documents|document_chunks|outbox_events)\b`)
	checked := 0
	for _, decl := range file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Body == nil {
			continue
		}
		var parts []string
		ast.Inspect(fn.Body, func(n ast.Node) bool {
			lit, ok := n.(*ast.BasicLit)
			if ok && lit.Kind == token.STRING {
				parts = append(parts, strings.Trim(lit.Value, "`"))
			}
			return true
		})
		sql := strings.Join(parts, " ")
		if !tenantTable.MatchString(sql) {
			continue
		}
		checked++
		upper := strings.ToUpper(sql)
		if strings.Contains(upper, "INSERT INTO") {
			if !strings.Contains(sql, "tenant_id") {
				t.Errorf("%s inserts a tenant-scoped row without tenant_id: %s", fn.Name.Name, sql)
			}
			continue
		}
		if !strings.Contains(sql, "tenant_id = $1") {
			t.Errorf("%s reads or mutates a tenant-scoped table without tenant_id = $1: %s", fn.Name.Name, sql)
		}
	}
	if checked < 6 {
		t.Fatalf("checked %d tenant-scoped repository methods, want all 6", checked)
	}
}
