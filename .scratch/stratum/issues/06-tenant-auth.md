# 06: Tenant authentication

**What to build:** An API key resolves to exactly one tenant; missing or unknown keys get 401; cross-tenant reads get 404.

**Blocked by:** 03, 04

**Status:** done

**Verification:** The live upload authenticated with a key created by the seed command; the key is stored as a SHA-256 hash and resolved by the API on each request. `TestUnknownAPIKeyReturns401` covers a present but unknown key, `TestUploadRequiresAnAPIKey` covers a missing key, and `TestGetDocumentIsTenantScoped` covers a cross-tenant read. The live run returned 404 with problem+json for the cross-tenant GET.

- [x] Tests cover key hashing, unknown key, missing key and a cross-tenant GET. — verified; the seed/upload run exercises the hash lookup.
- [x] `make check` is green.
