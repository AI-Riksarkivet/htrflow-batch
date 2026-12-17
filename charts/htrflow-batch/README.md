# htrflow-batch (Helm chart)

The platform half of htrflow-batch on a Kubernetes cluster: the Kueue queue
objects, the model-cache PVC, the web front (campaign browser, Universal
Viewer and the status API) with the results proxy that serves result files
behind a login, a NetworkPolicy for every pod role, and the Kyverno policies
that hold the namespace to digest-pinned images from allowed repositories,
pinned model revisions and the exact Job shape the converter renders.

**Campaigns are not in this chart.** `htrflow-campaigns render`
(`packages/converter`) turns a campaigns repo into pipeline and campaign
ConfigMaps and Indexed Jobs, and `htrflow-campaigns apply` applies them, by
hand or as an Argo CD hook
([How campaigns run](../../docs/how-it-works/campaigns.md)).

Every value is declared in `values.schema.json` (unknown keys and wrong
types are refused), explained in `values.yaml` and tabulated in
[Chart values](../../docs/reference/chart.md). `values-prod.yaml` is the
production profile. `ci/` holds the render fixtures lint and tests use;
they are placeholders, never an install.

## Prerequisites

- **Kueue**, CRDs and controller. The chart renders ResourceFlavor,
  ClusterQueue, LocalQueue and WorkloadPriorityClass objects and installs
  neither (`make install-kueue` on a dev cluster).
- **Kyverno** when `security.policies.enabled` or
  `security.verifyImages.enabled`: a release that serves
  `policies.kyverno.io/v1`. The policies are `ValidatingPolicy` and
  `ImageValidatingPolicy` objects, written in CEL; they are tested against
  Kyverno 1.20 (`make install-kyverno` pins it) and have been run on 1.19.
- A **session Secret** (`results.sessionSecret`, key `key`: 32 random
  bytes, base64) that seals login sessions. Not needed with
  `web.enabled: false`.
- An **S3 Secret** (`s3.existingSecret`) with `credentials` in AWS ini
  format and `S3_BUCKET`, plus `S3_ENDPOINT` unless real AWS and an optional
  `S3_VERIFY_TLS: "false"`. Nothing here creates it; on a dev cluster
  [`charts/htrflow-devstack`](../htrflow-devstack) does.
- `web.image` **pinned by digest**. A tag is refused unless
  `security.allowTagImages`, which is for an iteration loop only.
- The namespace's **Pod Security labels**. Helm cannot label a namespace it
  did not create, so run `make psa-labels` once; it reads
  `security.psaEnforce`.

## Installing

[Deploy](../../docs/getting-started/deploy.md) has the production install
from `values-prod.yaml` and the hardening steps;
[Dev cluster](../../docs/development/dev-cluster.md) the dev cluster with
`charts/htrflow-devstack`. `web.enabled: false` leaves the web front and the
results proxy out: campaigns still run and publish to the bucket, and
nothing serves a browser.

## Upgrading

Always `helm upgrade --reset-then-reuse-values`, or pass a full values
file: plain `--reuse-values` keeps the old chart's defaults, and the chart
refuses a values tree that lost `network`. Upgrade the chart first, then
move the hook image and `CONVERTER_REF` in every campaigns repo to the same
release: the job-shape policy admits exactly what that release's converter
renders.

A breaking change is refused at render time, in a sentence that names the
value to change. The steps still worth knowing:

- **0.21**: the policies are `policies.kyverno.io/v1` objects. The old
  `kyverno.io/v1` ClusterPolicies leave the release in the same upgrade,
  so check the namespace is enforced afterwards (the changelog entry says
  how). An Argo CD Application that ignores differences on `ClusterPolicy`
  no longer needs to.
- **0.16**: results are read through the results proxy. `results.sessionSecret`
  is required, `resultsUrl` must end in `/results`, and `converter.yaml`'s
  `results_url` is set to the same value in every campaigns repo.
- **0.14**: `publicResultsBase` became `resultsUrl`, same value.
- **0.13**: `network.iiifCidrs` has no default, and `values-prod.yaml`
  empties the network lists and refuses to render until they are set.
- **0.11**: policies off need `security.policies.allowDisabled`. The web
  Service keeps client addresses, so `network.web.ingressCidrs` lists
  browsers, not nodes, and an empty or wider-than-/8 list needs
  `network.web.allowPublicIngress`.

The full notes for every step are in this file's history
(`git log -p -- charts/htrflow-batch/README.md`).

## Adopting hand-applied resources

Helm refuses to manage an object it did not create. On a cluster where the
model-cache PVC was applied by hand, either keep it outside the chart
(`modelCache.create=false`) or adopt it once before enabling the value:

```bash
kubectl -n <namespace> annotate pvc <modelCache.name> \
  meta.helm.sh/release-name=<release> meta.helm.sh/release-namespace=<namespace> --overwrite
kubectl -n <namespace> label pvc <modelCache.name> app.kubernetes.io/managed-by=Helm --overwrite
```

The `nvidia` RuntimeClass and the device-plugin DaemonSet belong to
`charts/htrflow-devstack`, whose README has their recipe.

## Changelog

### 0.21.0 — 2026-12-17 (the policies as Kyverno `ValidatingPolicy` and `ImageValidatingPolicy`)

Kyverno 1.20 refuses to create or update a `kyverno.io/v1` ClusterPolicy
and, by its own account, no longer runs the ones it has: an upgrade of this
chart on such a cluster was denied at the first policy. The policies are
now `policies.kyverno.io/v1` objects written in CEL. They
refuse and admit what the old ones did, in the same sentences. No value is
added, renamed or removed, and no image moves.

Changed:
- Six ClusterPolicies become eight objects, still cluster-scoped and still
  named for the namespace they hold:
  `htrflow-batch-images-pinned-<ns>`, `-images-allowed-<ns>`,
  `-model-revision-<ns>`, `-job-shape-<ns>`, `-configmap-keys-<ns>` (the
  ConfigMap half of job-shape), `-rbac-scope-web-<ns>` and
  `-rbac-scope-apply-<ns>` (one per identity, each rendered only with its
  identity), all `ValidatingPolicy`; and `-verify-images-<ns>`, an
  `ImageValidatingPolicy`.
- A policy is limited to the release namespace by a `namespaceSelector` on
  `kubernetes.io/metadata.name`, and to the identity it holds by a
  `matchCondition` on the requesting user.
- The three image policies judge a write that brings an image: a create,
  or an update whose images are not the stored object's. An update that
  changes no image, such as the finalizer coming off a finished pod, is
  not judged, so it cannot be held by a pod admitted before the policies
  and does not ask the registry for a signature again.
- The signature policy's webhook is given 30 seconds: reading a signature
  and its transparency-log entry takes several.

Upgrading: `helm upgrade` creates the new objects and deletes the old
ClusterPolicies, which Kyverno 1.20 still allows. An Argo CD sync does the
same when it prunes; without pruning, delete the six
`htrflow-batch-*-<ns>` ClusterPolicies by hand. Then:

    kubectl get validatingpolicies,imagevalidatingpolicies
    kubectl -n <ns> run probe --image=busybox:latest --restart=Never --dry-run=server

Every policy reads `READY true`, and the second command is refused with
"image must be pinned by digest". A campaigns repo's CI needs no change:
the Kyverno 1.19 CLI its workflow installs reads these policies too.
`htrflow-campaigns init` now writes 1.20 (`KYVERNO_VERSION` and its two
checksums), the release the policies are tested with.

### 0.20.1 — 2026-12-08 (v0.14.1: the wrapper on htrflow at `ad686f55`, whose stored ALTO has words and block outlines on the page and split words marked)

`web.image` is the v0.14.1 web image. No value is added, renamed or
removed, and no template changes: an upgrade from 0.20.0 moves the web
front's image and nothing else. The corrected ALTO comes from the v0.14.1
wrapper image, which a pipeline names itself: a pipeline already applied
keeps the image it has, so the fix reaches new pipeline ids.

### 0.20.0 — 2026-12-07 (v0.14.0: export, retry and `pipeline add` in the converter, five-digit page names and JSON beside the XML in the wrapper, search in the web front)

`web.image` is the v0.14.0 web image.

Added:
- **`web.solrUrl`** (`""`): the Solr core the web front's `/search` route
  proxies read-only selects to. Empty leaves search off: no route, and no
  search field in the page's header. The chart opens no network path to
  Solr: under `network.defaultDeny`, a NetworkPolicy of the cluster's own
  lets the web front reach it.

### 0.19.0 — 2026-10-21 (v0.13.0: Python 3.12 wrapper image, htrflow with QualityPrediction from AI-Riksarkivet/htrflow)

Added:
- **`web.enabled`** (`true`): `false` renders neither the web front nor the
  results proxy, and asks for neither `resultsUrl` nor
  `results.sessionSecret`.
- **`network.iiifPorts`** (`[443, 80]`): the ports campaign pods reach the
  IIIF servers on, where 443 and 80 were hard-wired.
- `queue.resources` refuses a resource named twice and a quota of nothing,
  and `queue.priorityClasses` a class named twice, as `queue.flavors`
  already did.
- `modelCache.name`, `s3.existingSecret` and `queue.name` are held to
  object-name rules by the schema.

Changed:
- **`values-prod.yaml`** sets `security.jobImageRepos` to the wrapper's
  repository: the allow-list admits the web and converter images too.
- The install notes say whose ClusterQueue the queue is on when
  `queue.createClusterQueue` is false.
- The packaged chart no longer carries `ci/`.
- The web Deployment no longer sets `HTRFLOW_INTERNAL_RESULTS_BASE` (its
  default is the results proxy), and the duplicate digest check on
  `web.image` is gone.
- This README is the short version; the per-version notes back to 0.1.0
  are in its history.

### 0.18.0 — 2026-10-15

`web.image` is the v0.12.0 web image. No value or template changes.

### 0.17.0 — 2026-10-05

`web.image` is the v0.11.0 web image, whose wrapper carries htrflow's
QualityPrediction step. No value or template changes.

Older entries: `git log -p -- charts/htrflow-batch/README.md`.
