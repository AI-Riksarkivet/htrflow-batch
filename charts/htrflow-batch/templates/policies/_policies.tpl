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

{{/* Every image reference an object carries -- its containers of all three
kinds and its image volumes -- whether it is a Pod or a Job's pod template.
A CEL list; the argument is the object to read, `object` or `oldObject`. */}}
{{- define "htrflow-batch.policyImageList" -}}
{{- $spec := printf "(%s.kind == 'Job' ? %s.spec.template.spec : %s.spec)" . . . -}}
(({{ $spec }}.?containers.orValue([])
+ {{ $spec }}.?initContainers.orValue([])
+ {{ $spec }}.?ephemeralContainers.orValue([])).filter(c, has(c.image)).map(c, c.image)
+ {{ $spec }}.?volumes.orValue([]).filter(v, has(v.image) && has(v.image.reference)).map(v, v.image.reference))
{{- end }}

{{/* `variables.images`: the images of the object being written. */}}
{{- define "htrflow-batch.policyImagesVariables" -}}
- name: images
  expression: >-
    {{- include "htrflow-batch.policyImageList" "object" | nindent 4 }}
{{- end }}

{{/* Only a write that brings an image is judged: a create, or an update
whose images are not the stored object's. A pod is updated for other
reasons all its life -- the Job controller takes its finalizer off a
finished pod -- and a rule that judged those writes too would hold a pod
that was admitted under an earlier allow-list in Terminating, and would
ask the registry for a signature again each time. Goes under spec. */}}
{{- define "htrflow-batch.policyImagesChanged" -}}
matchConditions:
  - name: brings-an-image
    expression: >-
      request.operation == 'CREATE' ||
      {{- include "htrflow-batch.policyImageList" "object" | nindent 6 }}
      !=
      {{- include "htrflow-batch.policyImageList" "oldObject" | nindent 6 }}
{{- end }}
