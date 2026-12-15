# ADR-003: Workload Identity instead of Kubernetes Secrets

**Status:** Accepted

## Context

Static storage keys and Service Bus connection strings in Kubernetes Secrets
widen the blast radius and need rotation.

## Decision

Enable AKS OIDC issuer and workload identity. Bind one user-assigned managed
identity per service account with a federated credential. Authenticate with
`DefaultAzureCredential` in Go, Python and KEDA.

Local runs use `STORAGE_AUTH=emulator` semantics through
`STORAGE_BACKEND=azurite` and the public emulator key. That key is not a secret.

## Consequences

- No long-lived cloud credential is mounted into a pod.
- Each identity gets the narrowest role on the narrowest scope.
- Local and cloud need two storage code paths, selected by configuration.
- The local Service Bus emulator accepts only a static connection string. The
  emulator contract tests read it from `TEST_SERVICEBUS_CONNECTION_STRING`;
  local app config and the Helm chart never read a Service Bus connection
  string.
- The Terraform applies the federated credentials; the Helm chart only sets the
  service account annotations.
