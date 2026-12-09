package app

import (
	"errors"

	"github.com/stratum-project/stratum/services/ingest-api/internal/domain"
)

// Small wrappers keep the use case readable and make the dependency on
// sentinel errors explicit.

func errorsIsNotFound(err error) bool { return errors.Is(err, domain.ErrNotFound) }

func errorsIsDuplicate(err error) bool { return errors.Is(err, domain.ErrDuplicateKey) }
