{{- define "messageops.postgresql.fullname" -}}
{{- printf "%s-postgres" (.Release.Name | trunc 45 | trimSuffix "-") -}}
{{- end -}}

{{- define "messageops.application.configMapName" -}}
{{- printf "%s-app-config" (.Release.Name | trunc 45 | trimSuffix "-") -}}
{{- end -}}

{{- define "messageops.backend.fullname" -}}
{{- printf "%s-backend" (.Release.Name | trunc 45 | trimSuffix "-") -}}
{{- end -}}

{{- define "messageops.backend.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: backend
{{- end -}}

{{- define "messageops.backend.labels" -}}
{{ include "messageops.backend.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "messageops.migration.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: migration
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "messageops.postgresql.headlessName" -}}
{{- printf "%s-headless" (include "messageops.postgresql.fullname" .) -}}
{{- end -}}

{{- define "messageops.postgresql.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: postgresql
{{- end -}}

{{- define "messageops.postgresql.labels" -}}
{{ include "messageops.postgresql.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "messageops.postgresql.probeCommand" -}}
- sh
- -ec
- exec pg_isready -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" -d "$POSTGRES_DB"
{{- end -}}
