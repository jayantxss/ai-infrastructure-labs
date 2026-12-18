{{- define "incident-monitor.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "incident-monitor.labels" -}}
app.kubernetes.io/name: {{ include "incident-monitor.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version | replace "+" "_" }}
{{- end -}}

{{- define "incident-monitor.chatServiceAccountName" -}}
{{- default (printf "%s-chat" .Release.Name) .Values.chat.kubernetesAccess.serviceAccountName | trunc 63 | trimSuffix "-" -}}
{{- end -}}
