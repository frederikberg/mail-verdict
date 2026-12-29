{{/*
Expand the name of the chart.
*/}}
{{- define "mail-verdict.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "mail-verdict.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "mail-verdict.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "mail-verdict.labels" -}}
helm.sh/chart: {{ include "mail-verdict.chart" . }}
{{ include "mail-verdict.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "mail-verdict.selectorLabels" -}}
app.kubernetes.io/name: {{ include "mail-verdict.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Name of the ServiceAccount to use.
*/}}
{{- define "mail-verdict.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "mail-verdict.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- required "serviceAccount.name: the keeper knows the app by a service account of its own" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Name of the Secret to reference for the database URL, the instance key and API keys.
*/}}
{{- define "mail-verdict.secretName" -}}
{{- if .Values.existingSecret }}
{{- .Values.existingSecret }}
{{- else }}
{{- include "mail-verdict.fullname" . }}
{{- end }}
{{- end }}

{{/*
Image tag, falling back to the chart's appVersion.
*/}}
{{- define "mail-verdict.imageTag" -}}
{{- default .Chart.AppVersion .Values.image.tag }}
{{- end }}

{{/*
Port the application actually listens on.

`config.server.port` is the value the app reads, so it wins when set. The
Service port stays independent: it is what clients connect to, and defaults to
the same number only for convenience.
*/}}
{{- define "mail-verdict.appPort" -}}
{{- dig "server" "port" .Values.service.port .Values.config }}
{{- end }}

{{/*
Port the liveness listener binds -- a plain background socket, separate
from the app's own port, so the liveness probe reaches it even when a
handler blocks the app's event loop. `config.server.liveness_port` wins
when set, the same override precedence as `mail-verdict.appPort` above.
*/}}
{{- define "mail-verdict.livenessPort" -}}
{{- dig "server" "liveness_port" .Values.livenessPort .Values.config }}
{{- end }}

{{/*
The keeper: names and labels. None of them, and nothing in its pod template, may change with a
release of the app: the pods would be replaced with it.
*/}}
{{- define "mail-verdict.keeper.fullname" -}}
{{- printf "%s-keeper" (include "mail-verdict.fullname" . | trunc 56 | trimSuffix "-") }}
{{- end }}

{{- define "mail-verdict.keeper.selectorLabels" -}}
app.kubernetes.io/name: mail-verdict-keeper
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "mail-verdict.keeper.labels" -}}
helm.sh/chart: {{ include "mail-verdict.chart" . }}
{{ include "mail-verdict.keeper.selectorLabels" . }}
app.kubernetes.io/version: {{ .Values.keeper.image.tag | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "mail-verdict.shapesName" -}}
{{- printf "%s-shapes" (include "mail-verdict.fullname" . | trunc 56 | trimSuffix "-") }}
{{- end }}

{{/*
The token that names a pod to the keeper. Good for nothing else: the API server refuses it.
*/}}
{{- define "mail-verdict.keeperTokenVolume" -}}
- name: keeper-token
  projected:
    sources:
      - serviceAccountToken:
          audience: {{ .Values.keeper.audience }}
          expirationSeconds: 3600
          path: token
{{- end }}

{{/*
The pod specs of the app and of the keeper. The workloads run them, and shapes.yaml tells the
keeper what they look like: both come from here, so they cannot differ. A compared field is
written the way the API server returns it (explicit expirationSeconds, strings quoted).
*/}}
{{- define "mail-verdict.podSpec" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
serviceAccountName: {{ include "mail-verdict.serviceAccountName" . }}
automountServiceAccountToken: false
# A Service called mail-verdict-... would otherwise put MAIL_VERDICT_* variables into the pod.
enableServiceLinks: false
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
containers:
  - name: mail-verdict
    securityContext:
      {{- toYaml .Values.securityContext | nindent 6 }}
    image: "{{ .Values.image.repository }}:{{ include "mail-verdict.imageTag" . }}"
    imagePullPolicy: {{ .Values.image.pullPolicy }}
    ports:
      # Derived from `config.server.port` when set, since that is the port the application
      # binds; otherwise it follows `service.port`.
      - name: https
        containerPort: {{ include "mail-verdict.appPort" . }}
        protocol: TCP
      # The liveness probe's own port -- see livenessProbe below and the comment on
      # `livenessPort` in values.yaml.
      - name: liveness
        containerPort: {{ include "mail-verdict.livenessPort" . }}
        protocol: TCP
      {{- range $index, $port := .Values.recipientPorts }}
      - name: recipient-{{ $index }}
        containerPort: {{ $port }}
        protocol: TCP
      {{- end }}
    env:
      - name: MAIL_VERDICT_CONFIG_OVERRIDE_PATH
        value: {{ .Values.configOverridePath | quote }}
      # Names match the `${VAR}` placeholders of the image's config/config.yaml.
      - name: MAIL_VERDICT_DATABASE_URL
        valueFrom:
          secretKeyRef:
            name: {{ include "mail-verdict.secretName" . }}
            key: {{ .Values.existingSecretKeys.databaseUrl }}
      - name: ENCRYPTION_KEY
        valueFrom:
          secretKeyRef:
            name: {{ include "mail-verdict.secretName" . }}
            key: {{ .Values.existingSecretKeys.encryptionKey }}
      # Provider keys are read as a fallback -- see the chart README's secrets section. Prefer
      # setting them through the running application instead.
      - name: ANTHROPIC_API_KEY
        valueFrom:
          secretKeyRef:
            name: {{ include "mail-verdict.secretName" . }}
            key: {{ .Values.existingSecretKeys.anthropicApiKey }}
            optional: true
      - name: OPENAI_API_KEY
        valueFrom:
          secretKeyRef:
            name: {{ include "mail-verdict.secretName" . }}
            key: {{ .Values.existingSecretKeys.openaiApiKey }}
            optional: true
      # Read by the PostgreSQL driver, for every connection the app and its migrations make.
      {{- if .Values.databaseTls.caSecret.name }}
      - name: PGSSLMODE
        value: verify-full
      - name: PGSSLROOTCERT
        value: /etc/mail-verdict/database-ca/ca.crt
      {{- else if .Values.databaseTls.enabled }}
      - name: PGSSLMODE
        value: require
      {{- end }}
      {{- if .Values.tls.secretName }}
      - name: MAIL_VERDICT_SERVER_TLS_CERTIFICATE
        value: /etc/mail-verdict/tls/tls.crt
      - name: MAIL_VERDICT_SERVER_TLS_KEY
        value: /etc/mail-verdict/tls/tls.key
      {{- end }}
      - name: MAIL_VERDICT_KEEPER_ADDRESSES
        value: "{{ include "mail-verdict.keeper.fullname" . }}:{{ .Values.keeper.port }}"
      - name: MAIL_VERDICT_KEEPER_TOKEN_FILE
        value: /var/run/secrets/keeper/token
      - name: MAIL_VERDICT_KEEPER_SECRETS_DIR
        value: ""
      - name: MAIL_VERDICT_KEEPER_RECIPIENT_PORTS
        value: {{ join "," .Values.recipientPorts | quote }}
      {{- with .Values.extraEnv }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
    {{- with .Values.extraEnvFrom }}
    envFrom:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    startupProbe:
      {{- toYaml .Values.startupProbe | nindent 6 }}
    livenessProbe:
      {{- toYaml .Values.livenessProbe | nindent 6 }}
    {{- if .Values.readinessProbe.enabled }}
    readinessProbe:
      httpGet:
        path: {{ .Values.readinessProbe.path }}
        port: https
        scheme: HTTPS
      initialDelaySeconds: {{ .Values.readinessProbe.initialDelaySeconds }}
      periodSeconds: {{ .Values.readinessProbe.periodSeconds }}
      timeoutSeconds: {{ .Values.readinessProbe.timeoutSeconds }}
      failureThreshold: {{ .Values.readinessProbe.failureThreshold }}
      successThreshold: {{ .Values.readinessProbe.successThreshold }}
    {{- end }}
    resources:
      {{- toYaml .Values.resources | nindent 6 }}
    volumeMounts:
      - name: config-override
        mountPath: {{ .Values.configOverridePath }}
        subPath: config.override.yaml
        readOnly: true
      - name: tmp
        mountPath: /tmp
      - name: data
        mountPath: /app/data
      - name: keeper-token
        mountPath: /var/run/secrets/keeper
        readOnly: true
      {{- if .Values.tls.secretName }}
      - name: tls
        mountPath: /etc/mail-verdict/tls
        readOnly: true
      {{- end }}
      {{- if .Values.databaseTls.caSecret.name }}
      - name: database-ca
        mountPath: /etc/mail-verdict/database-ca
        readOnly: true
      {{- end }}
      {{- with .Values.extraVolumeMounts }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
volumes:
  - name: config-override
    configMap:
      name: {{ include "mail-verdict.fullname" . }}
  - name: tmp
    emptyDir: {}
  - name: data
    {{- if .Values.persistence.enabled }}
    persistentVolumeClaim:
      claimName: {{ .Values.persistence.existingClaim | default (include "mail-verdict.fullname" .) }}
    {{- else }}
    emptyDir: {}
    {{- end }}
  {{- include "mail-verdict.keeperTokenVolume" . | nindent 2 }}
  {{- with .Values.tls.secretName }}
  - name: tls
    secret:
      secretName: {{ . }}
  {{- end }}
  {{- with .Values.databaseTls.caSecret }}
  {{- if .name }}
  - name: database-ca
    secret:
      secretName: {{ .name }}
      # The Secret may hold the CA's private key as well; only the certificate is mounted.
      items:
        - key: {{ .key }}
          path: ca.crt
  {{- end }}
  {{- end }}
  {{- with .Values.extraVolumes }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "mail-verdict.keeper.podSpec" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
serviceAccountName: {{ include "mail-verdict.keeper.fullname" . }}
# The token for the API server is mounted below, by name, for this pod alone.
automountServiceAccountToken: false
enableServiceLinks: false
{{- with .Values.keeper.priorityClassName }}
priorityClassName: {{ . }}
{{- end }}
securityContext:
  {{- toYaml .Values.keeper.podSecurityContext | nindent 2 }}
containers:
  - name: keeper
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop:
          - ALL
    image: "{{ .Values.keeper.image.repository }}:{{ .Values.keeper.image.tag }}"
    imagePullPolicy: {{ .Values.keeper.image.pullPolicy }}
    ports:
      - name: keeper
        containerPort: {{ .Values.keeper.port }}
        protocol: TCP
    env:
      - name: KEEPER_PORT
        value: {{ .Values.keeper.port | quote }}
      - name: KEEPER_GATE
        value: kubernetes
      # One ConfigMap per chart: this one's, and the sync service's.
      - name: KEEPER_SHAPES
        value: "{{ include "mail-verdict.shapesName" . }},{{ .Values.keeper.syncShape }}"
      - name: KEEPER_AUDIENCE
        value: {{ .Values.keeper.audience | quote }}
      - name: KEEPER_TOKEN
        value: /var/run/secrets/keeper/token
      - name: KEEPER_COPIES
        value: {{ .Values.keeper.replicas | quote }}
      - name: KEEPER_PEERS
        value: {{ if gt (int .Values.keeper.replicas) 1 }}"{{ include "mail-verdict.keeper.fullname" . }}:{{ .Values.keeper.port }}"{{ else }}""{{ end }}
    # No probe runs a command: a process it did not start makes the keeper exit with every key.
    # Ready means filled by the other copies, so a rolling update waits for the hand-over.
    startupProbe:
      tcpSocket:
        port: keeper
      periodSeconds: 2
      timeoutSeconds: 5
      failureThreshold: 60
    livenessProbe:
      tcpSocket:
        port: keeper
      periodSeconds: 20
      timeoutSeconds: 5
      failureThreshold: 6
    readinessProbe:
      httpGet:
        path: /ready
        port: keeper
      periodSeconds: 2
      timeoutSeconds: 5
      failureThreshold: 3
    resources:
      {{- toYaml .Values.keeper.resources | nindent 6 }}
    volumeMounts:
      - name: keeper-token
        mountPath: /var/run/secrets/keeper
        readOnly: true
      - name: api-access
        mountPath: /var/run/secrets/kubernetes.io/serviceaccount
        readOnly: true
volumes:
  {{- include "mail-verdict.keeperTokenVolume" . | nindent 2 }}
  - name: api-access
    projected:
      sources:
        - serviceAccountToken:
            expirationSeconds: 3600
            path: token
        - configMap:
            name: kube-root-ca.crt
            items:
              - key: ca.crt
                path: ca.crt
        - downwardAPI:
            items:
              - path: namespace
                fieldRef:
                  fieldPath: metadata.namespace
# Spread over the nodes that take pods: one copy each where there are enough, shared evenly where
# there are not. A node being drained does not count, so its copy starts elsewhere at once.
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    nodeTaintsPolicy: Honor
    labelSelector:
      matchLabels:
        {{- include "mail-verdict.keeper.selectorLabels" . | nindent 8 }}
{{- with .Values.keeper.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.keeper.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}
