{{/*
The pieces job-shape.yaml is built from: the variables its validations read
and, per role, the list of everything about a Job that is not the
converter's -- one sentence per finding, so a refused Job is told all of it
at once.
*/}}

{{/* A value as a CEL literal whose maps and lists may hold values of
different types (CEL's own literals may not): each is wrapped in dyn(). */}}
{{- define "htrflow-batch.cel" -}}
{{- if kindIs "map" . -}}
{{- $m := . -}}
{ {{- range $i, $k := keys . | sortAlpha }}{{ if $i }}, {{ end }}{{ $k | toJson }}: dyn({{ include "htrflow-batch.cel" (index $m $k) }}){{ end -}} }
{{- else if kindIs "slice" . -}}
[ {{- range $i, $v := . }}{{ if $i }}, {{ end }}dyn({{ include "htrflow-batch.cel" $v }}){{ end -}} ]
{{- else -}}
{{ toJson . }}
{{- end -}}
{{- end }}

{{/* Who is asking, as a CEL expression. A request on a cluster always says;
the Kyverno CLI run without --userinfo does not, and then nobody is asking:
an identity policy does not match, where reading the field would be an error. */}}
{{- define "htrflow-batch.policyUser" -}}
request.userInfo.?username.orValue('')
{{- end }}

{{- define "htrflow-batch.jobShapeVariables" -}}
- name: pod
  expression: object.spec.template.spec
- name: labels
  expression: object.spec.template.?metadata.?labels.orValue({})
- name: role
  expression: variables.labels[?'app'].orValue('')
- name: containers
  expression: variables.pod.?containers.orValue([])
- name: inits
  expression: variables.pod.?initContainers.orValue([])
- name: ctrs
  expression: variables.containers + variables.inits
# the one container the converter renders
- name: main
  expression: "size(variables.containers) > 0 ? variables.containers[0] : dyn({})"
- name: env
  expression: variables.main.?env.orValue([])
- name: mounts
  expression: variables.main.?volumeMounts.orValue([])
- name: volumes
  expression: variables.pod.?volumes.orValue([])
{{- end }}

{{/*
One role's shape, as CEL variables: the Secrets it may read, the ConfigMap
name prefixes it may mount, its container and init-container names, its
script and, when security.jobImageRepos is set, the repositories its images
come from. The model cache is the one PVC; the batch pod mounts it
read-only (the warm-up fills it). Argument: a dict of root, name (the
variables' prefix), role, secrets, configMaps, containers, initContainers,
args, shape, spec, imageRe. The last variable, <name>Bad, is the list of
findings.
*/}}
{{- define "htrflow-batch.jobShapeRole" -}}
{{- $root := .root }}
{{- $n := .name }}
{{- $shape := .shape }}
{{- $envNames := concat (keys $shape.pinned | sortAlpha) $shape.free $shape.secretEnv (keys $shape.fieldEnv | sortAlpha) }}
{{- $fromNames := concat $shape.secretEnv (keys $shape.fieldEnv | sortAlpha) }}
{{- $allowedKeys := list "name" "image" "command" "args" "env" "volumeMounts" "securityContext" "resources" "imagePullPolicy" "terminationMessagePath" "terminationMessagePolicy" | toJson }}
{{- $volumeKinds := list "configMap" "secret" "persistentVolumeClaim" "emptyDir" | toJson }}
{{- $cache := $root.Values.modelCache.name }}
{{- $prefixes := list }}
{{- range .configMaps }}{{ $prefixes = append $prefixes (printf "v.configMap.?name.orValue('').startsWith(%s)" (toJson .)) }}{{ end }}
{{- $pinned := list }}
{{- range $k, $v := $shape.pinned }}
{{- $pinned = append $pinned (printf "(variables.env.filter(e, e.name == %s).map(e, [string(e.?value.orValue('')), string(has(e.valueFrom))]) != [[%s, 'false']] ? [%s] : [])" (toJson $k) (toJson $v) (toJson $k)) }}
{{- end }}
{{- $field := list }}
{{- range $k, $v := $shape.fieldEnv }}
{{- /* Absent is allowed: the previous converter release rendered no such env. */}}
{{- $field = append $field (printf "(variables.env.exists(e, e.name == %s) && variables.env.filter(e, e.name == %s).map(e, e.?valueFrom.?fieldRef.?fieldPath.orValue('')) != [%s] ? [%s] : [])" (toJson $k) (toJson $k) (toJson $v) (toJson $k)) }}
{{- end }}
{{- $gate := `^n=0; until \[ -f /data/[A-Za-z0-9._/-]+\.done \]; do n=\$\(\(n\+10\)\); \[ "\$n" -le [0-9]+ \] \|\| \{ echo "no warm-up marker at /data/[A-Za-z0-9._/-]+\.done after [0-9]+s: the pipeline's warm-up Job has not finished" >&2; exit 13; \}; sleep 10; done$` }}
{{- $strangers := printf "variables.ctrs.filter(c, c.exists(k, !(k in %s)))" $allowedKeys }}
{{- $otherVolumes := printf "variables.volumes.filter(v, size(v) != 2 || !('name' in v) || !v.exists(k, k in %s))" $volumeKinds }}
{{- $configMaps := printf "variables.volumes.filter(v, has(v.configMap) && (!(%s) || (v.configMap.?name.orValue('').startsWith('campaign-') && v.configMap.?name.orValue('').endsWith('-status'))))" (join " || " $prefixes) }}
{{- $claims := printf "variables.volumes.filter(v, has(v.persistentVolumeClaim) && v.persistentVolumeClaim.?claimName.orValue('') != %s)" (toJson $cache) }}
{{- $pipeline := "variables.volumes.filter(v, v.name == 'pipeline')" }}
{{- $checks := list }}
{{- $checks = append $checks (printf "(variables.containers.map(c, c.name) != %s ? ['containers are ' + variables.containers.map(c, c.name).join(', ') + %s] : [])" (toJson .containers) (printf ", not %s" (join ", " .containers) | toJson)) }}
{{- $checks = append $checks (printf "(variables.inits.map(c, c.name) != %s ? ['init containers are ' + variables.inits.map(c, c.name).join(', ') + %s] : [])" (toJson .initContainers) (printf ", not %s" (join ", " .initContainers | default "none") | toJson)) }}
{{- $checks = append $checks "(variables.main.?command.orValue([]) != ['/bin/sh', '-c'] ? ['the command is ' + variables.main.?command.orValue([]).join(' ') + ', not /bin/sh -c'] : [])" }}
{{- $checks = append $checks (printf "(variables.main.?args.orValue([]) != [%s] ? ['the script is not the one the converter renders'] : [])" (toJson .args)) }}
{{- if .initContainers }}
{{- $checks = append $checks (printf "(size(variables.inits) == 0 || size(variables.inits[0].?command.orValue([])) != 3 || variables.inits[0].command[0] != '/bin/sh' || variables.inits[0].command[1] != '-c' || !variables.inits[0].command[2].matches(%s) || has(variables.inits[0].args) ? ['the init container is not the warm-up gate the converter renders'] : [])" (toJson $gate)) }}
{{- end }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? ['fields the converter never renders (a probe or a hook is a command of its own) in: ' + %s.map(c, c.name).join(', ')] : [])" $strangers $strangers) }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? ['volumes other than configMap, secret, persistentVolumeClaim and emptyDir: ' + %s.map(v, v.?name.orValue('?')).join(', ')] : [])" $otherVolumes $otherVolumes) }}
{{- $checks = append $checks (printf "(size(variables.%sSecrets) > 0 ? ['Secrets this pod may not read: ' + variables.%sSecrets.join(', ') + %s] : [])" $n $n (printf " (allowed: %s)" (join ", " .secrets | default "none") | toJson)) }}
{{- $checks = append $checks "(variables.ctrs.exists(c, size(c.?envFrom.orValue([])) > 0) ? ['envFrom, which the converter never renders'] : [])" }}
{{- $checks = append $checks (printf "(variables.env.exists(e, !(e.name in %s)) ? ['env the converter never renders: ' + variables.env.filter(e, !(e.name in %s)).map(e, e.name).join(', ')] : [])" (toJson $envNames) (toJson $envNames)) }}
{{- $checks = append $checks (printf "(size(variables.%sPinned) > 0 ? [\"env not at the converter's value: \" + variables.%sPinned.join(', ')] : [])" $n $n) }}
{{- $checks = append $checks (printf "(size(variables.%sFrom) > 0 ? ['env from somewhere the converter never reads: ' + variables.%sFrom.join(', ')] : [])" $n $n) }}
{{- $notBytes := printf "variables.env.filter(e, e.name in %s && !e.?value.orValue('').matches('^[1-9][0-9]*$'))" (toJson $shape.bytes) }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? [%s.map(e, e.name).join(', ') + ' is not a number of bytes'] : [])" $notBytes $notBytes) }}
{{- $checks = append $checks "(variables.inits.exists(c, size(c.?env.orValue([])) > 0) ? ['the init container carries env'] : [])" }}
{{- $checks = append $checks (printf "(variables.mounts.map(m, [m.name, m.mountPath]) != %s || !variables.inits.all(c, c.?volumeMounts.orValue([]).map(m, [m.name, m.mountPath]) == %s) || variables.ctrs.exists(c, c.?volumeMounts.orValue([]).exists(m, has(m.subPathExpr) || (m.?subPath.orValue('') != '' && m.name != 'data'))) ? [\"mounts are not the converter's\"] : [])" (toJson $shape.mounts) (toJson $shape.initMounts)) }}
{{- $checks = append $checks (printf "(dyn(variables.pod.?securityContext.orValue({})) != %s || variables.ctrs.exists(c, dyn(c.?securityContext.orValue({})) != %s) ? [\"securityContext is not the converter's\"] : [])" (include "htrflow-batch.cel" .spec.podSecurity) (include "htrflow-batch.cel" .spec.containerSecurity)) }}
{{- $checks = append $checks "(variables.pod.?hostNetwork.orValue(false) || variables.pod.?hostPID.orValue(false) || variables.pod.?hostIPC.orValue(false) || variables.pod.?shareProcessNamespace.orValue(false) || size(variables.pod.?hostAliases.orValue([])) > 0 ? ['host namespaces or aliases, which the converter never renders'] : [])" }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? ['ConfigMaps this pod may not mount: ' + %s.map(v, v.configMap.?name.orValue('?')).join(', ')] : [])" $configMaps $configMaps) }}
{{- $checks = append $checks (printf "(variables.volumes.exists(v, (has(v.configMap) && (has(v.configMap.items) || v.configMap.?defaultMode.orValue(420) != 420)) || (has(v.secret) && (has(v.secret.items) || v.secret.?defaultMode.orValue(0) != %v))) ? ['a volume with a file mode or items the converter never renders'] : [])" (int .spec.secretMode)) }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? [%s + %s.map(v, v.persistentVolumeClaim.?claimName.orValue('?')).join(', ')] : [])" $claims (printf "PVCs other than the model cache (%s): " $cache | toJson) $claims) }}
{{- if eq .role "htrflow-batch" }}
{{- $checks = append $checks "(variables.volumes.exists(v, has(v.persistentVolumeClaim) && v.name != 'data') || variables.ctrs.exists(c, c.?volumeMounts.orValue([]).exists(m, m.name == 'data' && m.?readOnly.orValue(false) != true)) ? ['the model cache mounted writable: only the warm-up writes it'] : [])" }}
{{- end }}
{{- $checks = append $checks "(variables.env.filter(e, e.name == 'PIPELINE_PATH').map(e, e.?value.orValue('')) != ['/config/pipeline.yaml'] ? ['PIPELINE_PATH is not /config/pipeline.yaml'] : [])" }}
{{- $checks = append $checks "(variables.mounts.filter(m, m.mountPath.startsWith('/config')).map(m, [m.mountPath, m.name, m.?subPath.orValue(''), m.?subPathExpr.orValue('')]) != [['/config', 'pipeline', '', '']] ? ['the pipeline volume is not the one mount at /config'] : [])" }}
{{- $checks = append $checks (printf "(size(%s) == 0 || !%s[0].?configMap.?name.orValue('').startsWith('htr-pipeline-') ? ['the pipeline volume is not an htr-pipeline-* ConfigMap'] : [])" $pipeline $pipeline) }}
{{- if .imageRe }}
{{- $outside := printf "variables.ctrs.filter(c, has(c.image)).map(c, c.image).filter(i, !i.split('@')[0].matches(%s))" (toJson .imageRe) }}
{{- $checks = append $checks (printf "(size(%s) > 0 ? ['images from outside security.jobImageRepos: ' + %s.join(', ')] : [])" $outside $outside) }}
{{- end }}
# every Secret the pod names, in an env var or a volume, that is not its own
- name: {{ $n }}Secrets
  expression: >-
    (variables.ctrs.map(c, c.?env.orValue([]).filter(e, has(e.valueFrom) && has(e.valueFrom.secretKeyRef)).map(e, e.valueFrom.secretKeyRef.?name.orValue(''))).flatten()
    + variables.volumes.filter(v, has(v.secret)).map(v, v.secret.?secretName.orValue(''))).filter(s, !(s in {{ toJson .secrets }}))
# the env vars that are not at the one value the converter renders
- name: {{ $n }}Pinned
  expression: >-
    {{ join "\n+ " $pinned | nindent 4 | trim }}
# the env vars read from somewhere the converter never reads
- name: {{ $n }}From
  expression: >-
    variables.env.filter(e, e.name in {{ toJson $fromNames }} && !has(e.valueFrom)).map(e, e.name)
    + variables.env.filter(e, has(e.valueFrom)
    && !(e.name in {{ toJson $shape.secretEnv }} && e.valueFrom.map(k, k) == ['secretKeyRef'])
    && !(e.name in {{ toJson (keys $shape.fieldEnv | sortAlpha) }} && e.valueFrom.map(k, k) == ['fieldRef'])).map(e, e.name)
    {{- range $field }}
    + {{ . }}
    {{- end }}
- name: {{ $n }}Bad
  expression: >-
    {{ join "\n+ " $checks | nindent 4 | trim }}
{{- end }}
