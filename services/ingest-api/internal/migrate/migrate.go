// Package migrate applies the reversible SQL files in migrations/.
package migrate

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	createTable = `
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)`
	noTransactionDirective = "-- migrate:no-transaction"
)

var concurrentIndexPattern = regexp.MustCompile(`(?is)^\s*create\s+(?:unique\s+)?index\s+concurrently\s+(?:if\s+not\s+exists\s+)?([a-z_][a-z0-9_]*)\b`)

// Up applies every .up.sql file that is not recorded, oldest name first.
func Up(ctx context.Context, pool *pgxpool.Pool, dir string) ([]string, error) {
	if _, err := pool.Exec(ctx, createTable); err != nil {
		return nil, err
	}
	files, err := filepath.Glob(filepath.Join(dir, "*.up.sql"))
	if err != nil {
		return nil, err
	}
	sort.Strings(files)

	var applied []string
	for _, file := range files {
		version := strings.TrimSuffix(filepath.Base(file), ".up.sql")
		var exists bool
		if err := pool.QueryRow(ctx,
			`SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)`, version).Scan(&exists); err != nil {
			return applied, err
		}
		if exists {
			continue
		}
		body, err := os.ReadFile(file)
		if err != nil {
			return applied, err
		}
		if err := applyMigration(ctx, pool, string(body), `INSERT INTO schema_migrations (version) VALUES ($1)`, version, "apply"); err != nil {
			return applied, err
		}
		applied = append(applied, version)
	}
	return applied, nil
}

// Down reverts every recorded migration, newest first.
func Down(ctx context.Context, pool *pgxpool.Pool, dir string) ([]string, error) {
	if _, err := pool.Exec(ctx, createTable); err != nil {
		return nil, err
	}
	files, err := filepath.Glob(filepath.Join(dir, "*.down.sql"))
	if err != nil {
		return nil, err
	}
	sort.Sort(sort.Reverse(sort.StringSlice(files)))

	var reverted []string
	for _, file := range files {
		version := strings.TrimSuffix(filepath.Base(file), ".down.sql")
		var exists bool
		if err := pool.QueryRow(ctx,
			`SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)`, version).Scan(&exists); err != nil {
			return reverted, err
		}
		if !exists {
			continue
		}
		body, err := os.ReadFile(file)
		if err != nil {
			return reverted, err
		}
		if err := applyMigration(ctx, pool, string(body), `DELETE FROM schema_migrations WHERE version = $1`, version, "revert"); err != nil {
			return reverted, err
		}
		reverted = append(reverted, version)
	}
	return reverted, nil
}

func applyMigration(ctx context.Context, pool *pgxpool.Pool, body, recordSQL, version, verb string) error {
	if isNoTransaction(body) {
		for _, stmt := range splitStatements(body) {
			if name, ok := concurrentIndexName(stmt); ok {
				if err := dropInvalidIndex(ctx, pool, name); err != nil {
					return fmt.Errorf("%s %s: %w", verb, version, err)
				}
			}
			if _, err := pool.Exec(ctx, stmt); err != nil {
				return fmt.Errorf("%s %s: %w", verb, version, err)
			}
		}
		if _, err := pool.Exec(ctx, recordSQL, version); err != nil {
			return err
		}
		return nil
	}

	tx, err := pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	if _, err := tx.Exec(ctx, body); err != nil {
		return fmt.Errorf("%s %s: %w", verb, version, err)
	}
	if _, err := tx.Exec(ctx, recordSQL, version); err != nil {
		return err
	}
	return tx.Commit(ctx)
}

func isNoTransaction(sql string) bool {
	for _, line := range strings.Split(sql, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			continue
		}
		return trimmed == noTransactionDirective
	}
	return false
}

func splitStatements(sql string) []string {
	var out []string
	var buf strings.Builder
	inQuote := false

	for i := 0; i < len(sql); i++ {
		ch := sql[i]
		if inQuote {
			buf.WriteByte(ch)
			if ch == '\'' {
				if i+1 < len(sql) && sql[i+1] == '\'' {
					buf.WriteByte('\'')
					i++
				} else {
					inQuote = false
				}
			}
			continue
		}
		if ch == '\'' {
			inQuote = true
			buf.WriteByte(ch)
			continue
		}
		if ch == '-' && i+1 < len(sql) && sql[i+1] == '-' {
			for i < len(sql) && sql[i] != '\n' {
				i++
			}
			if i < len(sql) {
				buf.WriteByte('\n')
			}
			continue
		}
		if ch == ';' {
			if stmt := strings.TrimSpace(buf.String()); stmt != "" {
				out = append(out, stmt)
			}
			buf.Reset()
			continue
		}
		buf.WriteByte(ch)
	}
	if stmt := strings.TrimSpace(buf.String()); stmt != "" {
		out = append(out, stmt)
	}
	return out
}

func concurrentIndexName(stmt string) (string, bool) {
	m := concurrentIndexPattern.FindStringSubmatch(stmt)
	if len(m) != 2 {
		return "", false
	}
	return m[1], true
}

func dropInvalidIndex(ctx context.Context, pool *pgxpool.Pool, name string) error {
	var invalid bool
	err := pool.QueryRow(ctx, `
		SELECT EXISTS (
			SELECT 1
			  FROM pg_index i
			  JOIN pg_class c ON c.oid = i.indexrelid
			  JOIN pg_namespace n ON n.oid = c.relnamespace
			 WHERE n.nspname = current_schema()
			   AND c.relname = $1
			   AND NOT i.indisvalid
		)`, name).Scan(&invalid)
	if err != nil {
		return fmt.Errorf("check invalid index %s: %w", name, err)
	}
	if !invalid {
		return nil
	}
	_, err = pool.Exec(ctx, "DROP INDEX CONCURRENTLY IF EXISTS "+pgx.Identifier{name}.Sanitize())
	if err != nil {
		return fmt.Errorf("drop invalid index %s: %w", name, err)
	}
	return nil
}
