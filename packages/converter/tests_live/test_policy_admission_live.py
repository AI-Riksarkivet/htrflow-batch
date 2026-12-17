"""The chart's policies, asked of a cluster's own admission controller.

test_policy_admission.py runs every rule through the Kyverno CLI. The CLI
cannot ask four things, and this file asks a cluster instead:

* whether the cluster's Kyverno accepts the policies at all, and reports
  them ready (its webhook compiles every expression; the CLI's compiler is
  the CLI's);
* an UPDATE whose stored object differs from the one sent -- the CLI sends
  the object as its own `oldObject`, so "relabel a foreign object" and
  "change a Workload" are not requests it can make;
* a subresource request (`kubectl debug` writes `pods/ephemeralcontainers`);
* an update that changes an image, and one that does not, on a pod that was
  there before the policies;
* a signature read from the registry by the admission controller itself.

`make policy-live` runs it. It is not under `tests/`, so the default suite
-- which has no cluster and refuses a skip -- never collects it.

It needs kubectl as a cluster admin (it impersonates the chart's two
ServiceAccounts), Kyverno and Kueue on the cluster, and for the signature
cases a route from Kyverno to Docker Hub and Sigstore. It makes a namespace
of its own with the production profile's policies for it, and removes both.
What it creates there is what the cases need to exist: two suspended Jobs
(Kueue gives each a Workload), a ConfigMap and two pods no node will take,
one of them from before the policies.
Every request a case is about is a server-side dry run.
"""

import json
import secrets
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from htrflow_converter import render
from htrflow_converter.models import ConverterConfig
from htrflow_converter.parse import load

REPO = Path(__file__).resolve().parents[3]
CHART = REPO / "charts" / "htrflow-batch"
FIXTURE = REPO / "packages" / "converter" / "tests" / "fixtures" / "good"
MANAGED = "htrflow.riksarkivet.se/managed-by"
DIGEST = "sha256:" + "a" * 64
#: In the production profile's allow-list; a Job is not asked for a
#: signature (its pods are), so the digest need not exist.
WRAPPER = f"docker.io/riksarkivet/htrflow-batch@{DIGEST}"
#: A pod with this selector is stored and never scheduled: nothing is pulled.
NO_NODE = {"policy-live/no-node": "true"}


def run(*cmd: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True)


def must(*cmd: str, stdin: str | None = None) -> str:
    done = run(*cmd, stdin=stdin)
    assert done.returncode == 0, f"{' '.join(cmd)}\n{done.stdout}\n{done.stderr}"
    return done.stdout


def until(what: str, check, seconds: int = 90):
    deadline = time.monotonic() + seconds
    while True:
        found = check()
        if found:
            return found
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(2)


class Live:
    """One namespace, its policies, and requests made of it."""

    def __init__(self, namespace: str, policies: str) -> None:
        self.namespace = namespace
        self.policies = policies
        self.apply_sa = f"system:serviceaccount:{namespace}:htrflow-campaigns"
        self.web_sa = f"system:serviceaccount:{namespace}:htrflow-web"
        self.signed = yaml.safe_load((CHART / "values.yaml").read_text())["web"][
            "image"
        ]

    def ask(self, *args: str, user: str | None = None, body: dict | None = None):
        """("admitted" | "refused", output) for one dry-run request. Anything
        else -- RBAC, a schema error, no route -- is not a verdict of the
        policies and fails the case."""
        cmd = ["kubectl", "-n", self.namespace, *args, "--dry-run=server"]
        if user:
            cmd += ["--as", user]
        done = run(*cmd, stdin=yaml.safe_dump(body) if body else None)
        out = done.stdout + done.stderr
        if done.returncode == 0:
            return "admitted", out
        assert "denied the request" in out and "kyverno" in out, out
        return "refused", out

    def create(self, body: dict, user: str | None = None):
        return self.ask("create", "-f", "-", user=user, body=body)

    def pod(self, name: str, image: str, **spec) -> dict:
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "namespace": self.namespace},
            "spec": {"containers": [{"name": "main", "image": image}], **spec},
        }

    def rendered(self) -> dict[tuple[str, str], dict]:
        """What the converter renders for the good fixture, for this
        namespace, from an image the profile allows."""
        campaigns, pipelines, cfg = load(
            FIXTURE / "campaigns", FIXTURE / "pipelines", FIXTURE / "converter.yaml"
        )
        cfg = ConverterConfig.model_validate(
            {**cfg.model_dump(by_alias=True), "namespace": self.namespace}
        )
        kyrk = next(c for c in campaigns if c.name == "kyrk")
        demo = pipelines["demo-v1"].model_copy(update={"image": WRAPPER})
        objects = render.campaign_objects(kyrk, demo, cfg)
        objects += render.pipeline_objects(demo, cfg)
        return {(o["kind"], o["metadata"]["name"]): o for o in objects}

    def workload(self, job: str) -> str:
        def find() -> str | None:
            listed = json.loads(
                must("kubectl", "-n", self.namespace, "get", "workloads", "-o", "json")
            )
            for item in listed["items"]:
                owners = item["metadata"].get("ownerReferences", [])
                if any(o["kind"] == "Job" and o["name"] == job for o in owners):
                    return item["metadata"]["name"]
            return None

        return until(f"Kueue's Workload for Job {job}", find)


@pytest.fixture(scope="module")
def live() -> Iterator[Live]:
    for tool in ("kubectl", "helm"):
        assert shutil.which(tool), f"{tool} is not on PATH"
    namespace = f"htr-policy-live-{secrets.token_hex(3)}"
    cfg = load(
        FIXTURE / "campaigns", FIXTURE / "pipelines", FIXTURE / "converter.yaml"
    )[2]
    policies = must(
        "helm", "template", "htr", str(CHART), "-n", namespace,
        "-f", str(CHART / "values-prod.yaml"),
        "-f", str(CHART / "ci" / "default-values.yaml"),
        "-f", str(CHART / "ci" / "prod-values.yaml"),
        "--set", "apply.rbac.enabled=true",
        "--set", f"s3.existingSecret={cfg.s3_secret}",
        "--set", f"modelCache.name={cfg.data_pvc}",
        "--show-only", "templates/policies/*.yaml",
    )  # fmt: skip
    cluster = Live(namespace, policies)
    must("kubectl", "create", "namespace", namespace)
    try:
        _prepare(cluster)
        yield cluster
    finally:
        run("kubectl", "delete", "-f", "-", "--ignore-not-found", stdin=policies)
        run("kubectl", "delete", "namespace", namespace, "--wait=false")


def _prepare(cluster: Live) -> None:
    ns = cluster.namespace
    names = [d["metadata"]["name"] for d in yaml.safe_load_all(cluster.policies) if d]
    kinds = [d["kind"] for d in yaml.safe_load_all(cluster.policies) if d]
    assert sorted(set(kinds)) == ["ImageValidatingPolicy", "ValidatingPolicy"]
    # Before the policies: a pod they would refuse today.
    earlier = cluster.pod("earlier", "busybox:latest", nodeSelector=NO_NODE)
    must("kubectl", "apply", "-f", "-", stdin=yaml.safe_dump(earlier))
    must("kubectl", "apply", "-f", "-", stdin=cluster.policies)

    def ready() -> bool:
        for kind, name in zip(kinds, names):
            state = must(
                "kubectl", "get", kind.lower(), name,
                "-o", "jsonpath={.status.conditionStatus.ready}",
            )  # fmt: skip
            if state != "true":
                return False
        return True

    until("Kyverno to report every policy ready", ready)

    # RBAC comes before admission: the two identities get every verb the
    # cases use, so a refusal can only be a policy's.
    writers = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "policy-live", "namespace": ns},
        "rules": [
            {
                "apiGroups": ["", "batch", "kueue.x-k8s.io"],
                "resources": ["configmaps", "jobs", "workloads"],
                "verbs": ["*"],
            }
        ],
    }
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "policy-live", "namespace": ns},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "policy-live",
        },
        "subjects": [
            {"kind": "ServiceAccount", "name": sa, "namespace": ns}
            for sa in ("htrflow-campaigns", "htrflow-web")
        ],
    }
    ours = dict(cluster.rendered()[("Job", "kyrk")])
    ours["spec"] = {**ours["spec"], "suspend": True}
    foreign = json.loads(json.dumps(ours))
    foreign["metadata"]["name"] = "foreign"
    # Kueue's queue label and nothing of the converter's: Kueue still makes
    # a Workload for it.
    queue = "kueue.x-k8s.io/queue-name"
    foreign["metadata"]["labels"] = {queue: ours["metadata"]["labels"][queue]}
    foreign["spec"]["template"]["metadata"]["labels"] = {"app": "foreign"}
    parked = cluster.pod("parked", cluster.signed, nodeSelector=NO_NODE)
    settings = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "team-settings", "namespace": ns},
        "data": {"a": "b"},
    }

    # The webhook learns of a new policy a moment after it is ready: wait
    # until the plainest rule answers before anything is read as a verdict.
    def enforced() -> bool:
        probe = cluster.pod("probe", "busybox:latest")
        done = run(
            "kubectl", "create", "-f", "-", "--dry-run=server",
            stdin=yaml.safe_dump(probe),
        )  # fmt: skip
        return "denied the request" in done.stderr

    until("the policies to be enforced", enforced)
    for body in (writers, binding, settings, ours, foreign, parked):
        must("kubectl", "apply", "-f", "-", stdin=yaml.safe_dump(body))


# --- the converter's own objects, as the identity that applies them --------


def test_what_the_converter_renders_is_admitted(live: Live):
    rendered = live.rendered()
    for key in (("ConfigMap", "campaign-kyrk"), ("Job", "htr-warmup-demo-v1")):
        verdict, out = live.create(rendered[key], user=live.apply_sa)
        assert verdict == "admitted", out
    # The campaign Job exists (suspended): the same render again is an UPDATE.
    job = dict(rendered[("Job", "kyrk")])
    job["spec"] = {**job["spec"], "suspend": True}
    verdict, out = live.ask(
        "apply", "--server-side", "--force-conflicts", "-f", "-",
        user=live.apply_sa, body=job,
    )  # fmt: skip
    assert verdict == "admitted", out


def test_a_pipeline_is_admitted_once_every_model_has_a_revision(live: Live):
    """The fixture pins no model revision and the profile requires one: the
    cluster's Kyverno parses pipeline.yaml (`yaml.parse`) and names the
    models. With a revision where each loader reads it, the same ConfigMap
    is admitted."""
    pipeline = live.rendered()[("ConfigMap", "htr-pipeline-demo-v1")]
    verdict, out = live.create(pipeline, user=live.apply_sa)
    assert verdict == "refused" and "not pinned to a revision" in out, out

    doc = yaml.safe_load(pipeline["data"]["pipeline.yaml"])
    revision = "0123456789abcdef0123456789abcdef01234567"
    for step in doc["steps"]:
        settings = step.get("settings", {}).get("model_settings")
        if settings is None:
            continue
        if step["settings"].get("model", "").lower() == "yolo":
            settings["revision"] = revision
        else:
            settings["model_kwargs"] = {"revision": revision}
            settings["processor_kwargs"] = {"revision": revision}
    pinned = {**pipeline, "data": {"pipeline.yaml": yaml.safe_dump(doc)}}
    verdict, out = live.create(pinned, user=live.apply_sa)
    assert verdict == "admitted", out


def test_a_job_the_converter_would_not_render_is_refused(live: Live):
    job = json.loads(json.dumps(live.rendered()[("Job", "htr-warmup-demo-v1")]))
    job["spec"]["template"]["spec"]["containers"][0]["env"].append(
        {
            "name": "EXTRA",
            "valueFrom": {"secretKeyRef": {"name": "someone-elses", "key": "k"}},
        }
    )
    verdict, out = live.create(job, user=live.apply_sa)
    assert verdict == "refused" and "someone-elses" in out, out


# --- an update is judged against what is stored ----------------------------


def test_the_apply_identity_cannot_adopt_a_foreign_object(live: Live):
    """The delete rule reads the object's `managed-by` label, and the same
    identity may patch every Job and ConfigMap in the namespace. Relabel,
    then delete: the first step is where it has to stop."""
    verdict, out = live.ask(
        "label", "configmap", "team-settings", f"{MANAGED}=converter",
        user=live.apply_sa,
    )  # fmt: skip
    assert verdict == "refused" and "may not take over" in out, out
    verdict, out = live.ask("label", "configmap", "team-settings", "x=y")
    assert verdict == "admitted", out


@pytest.mark.parametrize(
    "kind,name,expected",
    [
        ("configmap", "team-settings", "refused"),
        ("job", "foreign", "refused"),
        ("job", "kyrk", "admitted"),
    ],
)
def test_the_apply_identity_deletes_only_what_the_converter_rendered(
    live: Live, kind: str, name: str, expected: str
):
    """A DELETE carries the object as `oldObject` and no `object`."""
    verdict, out = live.ask("delete", kind, name, user=live.apply_sa)
    assert verdict == expected, out


def test_the_apply_identity_pauses_a_converter_workload_and_changes_nothing_else(
    live: Live,
):
    """Pausing a running campaign is `spec.active` on Kueue's Workload, the
    one write the apply identity has there. Whose Workload it is, is read
    from the Job that owns it (`resource.List` at admission)."""
    ours = live.workload("kyrk")

    def patch(workload: str, spec: dict):
        return live.ask(
            "patch", "workload", workload, "--type=merge",
            "-p", json.dumps({"spec": spec}), user=live.apply_sa,
        )  # fmt: skip

    verdict, out = patch(ours, {"active": False})
    assert verdict == "admitted", out
    verdict, out = patch(ours, {"queueName": "elsewhere"})
    assert verdict == "refused" and "may only pause or resume" in out, out
    verdict, out = patch(live.workload("foreign"), {"active": False})
    assert verdict == "refused" and "may only pause or resume" in out, out


def test_the_read_api_writes_its_status_configmaps_and_no_other(live: Live):
    def write(name: str, key: str):
        return live.ask(
            "create", "configmap", name, f"--from-literal={key}=x", user=live.web_sa
        )

    verdict, out = write("campaign-kyrk-status", "status")
    assert verdict == "admitted", out
    verdict, out = write("htr-pipeline-other", "pipeline.yaml")
    assert verdict == "refused" and "campaign-<name>-status" in out, out


# --- images: every way a pod gets one --------------------------------------


def test_an_image_is_pinned_and_from_the_allow_list(live: Live):
    """Each policy has a webhook of its own, and the API server reports the
    first refusal: an image wrong in two ways names one of them."""
    verdict, out = live.create(live.pod("p", "busybox:latest"))
    assert verdict == "refused" and "htrflow-batch-images-" in out, out
    verdict, out = live.create(live.pod("p", f"docker.io/library/busybox@{DIGEST}"))
    assert verdict == "refused" and "allowed repository" in out, out


def test_a_debug_container_is_held_to_the_same_rules(live: Live):
    """`kubectl debug` writes `pods/ephemeralcontainers`, a request the CLI
    does not send. On the dev cluster a busybox debug container once got
    past policies that matched pods alone."""

    def debug(image: str):
        container = {"name": "debugger", "image": image, "command": ["sh"]}
        return live.ask(
            "patch", "pod", "parked", "--subresource=ephemeralcontainers",
            "--type=strategic",
            "-p", json.dumps({"spec": {"ephemeralContainers": [container]}}),
        )  # fmt: skip

    verdict, out = debug("busybox:latest")
    assert verdict == "refused" and "busybox:latest" in out, out
    verdict, out = debug(live.signed)
    assert verdict == "admitted", out


def test_a_deployment_is_not_matched_only_the_pod_it_makes(live: Live):
    """The policies name jobs and pods and generate no rules for other
    controllers: a bad image in a Deployment is refused when its ReplicaSet
    creates the Pod, and the message is on that Pod's events
    (docs/reference/chart.md says where to look)."""
    template = {
        "metadata": {"labels": {"app": "d"}},
        "spec": live.pod("p", "busybox:latest")["spec"],
    }
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "d", "namespace": live.namespace},
        "spec": {"selector": {"matchLabels": {"app": "d"}}, "template": template},
    }
    verdict, out = live.create(deployment)
    assert verdict == "admitted", out


def test_a_pod_from_before_the_policies_is_judged_when_its_image_changes(
    live: Live,
):
    """A write that brings no image is not the image policies' business:
    the Job controller takes the finalizer off a finished pod with an
    update, and a pod admitted under an earlier allow-list has to be able
    to end. Changing the image is a write that brings one."""
    verdict, out = live.ask("label", "pod", "earlier", "seen=yes")
    assert verdict == "admitted", out

    def image(reference: str):
        patch = {"spec": {"containers": [{"name": "main", "image": reference}]}}
        return live.ask(
            "patch", "pod", "earlier", "--type=strategic", "-p", json.dumps(patch)
        )

    verdict, out = image("busybox:stable")
    assert verdict == "refused" and "busybox:stable" in out, out
    verdict, out = image(live.signed)
    assert verdict == "admitted", out


def test_an_image_volume_is_an_image_too(live: Live):
    mounted = live.pod(
        "p",
        live.signed,
        volumes=[{"name": "m", "image": {"reference": "busybox:latest"}}],
    )
    verdict, out = live.create(mounted)
    assert verdict == "refused" and "busybox:latest" in out, out


def test_the_release_signature_is_read_from_the_registry(live: Live):
    """The image the chart ships for the web front is signed by the release
    workflow; a digest the registry does not have cannot be verified, and
    under `failurePolicy: Fail` that is a refusal."""
    verdict, out = live.create(live.pod("p", live.signed))
    assert verdict == "admitted", out
    repository = live.signed.split("@")[0]
    verdict, out = live.create(live.pod("p", f"{repository}@{DIGEST}"))
    assert verdict == "refused", out


def test_another_namespace_is_not_this_chart_s_business(live: Live):
    """The policies are cluster-scoped objects that select one namespace."""
    done = run(
        "kubectl", "-n", "default", "create", "-f", "-", "--dry-run=server",
        stdin=yaml.safe_dump(
            {**live.pod("p", "busybox:latest"), "metadata": {"name": "p"}}
        ),
    )  # fmt: skip
    assert "htrflow-batch-" not in done.stderr, done.stderr
