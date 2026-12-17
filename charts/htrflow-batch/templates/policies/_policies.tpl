{{/*
The pieces the policies share. They are Kyverno ValidatingPolicies
(policies.kyverno.io), written in CEL: the kyverno.io ClusterPolicy kind they
replace is refused by Kyverno 1.20.
*/}}

{{/* The release namespace and no other, by the label the API server itself
sets on every Namespace and nobody can change. Goes under matchConstraints. */}}
{{- define "htrflow-batch.policyNamespace" -}}
namespaceSelector:
  matchLabels:
    kubernetes.io/metadata.name: {{ .Release.Namespace | quote }}
{{- end }}

{{/* Every request that brings an image into the namespace: a Job, a Pod,
and the subresource `kubectl debug` adds an ephemeral container through. */}}
{{- define "htrflow-batch.policyImagesMatch" -}}
matchConstraints:
  {{- include "htrflow-batch.policyNamespace" . | nindent 2 }}
  resourceRules:
    - apiGroups: [batch]
      apiVersions: [v1]
      operations: [CREATE, UPDATE]
      resources: [jobs]
    - apiGroups: [""]
      apiVersions: [v1]
      operations: [CREATE, UPDATE]
      resources: [pods, pods/ephemeralcontainers]
{{- end }}

{{/* `variables.images`: every image reference the object carries -- its
containers of all three kinds and its image volumes -- whether the object
is a Pod or a Job's pod template. */}}
{{- define "htrflow-batch.policyImagesVariables" -}}
- name: podSpec
  expression: >-
    object.kind == 'Job' ? object.spec.template.spec : object.spec
- name: images
  expression: >-
    (variables.podSpec.?containers.orValue([])
    + variables.podSpec.?initContainers.orValue([])
    + variables.podSpec.?ephemeralContainers.orValue([])).filter(c, has(c.image)).map(c, c.image)
    + variables.podSpec.?volumes.orValue([]).filter(v, has(v.image) && has(v.image.reference)).map(v, v.image.reference)
{{- end }}
