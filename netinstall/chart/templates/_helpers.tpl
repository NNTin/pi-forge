{{- define "netinstall.labels" -}}
app.kubernetes.io/name: pi-forge-netinstall
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
{{- end }}

{{- define "netinstall.selector" -}}
app.kubernetes.io/name: pi-forge-netinstall
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "netinstall.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end }}

{{/* The install record: its name must never change, or every device is installed again. */}}
{{- define "netinstall.record" -}}
{{ .Release.Name }}-installed
{{- end }}

{{/* The device view: the device settings without their secrets, for the control page. */}}
{{- define "netinstall.devicesView" -}}
{{ .Release.Name }}-devices-view
{{- end }}

{{/* The rollouts: the control page writes this Secret, the server only reads it. */}}
{{- define "netinstall.rollouts" -}}
{{ .Release.Name }}-rollouts
{{- end }}

{{/* The agents: their keys, pending enrollments and last reports. The server writes it. */}}
{{- define "netinstall.agents" -}}
{{ .Release.Name }}-agents
{{- end }}

{{/* The approvals of the agents' keys: the control page writes it, the server reads it. */}}
{{- define "netinstall.approvals" -}}
{{ .Release.Name }}-approvals
{{- end }}

{{/* The control page's objects: its Deployment, Service, service account and Role. */}}
{{- define "netinstall.control" -}}
{{ .Release.Name }}-control
{{- end }}

{{- define "netinstall.controlSelector" -}}
app.kubernetes.io/name: pi-forge-control
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "netinstall.controlImage" -}}
{{- if .Values.control.image.digest -}}
{{ .Values.control.image.repository }}@{{ .Values.control.image.digest }}
{{- else -}}
{{ .Values.control.image.repository }}:{{ .Values.control.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end }}
