# htrflow-batch: the streaming wrapper (docs: how-it-works/wrapper) on top
# of htrflow, for BOTH architectures. Build context = repo root.
#
# One file, one recipe, no emulation. `uv` segfaults under `qemu-x86_64` and
# the GPU never crosses the emulation boundary anyway (a 2-page volume:
# ~55 s native vs 1 h+ emulated on CPU), so each architecture is built on a
# machine of its own and nothing here ever passes `--platform`.
#
# The htrflow base is built here, from source, for both architectures
# (findings 3060 and the amd64 half of 3104). It used to be two different
# things: on amd64 the published upstream image, whose htrflow is older than
# the API the driver drives (the level-0 pin test fails on it), and on arm64
# a separately built image that the dagger engine could not see. As stages
# of this file it is one recipe that every build path runs -- `make
# build-wrapper`, the dagger functions, the workflows -- from the same
# pinned inputs:
#
#   htrflow-src      htrflow (HTRFLOW_REPO) at HTRFLOW_REF, fetched by
#                    BuildKit. A local checkout replaces it with
#                    `--build-context htrflow-src=<dir>` (`make build-wrapper
#                    HTRFLOW_SRC=<dir>`).
#   htrflow-patched  that source with .docker/htrflow-*.patch applied:
#                    fixes htrflow's Azure Repos main has and GitHub's not
#                    yet.
#   htrflow-builder  the venv, `uv sync --locked` against
#                    .docker/htrflow-base/: htrflow's own pyproject.toml plus
#                    this repository's overlay (torch per architecture), and
#                    the lock both resolve to. htrflow does not commit a lock.
#   htrflow-base     the CUDA runtime image with that venv; the wrapper is
#                    installed on top of it below.
#
# Reproducibility (audit W8/S7, finding 3060): every input is pinned.
#   * images and the uv binary by digest, htrflow by commit;
#   * every Python package from a lockfile, with hashes: htrflow and torch
#     from the base lock (torch 2.13.0/torchvision 0.28.0 from PyPI on both,
#     CUDA 13, kernels through Blackwell sm_120), the wrapper's dependencies
#     and the leaf overrides from the workspace lock, transformers
#     from a hashed requirements file, and the build backend of the packages
#     built here (htrflow, the wrapper) from .docker/build-constraints.txt.
#     Nothing is resolved at build time;
#   * apt packages stay unpinned: Ubuntu's archive drops superseded
#     versions, so an exact apt pin breaks the build on the next security
#     update (a snapshot mirror is the real fix, out of scope here).
# Refreshing a pin: `docker buildx imagetools inspect <ref>` for digests;
# `make lock-htrflow-base` after moving HTRFLOW_REF or the overlay.
#
# Build args:
#   HTRFLOW_REPO           the GitHub repository htrflow is built from,
#                          owner/name. AI-Riksarkivet/htrflow carries the
#                          QualityPrediction step (quality-prediction from
#                          PyPI) since 0.2.6. Since 0.2.7 ultralytics is
#                          an extra of it, which the base installs (YOLO
#                          is every pipeline's segmentation); its kraken
#                          extra is left out.
#   HTRFLOW_REF            the htrflow commit the base is built from, moved by
#                          hand; a new one needs `make lock-htrflow-base`
#                          in the same change, or the build refuses it.
#   HTRFLOW_BASE_REVISION  what the image says it runs, stamped into the
#                          `se.riksarkivet.htrflow.base.revision` label and
#                          into every ALTO (manifest.json only knows the
#                          package version, "0.2.7"). Defaults to
#                          HTRFLOW_REF plus the patches the htrflow-patched
#                          stage applies; `make build-wrapper HTRFLOW_SRC=…`
#                          passes the checkout's `git describe --dirty`.
ARG HTRFLOW_REPO=AI-Riksarkivet/htrflow
ARG HTRFLOW_REF=ad686f558be9dbe9bfa619dd3572f6bafc785a06

FROM scratch AS htrflow-src
ARG HTRFLOW_REPO
ARG HTRFLOW_REF
ADD https://github.com/${HTRFLOW_REPO}.git#${HTRFLOW_REF} /

# htrflow's source with the fixes it has on its Azure Repos main but not yet
# on GitHub, as patch files beside this dockerfile (each says where it comes
# from). `git apply` refuses a patch that no longer matches, so a moved
# HTRFLOW_REF fails here instead of building something else; a checkout that
# already has a fix (`make build-wrapper HTRFLOW_SRC=…` on that main) skips it.
# alpine/git 2.54.0 (multi-arch index digest)
FROM alpine/git:v2.54.0@sha256:03228d7ded483b0b3e55e1de7fa660d70d3e1bb432fa7021d29e192640de11aa AS htrflow-patched
COPY --from=htrflow-src / /src/
COPY .docker/htrflow-reading-order.patch /tmp/patches/
WORKDIR /src
RUN for p in /tmp/patches/*.patch; do \
        git apply --reverse --check "$p" 2>/dev/null || git apply "$p" || exit 1; \
    done

# nvidia/cuda:12.1.0-base-ubuntu22.04 (multi-arch index digest), the base the
# upstream htrflow image uses.
FROM nvidia/cuda:12.1.1-base-ubuntu22.04@sha256:457a4076c56025f51217bff647ca631c7880ad3dbf546b03728ba98297ebbc22 AS htrflow-builder
# uv 0.13.4 (multi-arch index digest). uv picks the interpreter build, so
# it moves with UV_PYTHON.
COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /bin/uv
WORKDIR /app
# The interpreter is uv's CPython build (python-build-standalone), not
# Ubuntu's: jammy packages Python 3.10 only, and Pillow 13 and later need
# 3.11 or newer. Its OpenSSL, expat and sqlite are linked into it, so moving
# UV_PYTHON to the next patch release is what picks up their fixes. It is
# the one download, checked against the SHA-256 uv carries for that build;
# the venv and every sync after it must then find it, not fetch one.
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_NO_CACHE=1 \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON=3.12.15
# Without the pip it comes with, installed or as ensurepip's bundled wheel:
# the image installs nothing at run time, and pip's vendored copies (certifi,
# urllib3, msgpack) are packages a scanner rightly flags and nothing updates.
RUN uv python install --no-bin \
    && rm -rf /opt/python/cpython-*/lib/python3.*/site-packages/pip \
         /opt/python/cpython-*/lib/python3.*/site-packages/pip-*.dist-info \
         /opt/python/cpython-*/lib/python3.*/ensurepip
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-managed
RUN uv venv
# The lock belongs to htrflow's pyproject.toml plus the overlay, so the
# pyproject.toml it is synced with must be exactly that: a checkout at any
# other commit is refused here instead of being installed against a lock
# made for different sources.
COPY .docker/htrflow-base/pyproject.toml .docker/htrflow-base/uv.lock /app/
COPY .docker/htrflow-base/overlay.toml /tmp/overlay.toml
COPY --from=htrflow-patched /src/pyproject.toml /tmp/htrflow-pyproject.toml
RUN cat /tmp/htrflow-pyproject.toml /tmp/overlay.toml | cmp -s - /app/pyproject.toml \
    || { echo "htrflow's pyproject.toml is not the one .docker/htrflow-base/uv.lock was made" \
              "for: run make lock-htrflow-base for this HTRFLOW_REF"; exit 1; }
# The dependencies come from the lock, hashed, as wheels: --no-build fails
# the step instead of building an sdist whose build requirements no lock
# pins.
RUN uv sync --locked --no-install-project --no-build --extra ultralytics
# htrflow itself is built here, and its build backend is not in uv.lock
# (a lock pins what is installed, not what builds it). `uv build` takes it
# from .docker/build-constraints.txt with --require-hashes, which refuses any
# build requirement that is not pinned and hashed there (audit 0923 D-11).
# A wheel, not an editable install: the image runs the installed package, so
# the source tree stays in this stage.
COPY --from=htrflow-patched /src/src/ /app/src/
COPY --from=htrflow-patched /src/LICENSE /src/README.md /app/
RUN --mount=type=bind,source=.docker/build-constraints.txt,target=/tmp/build-constraints.txt \
    uv build --wheel --python /app/.venv/bin/python --require-hashes \
         --build-constraints /tmp/build-constraints.txt -o /tmp/dist . \
    && uv pip install --python /app/.venv/bin/python --no-build --no-deps /tmp/dist/*.whl \
    && rm -rf /tmp/dist

FROM nvidia/cuda:12.1.1-base-ubuntu22.04@sha256:457a4076c56025f51217bff647ca631c7880ad3dbf546b03728ba98297ebbc22 AS htrflow-base
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# The venv's interpreter links to the managed CPython, so both go across to
# the same paths.
COPY --from=htrflow-builder /opt/python /opt/python
COPY --from=htrflow-builder /app/.venv /app/.venv
# No PYTHONPATH: htrflow is an installed wheel in the venv, and /app holds
# nothing but the venv (an empty entry would also put the working directory
# on sys.path).
ENV PATH="/app/.venv/bin:$PATH"
ARG HTRFLOW_REPO
ARG HTRFLOW_REF
ARG HTRFLOW_BASE_REVISION=${HTRFLOW_REF}+reading-order
LABEL org.opencontainers.image.source.htrflow="https://github.com/${HTRFLOW_REPO}/tree/${HTRFLOW_REF}" \
      se.riksarkivet.htrflow.base.revision="${HTRFLOW_BASE_REVISION}"
# Also as ENV: a label is invisible from inside the container, and the
# wrapper stamps this into every ALTO (provenance.py).
ENV HTRFLOW_BASE_REVISION=${HTRFLOW_BASE_REVISION}

FROM htrflow-base AS runtime
LABEL org.opencontainers.image.licenses="EUPL-1.2"

# uv 0.13.4 (multi-arch index digest)
COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /bin/uv
# The venv's interpreter is the only one uv may use here. There is no system
# Python, so `uv export` would otherwise download the newest CPython (with
# its pip and that pip's vendored packages) into /root and leave it in the
# image.
ENV UV_PYTHON=/app/.venv/bin/python \
    UV_PYTHON_DOWNLOADS=never

# The CUDA image's Ubuntu packages lag behind jammy-security (gnupg and
# openssl carry Trivy HIGH findings that Ubuntu has already fixed). Upgrade
# from the Ubuntu archive only: SourceParts=/dev/null hides
# /etc/apt/sources.list.d, where the NVIDIA CUDA repository lives, so no
# CUDA, driver or cuDNN package can move with it.
RUN export DEBIAN_FRONTEND=noninteractive \
    && apt-get update -o Dir::Etc::SourceParts=/dev/null \
    && apt-get upgrade -y -o Dir::Etc::SourceParts=/dev/null \
    && rm -rf /var/lib/apt/lists/*

# The wrapper is a uv workspace member (packages/wrapper). It is installed
# with `uv pip install` into the base image's existing /app/.venv rather than
# with the workspace `uv sync` (ra-skills dockerfile/references/python-uv.md):
# that venv already carries htrflow and torch from the base lock, and
# `uv sync` would prune it back to the lockfile's contents, removing exactly
# the packages this image exists for. Its dependencies are still the LOCKED
# ones: `uv export` renders the wrapper's subtree of uv.lock (pinned, hashed)
# and that is what gets installed; the package itself goes in with --no-deps.
# Bind-mount EVERY workspace member's pyproject.toml — uv needs the whole
# workspace graph to read the lock.
RUN --mount=type=bind,source=uv.lock,target=/opt/workspace/uv.lock \
    --mount=type=bind,source=pyproject.toml,target=/opt/workspace/pyproject.toml \
    --mount=type=bind,source=packages/wrapper/pyproject.toml,target=/opt/workspace/packages/wrapper/pyproject.toml \
    --mount=type=bind,source=packages/converter/pyproject.toml,target=/opt/workspace/packages/converter/pyproject.toml \
    --mount=type=bind,source=packages/web/pyproject.toml,target=/opt/workspace/packages/web/pyproject.toml \
    uv export --directory /opt/workspace --locked --package htrflow-batch-wrapper --no-dev --no-emit-project \
         -o /tmp/wrapper-requirements.txt \
    && uv pip install --python /app/.venv/bin/python --no-build --no-cache --require-hashes \
         -r /tmp/wrapper-requirements.txt \
    && rm /tmp/wrapper-requirements.txt
# The package itself is built with its build backend pinned and hashed, the
# same way as htrflow in the builder stage (audit 0923 D-11), from a bind
# mount: only the wheel goes into the image, not the source and its tests.
RUN --mount=type=bind,source=.docker/build-constraints.txt,target=/tmp/build-constraints.txt \
    --mount=type=bind,source=packages/wrapper,target=/opt/wrapper \
    uv build --wheel --python /app/.venv/bin/python --no-cache --require-hashes \
         --build-constraints /tmp/build-constraints.txt -o /tmp/dist /opt/wrapper \
    && uv pip install --python /app/.venv/bin/python --no-build --no-cache --no-deps /tmp/dist/*.whl \
    && rm -rf /tmp/dist

# No compiler in this image, and no code generated at run time. torch 2.13
# (both architectures) routes some operators through its own Triton kernels
# (torch._native: TrOCR's attention bmm is one), and the first such call
# JIT-compiles Triton's CUDA launcher, a CPython extension, with the system C
# compiler. Without one TrOCR generation dies with "Failed to find C
# compiler"; with one the image carries gcc and the kernel headers for it
# (linux-libc-dev, a steady stream of kernel CVEs). TORCH_DISABLE_NATIVE_JIT
# keeps those operators on torch's precompiled ATen/cuBLAS kernels, so
# nothing writes, compiles or loads new machine code under the read-only
# root filesystem; the check at the end of this file proves the switch
# still works. Nothing else JIT-compiles by default:
# htrflow does not call torch.compile, and ultralytics leaves it off. A
# pipeline that opts into compilation (ultralytics' `compile`, a static
# cache in transformers' generation settings) is unsupported: it fails for
# want of a compiler, on every architecture.
ENV TORCH_DISABLE_NATIVE_JIT=1

# The transformers the image runs, both architectures, pinned here so the
# image says which one it is. It is the 5.x line: a TrOCR model saved by
# transformers 5 carries tokenizer-config keys 4.x cannot read, and 4.x
# decodes its byte-level tokenizer wrongly, while the models saved by 4.x
# load and read the same text under it (B102: the base handwritten models
# compared line by line on both majors). One line, so every pipeline runs on
# the same image and a pipeline never has to pick one.
#
# A hashed requirements file, .docker/transformers.txt, compiled from the
# .in file beside it (`make transformers-requirements`): transformers, the
# tokenizers and huggingface-hub it needs, sentencepiece (arm64: TrOCR's
# slow tokenizer needs it to convert, and 5.x dropped that conversion) and
# protobuf (transformers only imports it on the error path of loading a slow
# tokenizer, and without it that path reports "requires the protobuf
# library" INSTEAD of the real error). They go in with --no-deps
# --require-hashes --no-build, so nothing here is resolved or built from
# source at build time and nothing else in the base moves; the check at the
# end of this file proves their own requirements are met.
RUN --mount=type=bind,source=.docker/transformers.txt,target=/tmp/transformers.txt \
    uv pip install --python /app/.venv/bin/python --no-build --no-cache --no-deps --require-hashes \
         -r /tmp/transformers.txt

# Packages of the base's venv with published fixes that htrflow's own lock
# predates: pillow and Brotli. The `wrapper-image` group in uv.lock pins them
# (pinned, hashed), and they go in last so they are the versions that survive.
# Both are leaves (--no-deps). The group also carries xgboost-cpu, the
# `xgboost` module the quality-prediction step scores with, which the base
# lock leaves out (its overlay drops the CUDA build); its numpy and scipy are
# the base's own versions, so reinstalling them moves nothing. Not here: py7zr, which pagexml-tools caps below
# 0.21, and transformers, which has a step of its own above; py7zr waits
# for htrflow.
RUN --mount=type=bind,source=uv.lock,target=/opt/workspace/uv.lock \
    --mount=type=bind,source=pyproject.toml,target=/opt/workspace/pyproject.toml \
    --mount=type=bind,source=packages/wrapper/pyproject.toml,target=/opt/workspace/packages/wrapper/pyproject.toml \
    --mount=type=bind,source=packages/converter/pyproject.toml,target=/opt/workspace/packages/converter/pyproject.toml \
    --mount=type=bind,source=packages/web/pyproject.toml,target=/opt/workspace/packages/web/pyproject.toml \
    uv export --directory /opt/workspace --locked --only-group wrapper-image --no-emit-project \
         -o /tmp/image-requirements.txt \
    && uv pip install --python /app/.venv/bin/python --no-build --no-cache --no-deps --require-hashes \
         -r /tmp/image-requirements.txt \
    && rm /tmp/image-requirements.txt

# What this image must guarantee, after the transformers step has had its say:
# the WRAPPER's own declared requirements are satisfied by what is installed,
# and so are those of the packages the transformers step installed without
# their dependencies.
# Transformers 5 requires a newer huggingface_hub than the wrapper used to
# accept, and that mismatch belongs at build time, not in a warm-up pod
# -- nothing in CI builds this image, so this is the only gate.
#
# Not `uv pip check`, which validates every distribution in the venv: one base
# venv is already inconsistent for a reason that has nothing to do with this
# image (its torch pin drags in an nvidia wheel built for another platform),
# so the broad check blocks every build on that architecture. This one reads the wrapper's own metadata and nothing else.
RUN /app/.venv/bin/python <<'CHECK'
import sys
from importlib.metadata import PackageNotFoundError, requires, version

from packaging.requirements import Requirement

bad = []
for dist in ("htrflow-batch-wrapper", "transformers", "huggingface-hub"):
    for spec in requires(dist) or []:
        req = Requirement(spec)
        if req.marker and not req.marker.evaluate({"extra": ""}):
            continue
        try:
            have = version(req.name)
        except PackageNotFoundError:
            bad.append(f"{dist}: {spec}: not installed")
            continue
        if not req.specifier.contains(have, prereleases=True):
            bad.append(f"{dist}: {spec}: installed {have}")
if bad:
    sys.exit("requirements not satisfied:\n  " + "\n  ".join(bad))
print("wrapper and transformers requirements satisfied")

# TORCH_DISABLE_NATIVE_JIT (above) is read by torch's private torch._native
# layer, so a torch bump could rename it, or register a JIT-compiled
# override some other way, and nothing would notice until a GPU job died
# for want of a compiler. The overrides register at import, with no GPU, so
# this asserts the outcome: none but the precompiled "native" kind. Both
# architectures run a torch with the layer, so a torch without it, or a
# layer that no longer has this table, fails: the check cannot go stale.
from torch._native import registry

jit = set(registry._dsl_name_to_lib_graph) - {"native"}
if jit:
    sys.exit(f"torch registers JIT-compiled operator overrides: {sorted(jit)}")
print("torch registers no JIT-compiled operator overrides")

# The quality-prediction step's predictor and the xgboost it unpickles models
# with: the base lock leaves xgboost out and the step above puts the CPU build
# in, so the import proves the two halves met. The CUDA build must not be
# there as well (it is the one that brings its own NCCL).
from importlib.metadata import distribution

from quality_prediction.inference import XGBoostQualityPredictor  # noqa: F401
import xgboost

try:
    distribution("xgboost")
    sys.exit("the CUDA xgboost is installed; the image carries xgboost-cpu only")
except PackageNotFoundError:
    pass
print(f"quality-prediction loads; xgboost-cpu {xgboost.__version__}")
CHECK

# torchvision ships CUDA kernels of its own, built separately from torch's.
# A pair whose torchvision lacks an architecture its torch has imports and
# passes every check above, then fails YOLO's NMS on that card with "no kernel
# image is available" (the cu129 pair on Blackwell). Reading the kernels
# compiled into torchvision's extension needs no GPU, so the build checks it.
RUN --mount=type=bind,source=.docker/check_cuda_archs.py,target=/tmp/check_cuda_archs.py \
    /app/.venv/bin/python /tmp/check_cuda_archs.py

# The release this image is published under: the publish workflow passes its
# run tag, `make build-*` passes IMAGE_TAG, and a build that passes nothing
# says "dev". Kept as an env var because the process itself reports it (the
# status page's header shows what the operator deployed, which is this tag
# and not any package's own version), and as the OCI label so an image on a
# registry can be asked the same question without running it.
ARG HTRFLOW_BATCH_VERSION=dev
ENV HTRFLOW_BATCH_VERSION=${HTRFLOW_BATCH_VERSION}
LABEL org.opencontainers.image.version="${HTRFLOW_BATCH_VERSION}"

# Pod Security restricted (D14): run as an unprivileged user. The Job spec
# pins runAsUser 1000 as well — both, so neither side can regress alone.
# Writable paths (HOME, TMPDIR, YOLO_CONFIG_DIR) are set by the Job spec
# into the tmpfs workdir; the root filesystem is mounted read-only.
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin htrflow
USER 1000:1000

ENTRYPOINT ["python", "-m", "htrflow_batch"]
