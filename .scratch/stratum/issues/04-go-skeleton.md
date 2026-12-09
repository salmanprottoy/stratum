# 04: Go service skeleton

**What to build:** The API answers /healthz and /readyz, logs JSON, returns problem+json errors and owns a pgx pool.

**Blocked by:** 01, 02

**Status:** done

**Verification:** Tests cover `/healthz` (200 JSON), readiness failure (503), an unknown route (404 problem+json) and a wrong method (405 problem+json with `Allow: GET`); the tests assert the exact error code, and `go vet` is clean. The route tests failed first: the 404 was plain text and the 405 had no body or `Allow` header. The router now has `NotFound` and `MethodNotAllowed` handlers, and the OpenAPI file lists 405 on each operation and notes the global 404.

- [x] Handler tests cover health, readiness failure and the error shape; `go vet` is clean. — verified.
- [x] `make check` is green.
