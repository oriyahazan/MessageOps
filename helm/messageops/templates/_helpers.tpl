{{- define "messageops.postgresql.fullname" -}}
{{- printf "%s-postgres" (.Release.Name | trunc 45 | trimSuffix "-") -}}
{{- end -}}

{{- define "messageops.application.configMapName" -}}
{{- printf "%s-app-config" (.Release.Name | trunc 45 | trimSuffix "-") -}}
{{- end -}}

{{- define "messageops.component.fullname" -}}
{{- printf "%s-%s" (.root.Release.Name | trunc 45 | trimSuffix "-") .component -}}
{{- end -}}

{{- define "messageops.component.selectorLabels" -}}
app.kubernetes.io/name: {{ .root.Chart.Name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "messageops.component.labels" -}}
{{ include "messageops.component.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
{{- end -}}

{{- define "messageops.backend.fullname" -}}
{{ include "messageops.component.fullname" (dict "root" . "component" "backend") }}
{{- end -}}

{{- define "messageops.backend.selectorLabels" -}}
{{ include "messageops.component.selectorLabels" (dict "root" . "component" "backend") }}
{{- end -}}

{{- define "messageops.backend.labels" -}}
{{ include "messageops.component.labels" (dict "root" . "component" "backend") }}
{{- end -}}

{{- define "messageops.redis.fullname" -}}
{{ include "messageops.component.fullname" (dict "root" . "component" "redis") }}
{{- end -}}

{{- define "messageops.redis.selectorLabels" -}}
{{ include "messageops.component.selectorLabels" (dict "root" . "component" "redis") }}
{{- end -}}

{{- define "messageops.redis.labels" -}}
{{ include "messageops.component.labels" (dict "root" . "component" "redis") }}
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
