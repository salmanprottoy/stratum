{{- define "stratum.name" -}}
stratum
{{- end -}}

{{- define "stratum.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "stratum.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "stratum.labels" -}}
app.kubernetes.io/name: {{ include "stratum.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "stratum.selector" -}}
app.kubernetes.io/name: {{ include "stratum.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Container security context. The numeric user matches the image
Dockerfile: ingest-api is distroless nonroot (65532) and ai-worker creates
user stratum (10001). kubelet cannot verify a named user against runAsNonRoot. */}}
{{- define "stratum.apiContainerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
runAsUser: 65532
runAsGroup: 65532
{{- end -}}

{{- define "stratum.workerContainerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
runAsUser: 10001
runAsGroup: 10001
{{- end -}}

{{/* KEDA runs in its own namespace, so a short service name does not resolve
from it. Qualify each Kafka broker host with the release namespace unless the
host is already an FQDN. */}}
{{- define "stratum.kedaKafkaBrokers" -}}
{{- $hosts := list -}}
{{- range splitList "," (trim .Values.broker.kafka.brokers) -}}
{{- $host := trim . -}}
{{- $parts := splitList ":" $host -}}
{{- if contains "." (index $parts 0) -}}
{{- $hosts = append $hosts $host -}}
{{- else -}}
{{- $port := "" -}}
{{- if gt (len $parts) 1 -}}
{{- $port = printf ":%s" (index $parts 1) -}}
{{- end -}}
{{- $hosts = append $hosts (printf "%s.%s.svc.cluster.local%s" (index $parts 0) $.Release.Namespace $port) -}}
{{- end -}}
{{- end -}}
{{- join "," $hosts -}}
{{- end -}}

{{- define "stratum.env" -}}
- name: BROKER_BACKEND
  value: {{ .Values.broker.backend | quote }}
- name: KAFKA_BROKERS
  value: {{ .Values.broker.kafka.brokers | quote }}
- name: KAFKA_TOPIC
  value: {{ .Values.broker.kafka.topic | quote }}
- name: KAFKA_GROUP_ID
  value: {{ .Values.broker.kafka.group | quote }}
- name: SERVICEBUS_FQDN
  value: {{ .Values.broker.servicebus.fqdn | quote }}
- name: SERVICEBUS_QUEUE
  value: {{ .Values.broker.servicebus.queue | quote }}
- name: STORAGE_BACKEND
  value: {{ .Values.storage.backend | quote }}
- name: STORAGE_ACCOUNT_URL
  value: {{ .Values.storage.accountUrl | quote }}
- name: BLOB_CONTAINER
  value: {{ .Values.storage.container | quote }}
- name: EMBEDDING_PROVIDER
  value: {{ .Values.embedding.provider | quote }}
- name: EMBEDDING_BASE_URL
  value: {{ .Values.embedding.baseUrl | quote }}
- name: EMBEDDING_MODEL
  value: {{ .Values.embedding.model | quote }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ .Values.otel.endpoint | quote }}
{{- end -}}

{{- define "stratum.apiLimitEnv" -}}
- name: RATE_LIMIT_REQUESTS
  value: {{ .Values.limits.rateLimitRequests | quote }}
- name: RATE_LIMIT_WINDOW
  value: {{ .Values.limits.rateLimitWindow | quote }}
- name: TENANT_MAX_DOCUMENTS
  value: {{ .Values.limits.tenantMaxDocuments | quote }}
- name: TENANT_MAX_STORAGE_BYTES
  value: {{ .Values.limits.tenantMaxStorageBytes | quote }}
- name: AI_MONTHLY_BUDGET_USD
  value: {{ .Values.limits.aiMonthlyBudgetUsd | quote }}
- name: EMBEDDING_PRICE_PER_MILLION_TOKENS
  value: {{ .Values.limits.embeddingPricePerMillionTokens | quote }}
{{- end -}}

{{- define "stratum.workerLimitEnv" -}}
- name: AI_MONTHLY_BUDGET_USD
  value: {{ .Values.limits.aiMonthlyBudgetUsd | quote }}
- name: EMBEDDING_PRICE_PER_MILLION_TOKENS
  value: {{ .Values.limits.embeddingPricePerMillionTokens | quote }}
- name: LLM_INPUT_PRICE_PER_MILLION_TOKENS
  value: {{ .Values.limits.llmInputPricePerMillionTokens | quote }}
- name: LLM_OUTPUT_PRICE_PER_MILLION_TOKENS
  value: {{ .Values.limits.llmOutputPricePerMillionTokens | quote }}
- name: LLM_MAX_OUTPUT_TOKENS
  value: {{ .Values.limits.llmMaxOutputTokens | quote }}
{{- end -}}
