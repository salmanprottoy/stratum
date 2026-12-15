{{- define "stratum-observability.labels" -}}
app.kubernetes.io/name: stratum-observability
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "stratum-observability.appFullname" -}}
{{- if .Values.apps.fullnameOverride -}}
{{- .Values.apps.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-stratum" .Values.apps.releaseName | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
