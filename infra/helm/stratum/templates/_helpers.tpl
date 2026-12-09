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
