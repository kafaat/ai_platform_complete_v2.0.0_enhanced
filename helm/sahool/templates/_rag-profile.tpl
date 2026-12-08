{{- /* A mount is transport only; RetrievalProfile still admits the actual receipt. */ -}}
{{- define "sahool.ragRetrievalProfile.validate" -}}
{{- $profile := .Values.ragRetrievalProfile -}}
{{- if not (kindIs "map" $profile) -}}
  {{- fail "ragRetrievalProfile must be an object" -}}
{{- end -}}
{{- if not (kindIs "bool" $profile.enabled) -}}
  {{- fail "ragRetrievalProfile.enabled must be a boolean" -}}
{{- end -}}
{{- if $profile.enabled -}}
  {{- $svc := index .Values.workloads "sahool-rag-retrieval" -}}
  {{- if not $svc.enabled -}}
    {{- fail "ragRetrievalProfile requires the sahool-rag-retrieval workload" -}}
  {{- end -}}
  {{- range $field := list "existingConfigMap" "existingSecret" "key" "collection" "embeddingModel" -}}
    {{- if not (kindIs "string" (index $profile $field)) -}}
      {{- fail (printf "ragRetrievalProfile.%s must be a string" $field) -}}
    {{- end -}}
  {{- end -}}
  {{- if eq (empty $profile.existingConfigMap) (empty $profile.existingSecret) -}}
    {{- fail "ragRetrievalProfile requires exactly one existingConfigMap or existingSecret" -}}
  {{- end -}}
  {{- $resource := coalesce $profile.existingConfigMap $profile.existingSecret -}}
  {{- if or (gt (len $resource) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$" $resource)) -}}
    {{- fail "ragRetrievalProfile resource name must be a Kubernetes DNS subdomain" -}}
  {{- end -}}
  {{- range $label := splitList "." $resource -}}
    {{- if or (gt (len $label) 63) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" $label)) -}}
      {{- fail "ragRetrievalProfile resource name contains an invalid DNS label" -}}
    {{- end -}}
  {{- end -}}
  {{- if or (gt (len $profile.key) 253) (not (regexMatch "^[A-Za-z0-9._-]+$" $profile.key)) -}}
    {{- fail "ragRetrievalProfile.key must be a nonempty ConfigMap/Secret data key" -}}
  {{- end -}}
  {{- if not (regexMatch "^sahool_rag_reindex_[a-zA-Z0-9_-]+$" $profile.collection) -}}
    {{- fail "ragRetrievalProfile.collection must name an explicit sahool_rag_reindex_* collection" -}}
  {{- end -}}
  {{- if not (regexMatch "^nomic-embed-text(:[A-Za-z0-9][A-Za-z0-9._-]*)?$" $profile.embeddingModel) -}}
    {{- fail "ragRetrievalProfile.embeddingModel must name nomic-embed-text with an optional explicit tag" -}}
  {{- end -}}
  {{- range $name := list "RAG_REINDEX_PROFILE_MANIFEST" "QDRANT_COLLECTION" "EMBEDDING_MODEL" -}}
    {{- if or (hasKey ($svc.env | default dict) $name) (hasKey ($svc.secretEnv | default dict) $name) -}}
      {{- fail (printf "ragRetrievalProfile conflicts with workload env/secretEnv %s" $name) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}
