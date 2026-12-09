package storage

import (
	"context"
	"fmt"
	"io"
	"sync"
)

// MemoryBlobStore is a hermetic test double. It is never used in production.
type MemoryBlobStore struct {
	mu        sync.Mutex
	container string
	Objects   map[string][]byte
	Puts      int
	Deletes   int
}

func NewMemoryBlobStore(container string) *MemoryBlobStore {
	return &MemoryBlobStore{container: container, Objects: make(map[string][]byte)}
}

func (m *MemoryBlobStore) Put(_ context.Context, key string, r io.Reader, _ string, _ int64) (string, error) {
	data, err := io.ReadAll(r)
	if err != nil {
		return "", err
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.Objects[key] = data
	m.Puts++
	return fmt.Sprintf("az://%s/%s", m.container, key), nil
}

func (m *MemoryBlobStore) Delete(_ context.Context, key string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.Objects[key]; !ok {
		return nil
	}
	delete(m.Objects, key)
	m.Deletes++
	return nil
}

func (m *MemoryBlobStore) DeleteURI(ctx context.Context, uri string) error {
	container, key, err := parseBlobURI(uri)
	if err != nil {
		return err
	}
	if container != m.container {
		return fmt.Errorf("blob URI container %q does not match %q", container, m.container)
	}
	return m.Delete(ctx, key)
}

func (m *MemoryBlobStore) ObjectCount() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.Objects)
}
