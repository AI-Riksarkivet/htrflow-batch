"""Every image dockerfile must see the whole uv workspace graph.

`uv export`/`uv sync --frozen` read uv.lock, and uv.lock describes every
workspace member — so a dockerfile that bind-mounts only *some* members'
``pyproject.toml`` files fails the build the moment the member list changes.
It did: removing ``packages/reconciler`` (B63) left all three dockerfiles
mounting a path that no longer exists and every image build broke with
``"/packages/reconciler/pyproject.toml": not found``. Nothing in CI builds
these dockerfiles (dagger builds its own container graph), so this test is
the gate.

The wrapper has ONE dockerfile, and one recipe, for both architectures: it
builds its own htrflow base from pinned sources, so the same bind-mount
block serves both arches by construction — what needs guarding instead is
that the base stays pinned, that the image carries no compiler and compiles
nothing at run time, and that nothing in the build path ever asks for a
foreign platform: `uv` segfaults under `qemu-x86_64`, so both images are built on a
runner of their own architecture and never emulated.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
DOCKERFILES = [
    "htrflow-batch.dockerfile",
    "htrflow-web.dockerfile",
    "htrflow-campaigns.dockerfile",
]
WRAPPER_DOCKERFILE = REPO / ".docker" / "htrflow-batch.dockerfile"
_BIND = re.compile(r"--mount=type=bind,source=(packages/[^,]+/pyproject\.toml),")

# What a runtime compiler looks like in an apt line. The runtime image had
# gcc, libc6-dev and python3.10-dev for Triton's JIT, and libc6-dev drags in
# linux-libc-dev, a steady stream of kernel CVEs (audit 0923).
_COMPILER_PACKAGES = re.compile(
    r"\b(gcc|g\+\+|clang|build-essential|libc6-dev|linux-libc-dev|python3[.\d]*-dev)\b"
)
BUILD_CONSTRAINTS = REPO / ".docker" / "build-constraints.txt"
HTRFLOW_BASE = REPO / ".docker" / "htrflow-base"
PYPI = "https://pypi.org/simple"

# Build paths that must never cross-build: a `--platform` flag or a
# qemu/binfmt setup step is exactly how the wrapper image ends up emulated.
# Prose may of course NAME qemu — saying why not to is the point — so only
# the things that actually turn emulation on are matched.
BUILD_PATHS = [
    REPO / "Makefile",
    *sorted((REPO / ".dagger").glob("*.go")),
    *sorted((REPO / ".github" / "workflows").glob("*.yml")),
    *sorted((REPO / ".github" / "actions").rglob("*.yml")),
]
_EMULATION = re.compile(r"--platform|setup-qemu|qemu-user|binfmt", re.I)


def _members() -> set[str]:
    return {
        f"packages/{p.parent.name}/pyproject.toml"
        for p in REPO.glob("packages/*/pyproject.toml")
    }


@pytest.mark.parametrize("name", DOCKERFILES)
def test_binds_every_workspace_member(name: str) -> None:
    text = (REPO / ".docker" / name).read_text()
    assert set(_BIND.findall(text)) == _members()


@pytest.mark.parametrize("name", DOCKERFILES)
def test_no_stale_copy_of_a_removed_member(name: str) -> None:
    text = (REPO / ".docker" / name).read_text()
    copied = re.findall(r"^COPY (packages/\S+/pyproject\.toml)", text, re.M)
    assert set(copied) <= _members()


@pytest.mark.parametrize("name", DOCKERFILES)
def test_the_publish_tag_is_baked_into_both_images(name: str) -> None:
    """The status page's header names what the operator deployed, which is the
    publish tag -- not any package's own version. Both images take it as a
    build arg, keep it as an env var the process can read and stamp it as the
    OCI version label, so an image can always be asked what it is."""
    text = (REPO / ".docker" / name).read_text()
    assert "ARG HTRFLOW_BATCH_VERSION=dev" in text
    assert "ENV HTRFLOW_BATCH_VERSION=${HTRFLOW_BATCH_VERSION}" in text
    assert 'org.opencontainers.image.version="${HTRFLOW_BATCH_VERSION}"' in text


def _commands(text: str) -> list[list[str]]:
    """The shell commands of every RUN, as argument lists: continuation
    lines joined, --mount options dropped, one list per `&&` part."""
    commands = []
    for line in _logical_lines(text):
        if line.startswith("RUN ") and "<<" not in line:
            for part in line[4:].split("&&"):
                words = [w for w in shlex.split(part) if not w.startswith("--mount=")]
                if words:
                    commands.append(words)
    return commands


def _option(words: list[str], name: str) -> str | None:
    return words[words.index(name) + 1] if name in words else None


def test_campaigns_image_is_distroless_nonroot_and_locked():
    text = (REPO / ".docker/htrflow-campaigns.dockerfile").read_text()
    final = re.split(r"^FROM ", text, flags=re.M)[-1]
    assert re.match(
        r"gcr\.io/distroless/cc-debian13:nonroot@sha256:[0-9a-f]{64}\s", final
    )
    commands = _commands(text)
    installs = [
        c
        for c in commands
        if c[:2] == ["uv", "sync"]
        and {"--locked", "--no-install-workspace", "--no-build"} <= set(c)
        and _option(c, "--package") == "htrflow-converter"
        and _option(c, "--extra") == "hook"
    ]
    assert installs, "the converter's dependencies are not synced --locked"
    builds = [
        c
        for c in commands
        if c[:2] == ["uv", "build"]
        and {"--wheel", "--require-hashes"} <= set(c)
        and _option(c, "--package") == "htrflow-converter"
    ]
    assert builds, "the converter is not built with a hashed build backend"
    instructions = dict(
        line.split(" ", 1) for line in _logical_lines(final) if " " in line
    )
    assert instructions["USER"] == "1000:1000"
    assert json.loads(instructions["ENTRYPOINT"]) == [
        "/app/.venv/bin/htrflow-campaigns"
    ]


def test_one_wrapper_dockerfile_one_base_for_both_arches() -> None:
    """One file and one htrflow base for both architectures. The amd64 image
    used to run on the upstream htrflow image, whose htrflow is older than
    the API the driver drives, and the arm64 one on a base built elsewhere
    that the dagger engine could not see."""
    assert not (REPO / ".docker" / "htrflow-batch-gpu-arm64.dockerfile").exists()
    assert not (REPO / ".docker" / "htrflow-base.dockerfile").exists()
    text = WRAPPER_DOCKERFILE.read_text()
    assert "FROM htrflow-base AS runtime" in text
    assert "airiksarkivet/htrflow" not in text
    assert "base-${TARGETARCH}" not in text


def _stage(text: str, name: str) -> str:
    stages = re.split(r"^FROM ", text, flags=re.M)
    [stage] = [s for s in stages if re.match(rf"\S+ AS {name}\n", s)]
    return stage


def test_the_wrapper_image_carries_no_compiler_and_compiles_nothing() -> None:
    """torch's own Triton kernels compile Triton's CUDA launcher with the
    system C compiler on first use, which is why the arm64 image used to
    install one. The image switches that JIT off instead, and neither
    runtime stage installs a compiler or headers; the builder stage, which
    does not ship, may."""
    text = WRAPPER_DOCKERFILE.read_text()
    for name in ("htrflow-base", "runtime"):
        for line in _logical_lines(_stage(text, name)):
            if "apt-get install" in line:
                assert not _COMPILER_PACKAGES.search(line), line
    assert re.search(r"^ENV TORCH_DISABLE_NATIVE_JIT=1$", _stage(text, "runtime"), re.M)
    assert "TARGETARCH" not in "\n".join(_logical_lines(text))
    # The switch lives in a private torch module: the build proves it still
    # works (no JIT-compiled override registered), not just that it is set.
    # The CHECK heredoc is Python, so it is read as Python: it imports
    # torch._native's registry, reads it, and a finding exits the build.
    # Both architectures run a torch with the layer, so the import is not
    # guarded: a torch that drops or renames it fails the build instead of
    # passing a check that no longer looks at anything.
    check = ast.parse(_heredoc(text, "CHECK"))
    assert any(
        isinstance(s, ast.ImportFrom)
        and s.module == "torch._native"
        and [a.name for a in s.names] == ["registry"]
        for s in check.body
    ), "the torch._native registry is not imported unconditionally"
    reads = [
        target.id
        for n in ast.walk(check)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(a, ast.Attribute) and ast.unparse(a.value) == "registry"
            for a in ast.walk(n.value)
        )
        for target in n.targets
        if isinstance(target, ast.Name)
    ]
    assert reads, "the registry is imported but never read"
    assert any(
        isinstance(n, ast.If)
        and {x.id for x in ast.walk(n.test) if isinstance(x, ast.Name)} & set(reads)
        and any(
            isinstance(c, ast.Call) and ast.unparse(c.func) == "sys.exit"
            for b in n.body
            for c in ast.walk(b)
        )
        for n in ast.walk(check)
    ), "what the registry holds never fails the build"


def test_the_wrapper_source_stays_out_of_the_image() -> None:
    """The runtime stage builds the wrapper's wheel from a bind mount; a
    COPY would leave its source tree and tests in the image beside the
    installed package."""
    runtime = _stage(WRAPPER_DOCKERFILE.read_text(), "runtime")
    assert not re.search(r"^COPY\s+packages/", runtime, re.M)
    assert "--mount=type=bind,source=packages/wrapper,target=/opt/wrapper" in runtime


def test_nothing_in_the_build_path_asks_for_a_foreign_platform() -> None:
    for path in BUILD_PATHS:
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith(("#", "//")):  # prose may name qemu
                continue
            assert not _EMULATION.search(line), (
                f"{path.name}:{n} cross-builds: {line.strip()}"
            )


def test_the_base_stage_exports_the_htrflow_base_revision():
    """`HTRFLOW_BASE_REVISION` is an OCI label the wrapper cannot read from
    inside the container, so the base stage also exports it as ENV, which
    the runtime stage inherits and `provenance.py` stamps into every ALTO.
    Unset, it is the htrflow commit the base is built from."""
    text = WRAPPER_DOCKERFILE.read_text(encoding="utf-8")
    stages = re.split(r"^FROM ", text, flags=re.M)
    base = [s for s in stages if re.match(r".* AS htrflow-base\n", s)]
    assert len(base) == 1
    assert "ARG HTRFLOW_BASE_REVISION=${HTRFLOW_REF}+alto-subs-escape" in base[0]
    assert "ENV HTRFLOW_BASE_REVISION=${HTRFLOW_BASE_REVISION}" in base[0]


def test_htrflow_patches_are_applied_and_named() -> None:
    """Fixes the pinned htrflow does not have yet ride along as patch files.
    Every one is copied into the htrflow-patched stage, which every later
    htrflow file comes from, is a real diff, and is named in the revision the
    image stamps into its ALTO, so a patched build never passes as the bare
    commit."""
    text = WRAPPER_DOCKERFILE.read_text(encoding="utf-8")
    patches = sorted((REPO / ".docker").glob("htrflow-*.patch"))
    assert patches
    for patch in patches:
        assert f"COPY .docker/{patch.name} /tmp/patches/" in text
        assert "\n--- a/src/htrflow/" in patch.read_text(encoding="utf-8")
        name = patch.stem.removeprefix("htrflow-")
        assert f"ARG HTRFLOW_BASE_REVISION=${{HTRFLOW_REF}}+{name}" in text
    assert "git apply" in text
    assert (
        re.findall(r"COPY --from=(htrflow-(?:src|patched))\b", text)
        == ["htrflow-src"] + ["htrflow-patched"] * 3
    )


def test_transformers_is_one_hashed_install_from_its_requirements_file() -> None:
    """One transformers for every pipeline (B102): the image installs it from
    .docker/transformers.txt and pins it nowhere else, so no build path can
    produce an image on another line."""
    text = WRAPPER_DOCKERFILE.read_text()
    assert "TRANSFORMERS_VERSION" not in text
    assert re.findall(r"transformers==", text) == []
    assert "source=.docker/transformers.txt" in text
    # The transformers step's dependencies must fit the WRAPPER's own
    # requirements at build time, not in a warm-up pod. Deliberately not
    # `uv pip check`: a base venv carries inconsistencies of its own that have
    # nothing to do with this image, and they must not block its builds -- the
    # dockerfile's comment may say so, but no step may run it.
    assert not re.search(r"^\s*RUN.*uv pip check", text, re.M)
    assert re.search(r'for dist in \("htrflow-batch-wrapper", "transformers"', text)
    assert "req.specifier.contains(have" in text

    for path in ("Makefile", ".github/workflows/publish.yml", ".dagger/build.go"):
        assert "TRANSFORMERS_VERSION" not in (REPO / path).read_text(), path


def test_the_library_api_pin_runs_against_the_image_ci_builds() -> None:
    """`test_driver_real.py` is the canary for an htrflow release that
    changes the library API the driver drives -- and no workflow ran it. Both
    ways to run it (`dagger call test-driver`, `make test-driver-real`) were
    things a person had to remember, and nobody did, so the pin protected
    nothing.

    It runs in the job that has already built the wrapper image, through
    `make`: `dagger call test-driver` cannot serve there, because the dagger
    engine builds in its own cache and cannot see a base image that exists
    only in that runner's docker daemon.
    """
    ci = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
    job = ci["jobs"]["build-arm64"]
    built = [s for s in job["steps"] if "docker build" in s.get("run", "")]
    assert len(built) == 1
    tag = re.search(r"-t (\S+)", built[0]["run"]).group(1)

    driver = [s for s in job["steps"] if "test-driver-real" in s.get("run", "")]
    assert len(driver) == 1, "the level-0 pin runs in no workflow"
    # Against the image this job built, not one it would have to pull.
    assert f"WRAPPER_IMAGE={tag}" in driver[0]["run"]
    assert job["steps"].index(driver[0]) > job["steps"].index(built[0])


def _heredoc(text: str, name: str) -> str:
    """The body of the dockerfile heredoc ``<<'name'`` ... ``name``."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if f"<<'{name}'" in line)
    end = lines.index(name, start)
    return "\n".join(lines[start + 1 : end])


def _logical_lines(text: str) -> list[str]:
    """Dockerfile instructions with their continuation lines joined."""
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    return code.replace("\\\n", " ").splitlines()


def test_every_python_install_in_the_wrapper_image_is_locked() -> None:
    """Finding 3060: sentencepiece, transformers and protobuf went in by a
    bare version pin, so their dependencies resolved afresh at every build
    and nothing checked a hash. Every `uv pip install` now installs a
    hashed `uv export` of uv.lock or a hashed requirements file, or a wheel
    the same RUN just built with a hashed build backend, with --no-deps. The
    amd64 torch swap from the cu128 index, the last exception, is gone: torch
    comes from the base's lock."""
    runs = [
        line
        for line in _logical_lines(WRAPPER_DOCKERFILE.read_text())
        if "uv pip install" in line
    ]
    assert runs
    for run in runs:
        for install in (p for p in run.split("&&") if "uv pip install" in p):
            if "--require-hashes" in install:
                continue
            assert install.rstrip().endswith("--no-deps /tmp/dist/*.whl"), install
            assert "uv build --wheel" in run and "--require-hashes" in run, run


@pytest.mark.parametrize("name", DOCKERFILES)
def test_nothing_is_built_with_an_unpinned_build_backend(name: str) -> None:
    """Audit 0923 D-11: a lock pins what is installed, not what builds it,
    so `uv sync` and `uv pip install <dir>` fetched hatchling unpinned and
    unhashed. `uv sync` cannot take hashed build constraints, so it only
    installs dependencies, and it and every `uv pip install` take wheels
    only (--no-build); every package built from
    source goes through `uv build` with .docker/build-constraints.txt and
    --require-hashes, which refuses a build requirement not hashed there."""
    lines = _logical_lines((REPO / ".docker" / name).read_text())
    commands = [c.strip() for line in lines for c in line.split("&&")]
    syncs = [c for c in commands if re.search(r"\buv sync\b", c)]
    builds = [c for c in commands if re.search(r"\buv build\b", c)]
    assert syncs and builds
    for sync in syncs:
        assert "--no-build" in sync, sync
        assert re.search(r"--no-install-(project|workspace)\b", sync), sync
    for build in builds:
        assert "--require-hashes" in build, build
        assert "--build-constraints /tmp/build-constraints.txt" in build, build
    for line in lines:
        if re.search(r"\buv build\b", line):
            assert (
                "--mount=type=bind,source=.docker/build-constraints.txt,"
                "target=/tmp/build-constraints.txt" in line
            ), line
    for install in (c for c in commands if "uv pip install" in c):
        # a directory would be built by pip with an unpinned backend, and an
        # sdist in a requirements file with whatever its build-system asks
        # for: every install takes wheels only
        assert not re.search(r"\s/opt/\S+$|\s\.$", install), install
        assert "--no-build" in install, install


def test_the_build_constraints_are_hatchling_pinned_and_hashed() -> None:
    compiled = BUILD_CONSTRAINTS.read_text()
    pins = re.findall(r"^([a-z0-9-]+)==(\S+)", compiled, re.M)
    assert "hatchling" in dict(pins)
    for name, ver in pins:
        assert re.search(
            rf"^{re.escape(name)}=={re.escape(ver)}[^\n]*\\\n\s+--hash=sha256:",
            compiled,
            re.M,
        ), name
    for pyproject in [
        *REPO.glob("packages/*/pyproject.toml"),
        HTRFLOW_BASE / "pyproject.toml",
    ]:
        system = tomllib.loads(pyproject.read_text())["build-system"]
        assert system["requires"] == ["hatchling"], pyproject


def test_the_transformers_requirements_file_is_hashed_and_compiled() -> None:
    """.docker/transformers.txt is .docker/transformers.in compiled with hashes
    (`make transformers-requirements`): transformers 5 pinned exactly, with the
    packages it needs to load every model the pipelines use."""
    docker = REPO / ".docker"
    compiled = (docker / "transformers.txt").read_text()
    pins = re.findall(r"^([a-z0-9-]+)==(\S+)", compiled, re.M)
    names = {name for name, _ in pins}
    assert {
        "transformers",
        "huggingface-hub",
        "protobuf",
        "sentencepiece",
        "tokenizers",
    } <= names
    assert dict(pins)["transformers"].startswith("5.")
    # every pin carries its hashes, and the .txt is the .in compiled
    for name, ver in pins:
        assert re.search(
            rf"^{re.escape(name)}=={re.escape(ver)}[^\n]*\\\n\s+--hash=sha256:",
            compiled,
            re.M,
        ), name
    wanted = re.findall(
        r"^([a-z0-9-]+==\S+)", (docker / "transformers.in").read_text(), re.M
    )
    assert sorted(wanted) == sorted(f"{n}=={v}" for n, v in pins)
    assert "sentencepiece==0.2.2 ; platform_machine == 'aarch64'" in compiled
    assert not (docker / "transformers").exists()


def test_one_python_for_the_wrapper_image() -> None:
    """The image runs uv's CPython, at the version UV_PYTHON names, in both
    stages: Ubuntu 22.04 packages 3.10 only, and Pillow 13 needs 3.11 or
    newer. The base lock is made for that minor version alone, the workspace
    accepts it, and the packages the `wrapper-image` group reinstalls on top
    of the base (numpy and scipy, for xgboost-cpu) are the base's versions,
    so that step moves only what it is there to move."""
    text = WRAPPER_DOCKERFILE.read_text()
    [python] = re.findall(r"\bUV_PYTHON=(3\.\d+\.\d+)\b", text)
    minor = python.rsplit(".", 1)[0]
    assert "uv python install --no-bin" in text
    assert "/opt/python/cpython-*/lib/python3.*/ensurepip" in text
    runtime = text[text.index("AS runtime") :]
    assert "UV_PYTHON=/app/.venv/bin/python" in runtime
    assert "UV_PYTHON_DOWNLOADS=never" in runtime
    assert "UV_PYTHON_DOWNLOADS=never" in text
    assert "COPY --from=htrflow-builder /opt/python /opt/python" in text
    for line in _logical_lines(text):
        if "apt-get install" in line:
            assert not re.search(r"\bpython3", line), line
    overlay = tomllib.loads((HTRFLOW_BASE / "overlay.toml").read_text())
    [env] = overlay["tool"]["uv"]["environments"]
    low, high = re.findall(r"python_full_version [<>]=? '(3\.\d+)'", env)
    assert low == minor and int(high.split(".")[1]) == int(minor.split(".")[1]) + 1
    for member in ("pyproject.toml", "packages/wrapper/pyproject.toml"):
        floor = tomllib.loads((REPO / member).read_text())["project"]
        assert floor["requires-python"] == f">={minor}", member

    def versions(lock: Path) -> dict[str, str]:
        packages = tomllib.loads(lock.read_text())["package"]
        return {p["name"]: p["version"] for p in packages}

    base = versions(HTRFLOW_BASE / "uv.lock")
    workspace = versions(REPO / "uv.lock")
    for name in ("numpy", "scipy", "pillow"):
        assert base[name] == workspace[name], name


def test_the_htrflow_base_is_built_from_pinned_inputs() -> None:
    """Findings 3060 and 3104: the arm64 base came from htrflow's own
    dockerfile (CUDA image by tag, uv by `latest`) after a fresh `uv lock`,
    and the amd64 one was the upstream image with an older htrflow. Both are
    now stages of the wrapper dockerfile: htrflow by commit, every image by
    digest, synced --locked from the lock committed in .docker/htrflow-base/
    -- which is refused unless the checkout's pyproject.toml is the one it
    was made for."""
    text = WRAPPER_DOCKERFILE.read_text()
    froms = [
        ref
        for ref in re.findall(r"^FROM (\S+)", text, re.M)
        if ref not in ("scratch", "htrflow-base")
    ] + re.findall(r"COPY --from=(\S+:\S+)", text)
    assert froms
    for ref in froms:
        assert re.search(r"@sha256:[0-9a-f]{64}$", ref), ref
    ref = re.search(r"^ARG HTRFLOW_REF=([0-9a-f]{40})$", text, re.M)
    assert ref, "htrflow must be pinned by full commit"
    # The repository is a build arg of its own (the QP step lives in a fork
    # until upstream merges it), named owner/name, and the source label
    # follows it so the image says where its htrflow came from.
    assert re.search(r"^ARG HTRFLOW_REPO=[\w.-]+/[\w.-]+$", text, re.M)
    assert "ADD https://github.com/${HTRFLOW_REPO}.git#${HTRFLOW_REF} /" in text
    assert "https://github.com/${HTRFLOW_REPO}/tree/${HTRFLOW_REF}" in text
    syncs = re.findall(r"^RUN uv sync.*$", text, re.M)
    # ultralytics is an extra of htrflow, and YOLO every pipeline's
    # segmentation; the kraken extra is not installed.
    assert syncs == [
        "RUN uv sync --locked --no-install-project --no-build --extra ultralytics"
    ], syncs
    assert "cmp -s - /app/pyproject.toml" in text
    # htrflow is an installed wheel, so nothing may be put on sys.path by
    # hand: /app/src is gone, and an empty PYTHONPATH entry is the cwd.
    assert "PYTHONPATH" not in "\n".join(_logical_lines(text))

    # The committed pyproject.toml is htrflow's plus the overlay, and the
    # overlay pins one torch/torchvision release, from PyPI, for both
    # architectures: PyPI's builds of the two carry the same GPU
    # architectures, which the cu129 index's did not (its torchvision stopped
    # at sm_90, so YOLO's NMS failed on Blackwell). No second index.
    pyproject = (HTRFLOW_BASE / "pyproject.toml").read_text()
    overlay = (HTRFLOW_BASE / "overlay.toml").read_text()
    assert pyproject.endswith(overlay)
    assert tomllib.loads(pyproject)["project"]["name"] == "htrflow"
    uv = tomllib.loads(overlay)["tool"]["uv"]
    assert "index" not in uv and "sources" not in uv, "torch comes from PyPI"
    pins = dict(c.split("==") for c in uv["constraint-dependencies"] if ";" not in c)
    assert set(pins) == {"torch", "torchvision"}
    lock = tomllib.loads((HTRFLOW_BASE / "uv.lock").read_text())
    for name, version in pins.items():
        [locked] = [p for p in lock["package"] if p["name"] == name]
        assert locked["source"] == {"registry": PYPI}, name
        assert locked["version"] == version, name
    # quality-prediction's xgboost: the base lock drops the CUDA build, and
    # the image installs xgboost-cpu from the workspace lock instead.
    # htrflow's kraken extra is dropped the same way: nothing installs it,
    # and locked it would hold back numpy and scikit-learn for everyone.
    assert uv["override-dependencies"] == [
        "xgboost ; sys_platform == 'never'",
        "kraken ; sys_platform == 'never'",
    ]
    assert not [p for p in lock["package"] if p["name"] in ("xgboost", "kraken")]
    assert [p for p in lock["package"] if p["name"] == "ultralytics"]
    workspace = tomllib.loads((REPO / "pyproject.toml").read_text())
    image_group = workspace["dependency-groups"]["wrapper-image"]
    assert any(r.startswith("xgboost-cpu==") for r in image_group), image_group
    assert "from quality_prediction.inference import XGBoostQualityPredictor" in text
    # ... and the image build proves the pair agrees on architectures.
    text = WRAPPER_DOCKERFILE.read_text()
    assert "/app/.venv/bin/python /tmp/check_cuda_archs.py" in text

    # Nothing builds a base anywhere else any more: a second recipe.
    assert not (REPO / ".github" / "actions" / "build-htrflow-base-arm64").exists()
    for path in BUILD_PATHS:
        text = path.read_text()
        assert "HTRFLOW_ARM64_BASE" not in text, path.name
        assert "build-htrflow-base" not in text, path.name


def test_the_web_image_ships_only_the_site_step_output() -> None:
    """UV's build also emits its demo pages and sample collections. The web
    image copies only the site a build step in the viewer's stage derives
    from uv.html's own references -- never UV's build output itself."""
    text = (REPO / ".docker" / "htrflow-web.dockerfile").read_text()
    assert re.search(r"^RUN node <<'SITE'$", _stage(text, "uv4"), re.M)
    final = re.split(r"^FROM ", text, flags=re.M)[-1]
    assert re.findall(r"^COPY --from=uv4 (\S+) ", final, re.M) == ["/src/site/"]


#: Runs the SITE step with its /src paths under SITE_ROOT, so the script the
#: image builds with is the one tested.
_SITE_ROOT_PRELOAD = """
const fs = require("fs");
const root = process.env.SITE_ROOT;
const at = (p) => (typeof p === "string" && p.startsWith("/src/") ? root + p : p);
for (const name of ["readFileSync", "existsSync", "mkdirSync", "readdirSync"]) {
  const real = fs[name];
  fs[name] = (p, ...rest) => real.call(fs, at(p), ...rest);
}
const cp = fs.cpSync;
fs.cpSync = (from, to, ...rest) => cp.call(fs, at(from), at(to), ...rest);
"""


def _run_site_step(tmp_path: Path, files: dict[str, str]):
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    for rel, body in files.items():
        (tmp_path / "src" / "dist" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "src" / "dist" / rel).write_text(body)
    (tmp_path / "preload.js").write_text(_SITE_ROOT_PRELOAD)
    script = _heredoc((REPO / ".docker" / "htrflow-web.dockerfile").read_text(), "SITE")
    return subprocess.run(
        [node, "--require", str(tmp_path / "preload.js"), "-"],
        input=script,
        capture_output=True,
        text=True,
        env={"SITE_ROOT": str(tmp_path), "PATH": os.environ.get("PATH", "")},
        timeout=60,
    )


def test_the_site_step_copies_the_viewer_page_and_what_it_references(tmp_path):
    page = (
        '<link href="uv.css"><script src="uv-assets/js/UV.js"></script>'
        '<script>fetch("uv-config.json")</script><a href="https://x.org/">x</a>'
    )
    done = _run_site_step(
        tmp_path,
        {
            "uv.html": page,
            "uv.css": "",
            "uv-config.json": "{}",
            "uv-assets/js/UV.js": "",
            "uv-assets/js/chunk-1.js": "",  # loaded by UV.js at run time
            "index.html": "the demo page",
            "collections/sample.json": "{}",
        },
    )
    assert done.returncode == 0, done.stderr
    site = tmp_path / "src" / "site"
    assert sorted(str(p.relative_to(site)) for p in site.rglob("*") if p.is_file()) == [
        "uv-assets/js/UV.js",
        "uv-assets/js/chunk-1.js",
        "uv-config.json",
        "uv.css",
        "uv.html",
    ]


def test_the_site_step_fails_on_a_reference_the_build_did_not_produce(tmp_path):
    done = _run_site_step(
        tmp_path, {"uv.html": '<script src="uv-assets/js/missing.js"></script>'}
    )
    assert done.returncode != 0
    assert "uv-assets/js/missing.js" in done.stderr
