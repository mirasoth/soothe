{{/* Chart name */}}
{{- define "soothe.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully qualified resource name */}}
{{- define "soothe.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/* Common labels */}}
{{- define "soothe.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "soothe.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selector labels */}}
{{- define "soothe.selectorLabels" -}}
app.kubernetes.io/name: {{ include "soothe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Secret name used by all workloads */}}
{{- define "soothe.secretName" -}}
{{- default (printf "%s-secrets" (include "soothe.fullname" .)) .Values.existingSecret -}}
{{- end -}}

{{/* Image pull policy */}}
{{- define "soothe.imagePullPolicy" -}}
{{- default "IfNotPresent" .Values.imagePullPolicy -}}
{{- end -}}

{{/* Env shared by the Langfuse web and worker deployments */}}
{{- define "soothe.langfuseAppEnv" -}}
- name: NEXTAUTH_URL
  value: {{ .Values.langfuse.nextAuthUrl | quote }}
- name: DATABASE_URL
  value: "postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@{{ include `soothe.fullname` . }}-pgvector:{{ .Values.postgres.service.port }}/langfuse"
- name: SALT
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_SALT
- name: ENCRYPTION_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_ENCRYPTION_KEY
- name: TELEMETRY_ENABLED
  value: {{ .Values.langfuse.telemetryEnabled | quote }}
- name: CLICKHOUSE_MIGRATION_URL
  value: "clickhouse://$(LANGFUSE_CLICKHOUSE_USER):$(LANGFUSE_CLICKHOUSE_PASSWORD)@{{ include `soothe.fullname` . }}-clickhouse:9000"
- name: CLICKHOUSE_URL
  value: "http://{{ include `soothe.fullname` . }}-clickhouse:8123"
- name: CLICKHOUSE_USER
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_CLICKHOUSE_USER
- name: CLICKHOUSE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_CLICKHOUSE_PASSWORD
- name: CLICKHOUSE_CLUSTER_ENABLED
  value: {{ .Values.langfuse.clickHouseClusterEnabled | quote }}
- name: REDIS_HOST
  value: {{ include `soothe.fullname` . }}-redis
- name: REDIS_PORT
  value: "6379"
- name: REDIS_AUTH
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_REDIS_PASSWORD
- name: REDIS_TLS_ENABLED
  value: {{ .Values.langfuse.redisTlsEnabled | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_BUCKET
  value: {{ .Values.langfuse.minioInit.bucket | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_REGION
  value: {{ .Values.langfuse.s3Region | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_MINIO_ROOT_USER
- name: LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_MINIO_ROOT_PASSWORD
- name: LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT
  value: "http://{{ include `soothe.fullname` . }}-minio:9000"
- name: LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE
  value: {{ .Values.langfuse.s3ForcePathStyle | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_PREFIX
  value: events/
- name: LANGFUSE_S3_MEDIA_UPLOAD_BUCKET
  value: {{ .Values.langfuse.minioInit.bucket | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_REGION
  value: {{ .Values.langfuse.s3Region | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_MINIO_ROOT_USER
- name: LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "soothe.secretName" . }}
      key: LANGFUSE_MINIO_ROOT_PASSWORD
- name: LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT
  value: "http://{{ include `soothe.fullname` . }}-minio:9000"
- name: LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE
  value: {{ .Values.langfuse.s3ForcePathStyle | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_PREFIX
  value: media/
{{- end -}}
