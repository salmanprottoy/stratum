// Package storage adapts Azure Blob Storage and Azurite to the blob port.
package storage

import (
	"context"
	"fmt"
	"io"
	"strings"

	"github.com/Azure/azure-sdk-for-go/sdk/azidentity"
	"github.com/Azure/azure-sdk-for-go/sdk/storage/azblob"
	"github.com/Azure/azure-sdk-for-go/sdk/storage/azblob/blob"
	"github.com/Azure/azure-sdk-for-go/sdk/storage/azblob/bloberror"
)

// Config selects the storage backend.
type Config struct {
	Backend          string // azurite | azure
	ConnectionString string
	AccountURL       string
	Container        string
}

// AzureBlobStore writes document bytes to a container.
type AzureBlobStore struct {
	client    *azblob.Client
	container string
}

func New(ctx context.Context, cfg Config) (*AzureBlobStore, error) {
	if cfg.Container == "" {
		return nil, fmt.Errorf("storage: container is required")
	}
	var (
		client *azblob.Client
		err    error
	)
	switch cfg.Backend {
	case "azurite":
		if cfg.ConnectionString == "" {
			return nil, fmt.Errorf("storage: connection string is required for azurite")
		}
		client, err = azblob.NewClientFromConnectionString(cfg.ConnectionString, nil)
	case "azure":
		if cfg.AccountURL == "" {
			return nil, fmt.Errorf("storage: account URL is required for azure")
		}
		cred, credErr := azidentity.NewDefaultAzureCredential(nil)
		if credErr != nil {
			return nil, fmt.Errorf("storage credential: %w", credErr)
		}
		client, err = azblob.NewClient(cfg.AccountURL, cred, nil)
	default:
		return nil, fmt.Errorf("storage: unknown backend %q", cfg.Backend)
	}
	if err != nil {
		return nil, fmt.Errorf("storage client: %w", err)
	}

	store := &AzureBlobStore{client: client, container: cfg.Container}
	if err := store.ensureContainer(ctx); err != nil {
		return nil, err
	}
	return store, nil
}

func (s *AzureBlobStore) ensureContainer(ctx context.Context) error {
	_, err := s.client.CreateContainer(ctx, s.container, nil)
	if err != nil && !bloberror.HasCode(err, bloberror.ContainerAlreadyExists) {
		return fmt.Errorf("create container %q: %w", s.container, err)
	}
	return nil
}

// Put streams the blob. The returned URI is az://<container>/<key>.
func (s *AzureBlobStore) Put(ctx context.Context, key string, r io.Reader, contentType string, size int64) (string, error) {
	_, err := s.client.UploadStream(ctx, s.container, key, r, &azblob.UploadStreamOptions{
		HTTPHeaders: &blob.HTTPHeaders{BlobContentType: &contentType},
	})
	if err != nil {
		return "", fmt.Errorf("upload %q: %w", key, err)
	}
	return fmt.Sprintf("az://%s/%s", s.container, key), nil
}

func (s *AzureBlobStore) Delete(ctx context.Context, key string) error {
	_, err := s.client.DeleteBlob(ctx, s.container, key, nil)
	if err != nil && !bloberror.HasCode(err, bloberror.BlobNotFound) {
		return err
	}
	return nil
}

// DeleteURI removes the blob named by an az://<container>/<key> URI. The
// container must match the one this store writes to.
func (s *AzureBlobStore) DeleteURI(ctx context.Context, uri string) error {
	return deleteURI(ctx, uri, s.container, s.Delete)
}

func parseBlobURI(uri string) (string, string, error) {
	if !strings.HasPrefix(uri, "az://") {
		return "", "", fmt.Errorf("invalid blob URI %q", uri)
	}
	container, key, ok := strings.Cut(strings.TrimPrefix(uri, "az://"), "/")
	if !ok || container == "" || key == "" {
		return "", "", fmt.Errorf("invalid blob URI %q", uri)
	}
	return container, key, nil
}

// deleteURI parses an az://<container>/<key> URI and calls remove with the
// key. The container must match the one the store writes to.
func deleteURI(ctx context.Context, uri, container string, remove func(context.Context, string) error) error {
	got, key, err := parseBlobURI(uri)
	if err != nil {
		return err
	}
	if got != container {
		return fmt.Errorf("blob URI container %q does not match %q", got, container)
	}
	return remove(ctx, key)
}
