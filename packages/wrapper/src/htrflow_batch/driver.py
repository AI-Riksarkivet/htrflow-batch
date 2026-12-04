"""htrflow integration. ALL htrflow imports live inside functions so the
wrapper package imports cleanly on hosts without torch (docs: wrapper)."""

from __future__ import annotations

import gc
import logging
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

from .exportcheck import check_export
from .formats import EXTENSION, json_export
from .stream import discard

log = logging.getLogger("htrflow_batch")

#: The formats the wrapper appends an Export step for whatever the pipeline;
#: one that asks for JSON gets that too (formats.py). process_page requires
#: every format of the run and store.upload_page uploads them, ALTO last.
EXPECTED_FORMATS = ("alto", "page")


@contextmanager
def _tracked_steps(built: list):
    """Record every step htrflow builds, so a failed construction can be torn
    down (W1). ``Pipeline.from_config`` owns the loop that calls ``init_step``
    and keeps its results in a local list, so the only way to reach the steps
    made before the failure is to see them go past: the name is swapped for
    the duration of the construction and put back whatever happens. Only the
    main thread builds pipelines, and an htrflow that does not expose the name
    is simply not tracked."""
    from htrflow.pipeline import pipeline as module  # ty: ignore[unresolved-import]

    original = getattr(module, "init_step", None)
    if original is None:
        yield
        return

    def tracking(step_config):
        # Recorded only once init_step RETURNS, so the step whose own
        # construction raised is not in `built`. That is right for htrflow as
        # it is: Inference.__init__ starts its daemon thread last, after the
        # model is on the GPU, so a step that raised has nothing holding it
        # and the collector takes it and its weights. A step that started a
        # thread before it could fail would need the tracking one level down,
        # inside htrflow.
        step = original(step_config)
        built.append(step)
        return step

    module.init_step = tracking
    try:
        yield
    finally:
        module.init_step = original


def _steps(config) -> list[dict]:
    """The step entries of a parsed pipeline YAML, as htrflow will read them.
    A shape htrflow itself refuses (no ``steps`` list, a step that is not a
    mapping) is left to its own validation, which fails as permanently."""
    steps = config.get("steps") if isinstance(config, dict) else None
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


#: What htrflow's ``Inference.from_config`` takes off a model step's
#: ``settings`` before it calls the model: everything else is merged OVER
#: ``model_settings`` -- ``model_settings | <the rest>`` (htrflow steps.py).
_MODEL_STEP_SETTINGS = ("model", "model_settings", "generation_settings")

#: Where a revision reaches a loader: YOLO and PyLaia take ``revision``, the
#: Hugging Face models (TrOCR, DiT, Donut) ``model_kwargs.revision`` -- the
#: paths the chart's model-revision policy accepts a pin on. Those three also
#: load a processor (its tokenizer, for TrOCR and Donut) from the Hub in a
#: second ``from_pretrained``, from ``processor`` or else the model's repo,
#: at ``processor_kwargs.revision`` (audit 0923 S-3).
_PIN_PATHS = (
    ("revision",),
    ("model_kwargs", "revision"),
    ("processor_kwargs", "revision"),
)

_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _at(mapping: object, path: tuple[str, ...]) -> object:
    for key in path:
        mapping = mapping.get(key) if isinstance(mapping, dict) else None
    return mapping


def _is_commit(value: object) -> bool:
    return isinstance(value, str) and bool(_COMMIT.match(value))


def _model_kwargs(settings: dict) -> tuple[dict, dict]:
    """A model step's ``model_settings`` as written, and the keyword arguments
    htrflow will actually hand the model -- the same merge, reproduced."""
    written = settings.get("model_settings")
    written = written if isinstance(written, dict) else {}
    rest = {k: v for k, v in settings.items() if k not in _MODEL_STEP_SETTINGS}
    return written, written | rest


def _check_pins(index: int, step: dict) -> None:
    """3058: a pin under ``model_settings`` -- the one the model-revision
    policy and ``validate`` read -- must be the revision the model gets. A
    key beside it wins the merge (``revision: null`` for YOLO, an empty
    ``model_kwargs`` or ``processor_kwargs`` for TrOCR) and loads the repo's
    head, which can be pickled code -- or another commit, which is not the
    one that was reviewed. Both of those refuse the shape already; this is the layer
    that holds when a pipeline reached the pod past them. A step pinned
    nowhere is not this rule's to judge: whether that is allowed is the
    chart's ``requireModelRevision``, which admission enforces."""
    settings = step.get("settings")
    if not isinstance(settings, dict) or "model" not in settings:
        return
    written, used = _model_kwargs(settings)
    for path in _PIN_PATHS:
        pin, effective = _at(written, path), _at(used, path)
        if _is_commit(pin) and effective != pin:
            where = ".".join(path)
            raise ValueError(
                f"step {index} ({step.get('step', '?')}): model "
                f"{written.get('model', '?')} does not load its pinned revision — "
                f"model_settings.{where} is {pin}, but the {path[0]} key beside "
                f"model_settings overrides it and htrflow would load revision "
                f"{effective!r}; move every model setting under model_settings"
            )


def _check_steps(config) -> bool:
    """The rules a pipeline file breaks by its text alone, checked on the
    parsed YAML BEFORE ``from_config`` builds anything (3098). Built, every
    model step has put its weights on the GPU -- and the warm-up, which never
    appended Exports, used to pass a pipeline every batch index then loaded
    in full only to exit 13 on. Returns whether the file ends with the one
    Export step it may carry, the request for JSON (formats.py)."""
    asks_json = json_export(config)
    for index, step in enumerate(_steps(config), 1):
        _check_pins(index, step)
    return asks_json


#: What a QualityPrediction step's ``model_settings`` names: the Hub repo,
#: its commit, and the two files in it (docs: reference/campaign-yaml.md).
_QP_MODEL_SETTINGS = frozenset({"model", "revision", "model_file", "bin_config_file"})


def _resolve_quality_models(config) -> bool:
    """Rewrite each QualityPrediction step from the Hub reference a campaign
    pipeline names to the local files htrflow's step takes, in place;
    whether there was one.

    The step (the quality-prediction fork's ``QualityPrediction``) takes
    ``model=`` and ``bin_config=`` as file paths, and its model is a joblib
    pickle -- loading it runs code -- so a pipeline names a pinned Hub commit
    instead, like every other model here, and this is where it becomes a
    path: ``hf_hub_download`` into the recipe's model cache. In the warm-up
    that IS the download; in a batch pod (``HF_HUB_OFFLINE=1``) the same call
    resolves from the read-only cache, and a file missing there is the same
    transient miss as any other model's. A shape that is not a pinned Hub
    reference is refused here too, for a pipeline that reached the pod past
    ``validate`` and admission."""
    found = False
    for index, step in enumerate(_steps(config), 1):
        if str(step.get("step", "")).lower() != "qualityprediction":
            continue
        found = True
        settings = step.get("settings")
        settings = settings if isinstance(settings, dict) else {}
        ms = settings.get("model_settings")
        where = f"step {index} (QualityPrediction)"
        if (
            not isinstance(ms, dict)
            or set(ms) != _QP_MODEL_SETTINGS
            or not all(isinstance(v, str) for v in ms.values())
        ):
            raise ValueError(
                f"{where}: model_settings must name exactly "
                f"{', '.join(sorted(_QP_MODEL_SETTINGS))} — the model is a pickle "
                "loaded from a pinned Hub commit, never a path"
            )
        if not _is_commit(ms["revision"]):
            raise ValueError(
                f"{where}: model_settings.revision must be a 40-hex commit, "
                f"got {ms['revision']!r}"
            )
        for key in ("model_file", "bin_config_file"):
            if ms[key] in ("", ".", "..") or "/" in ms[key] or "\\" in ms[key]:
                raise ValueError(
                    f"{where}: model_settings.{key} must be a plain file name, "
                    f"got {ms[key]!r}"
                )
        if "model" in settings or "bin_config" in settings:
            raise ValueError(
                f"{where}: model and bin_config are set by the wrapper from "
                "model_settings; remove them"
            )
        from huggingface_hub import hf_hub_download
        from huggingface_hub.errors import RemoteEntryNotFoundError

        paths = {}
        for key, arg in (("model_file", "model"), ("bin_config_file", "bin_config")):
            try:
                paths[arg] = hf_hub_download(
                    ms["model"], ms[key], revision=ms["revision"]
                )
            except RemoteEntryNotFoundError as e:
                # The repo and commit exist and the file is not in them: a
                # typo in the pipeline, not the network.
                raise ValueError(
                    f"{where}: {ms[key]} is not in {ms['model']} at {ms['revision']}"
                ) from e
        rest = {k: v for k, v in settings.items() if k != "model_settings"}
        step["settings"] = rest | paths
    return found


def build_pipeline(pipeline_path: str):
    """The pipeline htrflow builds from the YAML, as both callers need it: the
    driver, which then appends the Export steps, and warm-up, where the
    construction IS the model download. One place translates htrflow's
    config mistakes."""
    # htrflow ships in the runtime base image, not in this workspace's lock,
    # so it is unresolvable to the type checker by design.
    from htrflow.pipeline.pipeline import Pipeline  # ty: ignore[unresolved-import]

    # Validate the pipeline file up front: missing/unreadable/malformed YAML
    # is a config mistake — surface it as ValueError so main.py classifies it
    # PERMANENT (exit 13). from_config itself also instantiates models (HF
    # downloads), so an OSError raised *there* may be a flaky network and
    # must propagate untouched (TRANSIENT, exit 1).
    try:
        with open(pipeline_path) as f:
            config = yaml.safe_load(f)
    except (yaml.YAMLError, OSError) as e:
        raise ValueError(f"bad pipeline config: {e}") from e
    if asks_json := _check_steps(config):
        # The request is the wrapper's to answer (load_pipeline appends the
        # Export, to its own directory): the step has no dest, so htrflow
        # could not build it, and the warm-up needs no Export at all.
        config["steps"] = config["steps"][:-1]
    if _resolve_quality_models(config) or asks_json:
        # htrflow builds from a file, so the rewritten pipeline goes to one
        # beside the outputs (the workdir, or the warm-up's TMPDIR) for the
        # length of the construction.
        with tempfile.TemporaryDirectory() as tmp:
            resolved = Path(tmp) / "pipeline.yaml"
            resolved.write_text(yaml.safe_dump(config, sort_keys=False))
            return _construct(Pipeline, resolved)
    return _construct(Pipeline, pipeline_path)


def _construct(Pipeline, pipeline_path):
    """``Pipeline.from_config``, torn down and translated when it fails."""
    built: list = []
    try:
        with _tracked_steps(built):
            return Pipeline.from_config(str(pipeline_path))
    except BaseException as e:
        # W1 (2026-09-14, audit): a construction that raises part-way has
        # already built every step before the failing one, and each Inference
        # among them started a daemon thread bound to itself -- so nothing
        # collects them and their weights sit on the GPU for the life of the
        # process. A rebuild that keeps failing (main.py) would repeat that
        # per page until the GPU is out of memory, so the partial pipeline is
        # torn down here, where it is still reachable.
        release_steps(built)
        # htrflow: KeyError from STEPS[name] for an unknown step,
        # NotImplementedError from get_model_by_name for an unknown model
        # class, and TypeError from a step or model constructor, which htrflow
        # hands the YAML's `settings:` as keyword arguments (W2). Config
        # mistakes -> PERMANENT, like malformed YAML above.
        if isinstance(e, (KeyError, NotImplementedError, TypeError)):
            raise ValueError(f"bad pipeline config: unknown step or model: {e}") from e
        raise


def load_pipeline(
    pipeline_path: str, out_dir: Path, formats: tuple[str, ...] = EXPECTED_FORMATS
):
    """The pipeline with an Export step for each of the run's ``formats``
    (``Config.page_formats``) after the file's own steps."""
    from htrflow.pipeline.steps import Export  # ty: ignore[unresolved-import]

    pipeline = build_pipeline(pipeline_path)  # refuses other Export steps (3098)
    try:
        # appended the way htrflow's own CLI adds its --output Export: the
        # pinned Pipeline.__init__ only stores the list, so there is nothing
        # a rebuild would wire
        pipeline.steps.extend(Export(str(out_dir / fmt), fmt) for fmt in formats)
    except BaseException:
        release_pipeline(pipeline)  # W1: the same leak, one construction later
        raise
    return pipeline


def release_documents() -> None:
    """Empty htrflow's ``progress`` registries: module-global dicts keyed by
    ``Document``, filled by Pipeline.run and Export and popped by nothing
    (the rich progress singleton keeps a task per entry too). htrflow's CLI
    runs one process per volume and never notices; the wrapper runs one
    long-lived Pipeline over a whole volume, so every page's Region tree
    would stay reachable until the process exits (~0.5 GB at 10 000 pages,
    audit X2).

    Emptying them wholesale is right here and only here: this process has one
    caller of htrflow and one page in flight at a time, so when a page is done
    nothing in them is still wanted -- and naming the Document objects instead
    would miss the ones we never see, since every ProcessImages-type step
    returns a new one. Best-effort throughout: an htrflow without those
    registries, or a task the singleton has already dropped, must not cost a
    page. A helper thread still parked in a dead pipeline's ``run`` (B88) may
    call ``progress.update`` for a document popped here; that is benign --
    htrflow re-registers a document it does not find."""
    try:
        from htrflow import progress  # ty: ignore[unresolved-import]
    except Exception:
        return
    tasks = getattr(progress, "_tasks", {})
    for document in list(tasks):
        try:
            progress._progress.remove_task(tasks.pop(document))
        except Exception:  # one page's bookkeeping must not cost the next one's
            log.debug("progress task for %s not removed", document, exc_info=True)
    for name in ("_exports", "_steps"):
        try:
            getattr(progress, name, {}).clear()
        except Exception:
            log.debug("htrflow progress.%s not cleared", name, exc_info=True)


class PipelineDead(RuntimeError):
    """An htrflow step's worker thread is gone, so this pipeline can never
    finish another page. A page failure, not a volume failure: main rebuilds
    the pipeline and the run goes on (docs: failure-handling)."""


#: How often the guard looks at the step threads while a page is running.
#: A page takes ~13 s, so a second costs nothing and bounds the stall.
THREAD_POLL_SECONDS = 1.0

#: Threads of work this process gave up on (W-8, audit 0923): a released
#: step's workers, and the helper of a page that stopped making progress.
#: Stopped ones end at once; what ``leaked_threads`` still finds alive is
#: stuck -- and a step whose threads could not be found at all stays here as
#: an ``_Unstoppable`` (review M-5).
_ABANDONED: list = []


class _Stop:
    """Put where a released step's worker threads look for work: it raises
    SystemExit wherever one touches it -- the one exception a thread ends on
    without a traceback. htrflow's loops (``Inference._process``,
    ``BatchedQueue._process``) have no way out of their own."""

    def get(self, *args, **kwargs):
        raise SystemExit

    def put(self, *args, **kwargs):
        raise SystemExit

    def __iter__(self):
        raise SystemExit


class _Unstoppable:
    """A released step whose worker threads this wrapper could not find:
    counted as leaked for good, since nothing can say they ended."""

    def join(self, timeout: float | None = None) -> None:
        pass

    def is_alive(self) -> bool:
        return True


def _worker_threads(step) -> list | None:
    """The worker threads of htrflow's Inference ``step``, in either of the
    two shapes of its ``BatchedQueue`` this wrapper knows, or None when the
    step is neither:

    * htrflow 0.2.6 as AI-Riksarkivet/htrflow has it: the queue runs a
      thread of its own (``_queue._thread``) that polls ``_queue._in`` and
      puts whole batches on ``_queue._out``, where the step's thread
      (``_thread``) waits for them -- two threads;
    * the quality-prediction fork's rewrite: the queue is a bare
      ``_queue._queue`` and the step's thread collects its batches from it
      itself, polling with a timeout -- one thread.
    """
    queue = getattr(step, "_queue", None)
    thread = getattr(step, "_thread", None)
    if queue is None or not isinstance(thread, threading.Thread):
        return None
    queue_thread = getattr(queue, "_thread", None)
    if isinstance(queue_thread, threading.Thread):
        if hasattr(queue, "_in") and hasattr(queue, "_out"):
            return [thread, queue_thread]
        return None
    if queue_thread is None and hasattr(queue, "_queue"):
        return [thread]
    return None


def _stop_threads(step) -> None:
    """End a released step's worker threads. In the two-thread shape: the
    BatchedQueue's next poll of ``_in`` (within its patience) and the step's
    thread, woken by a batch that is the stop itself. In the one-thread
    shape: the step's next poll of ``_queue._queue`` (within its timeout).
    Only htrflow's Inference holds a model, and only it runs threads; one in
    neither shape -- an htrflow that renamed them -- is not quietly skipped
    (review M-5): it is logged at ERROR and counted as leaked."""
    if not hasattr(step, "model"):
        return
    threads = _worker_threads(step)
    if threads is None:
        log.error(
            "cannot stop the worker threads of htrflow's %s: it is not an "
            "Inference shape this wrapper knows (_thread with _queue._thread, "
            "_queue._in and _queue._out, or _thread with _queue._queue); "
            "counted as leaked",
            step,
        )
        _ABANDONED.append(_Unstoppable())
        return
    _ABANDONED.extend(threads)
    queue = step._queue
    if len(threads) == 2:
        queue._in = _Stop()
        queue._out.put(_Stop())
    else:
        queue._queue = _Stop()


def leaked_threads(grace: float = 1.0) -> int:
    """How many abandoned threads are still running after ``grace`` seconds:
    each is stuck inside htrflow, holding whatever it holds on the GPU."""
    deadline = time.monotonic() + grace
    for thread in _ABANDONED:
        thread.join(max(0.0, deadline - time.monotonic()))
    _ABANDONED[:] = [t for t in _ABANDONED if t.is_alive()]
    return len(_ABANDONED)


class _DeadStep:
    """What a dead pipeline's steps are replaced with (review I-3). htrflow's
    Pipeline.run takes each step off the live list and first hands it to
    ``progress.step``, which calls ``str()`` on it -- so raising there stops
    a late helper before it touches htrflow's progress registry, let alone
    writes an Export's file for a page already failed and cleaned up."""

    def __str__(self) -> str:
        raise SystemExit

    def run(self, document):
        raise SystemExit


def _bury(pipeline) -> list:
    """Mark ``pipeline`` dead, once, and return the steps it had. Done where
    the page is given up on, before the error is raised, so no step can
    start in between; ``release_pipeline`` then frees the real ones."""
    steps = getattr(pipeline, "_htrflow_batch_buried", None)
    if steps is None:
        steps = list(getattr(pipeline, "steps", ()))
        try:
            pipeline.steps[:] = [_DeadStep() for _ in steps]
            pipeline._htrflow_batch_buried = steps
        except Exception:  # not a list we can reach: release_pipeline still frees it
            log.debug("pipeline steps not replaced with dead ones", exc_info=True)
    return steps


def _progress_mark(pipeline) -> tuple:
    """What moves while htrflow works on a page (review I-2), read without
    touching it: the steps Pipeline.run has recorded in htrflow's progress
    registry, and each Inference step's queue -- its worker takes the next
    batch (off ``_out``, or off ``_queue`` in the one-thread shape) only once
    the model has finished the last one."""
    try:
        from htrflow import progress  # ty: ignore[unresolved-import]

        recorded = sum(len(v) for v in list(progress._steps.values()))
    except Exception:
        recorded = -1
    queued = []
    for step in list(getattr(pipeline, "steps", ())):
        queue = getattr(step, "_queue", None)
        if queue is None:
            continue
        sizes = []
        for name in ("_in", "_out", "_queue"):
            inner = getattr(queue, name, None)
            if inner is None:
                continue
            try:
                sizes.append(inner.qsize())
            except Exception:  # a snapshot for diagnostics: never raise from it
                log.debug("%s.%s has no size to read", type(queue).__name__, name)
        queued.append(tuple(sizes))
    return recorded, tuple(queued)


def _dead_step(pipeline):
    """The first step whose worker thread has died, if any.

    An Inference step runs its own ``_process`` thread and, in htrflow's
    two-thread shape, the ``BatchedQueue``'s, which collects single puts
    into batches (batched_queue.py; ``_worker_threads``). Any one dying
    hangs the run the same way -- a future nobody will ever complete -- so
    every one there is is watched. Every other kind of step has none, and a
    step without them is never dead.
    """
    for step in getattr(pipeline, "steps", ()):
        queue = getattr(step, "_queue", None)
        for thread in (getattr(step, "_thread", None), getattr(queue, "_thread", None)):
            if thread is not None and not thread.is_alive():
                return step
    return None


def _dead(step, stem: str) -> PipelineDead:
    """One sentence naming the step and the model it was running: htrflow
    keeps the model id in the step's StepMetadata.settings."""
    settings = getattr(getattr(step, "metadata", None), "settings", None) or {}
    model = settings.get("model") or settings.get("model_class") or "unknown"
    return PipelineDead(
        f"page {stem}: htrflow's {step} (model {model}) worker thread died; "
        "the page is marked failed and the pipeline is rebuilt"
    )


def release_pipeline(pipeline) -> None:
    """Drop a dead pipeline's model weights, before its replacement loads its
    own onto the same GPU.

    Dropping the pipeline reference frees nothing: the helper thread parked
    in ``run`` holds the step (its frame does), and the step holds the model
    -- so a recurring model bug would load one more full set of weights per
    rebuild until the GPU is out of memory. Nothing will ever run this step
    again, so the models go now and the parked thread keeps only itself and
    that page's Document.
    """
    release_steps(_bury(pipeline))


def release_steps(steps) -> None:
    """The same for a bare list of steps: what a pipeline that never finished
    being constructed leaves behind (W1). Their worker threads are stopped
    first (W-8), so none picks up a batch after its model has gone."""
    for step in steps:
        _stop_threads(step)
        try:
            step.model = None
        except Exception:  # freeing the GPU must never replace the page's own error
            log.debug("%s kept its model", type(step).__name__, exc_info=True)
    gc.collect()  # the step frees the model only once nothing refers to it
    try:
        import torch  # ty: ignore[unresolved-import]
    except Exception:  # no torch, or one whose CUDA libraries will not load
        return  # nothing cached to give back
    try:
        torch.cuda.empty_cache()  # give the freed blocks back to the driver
    except Exception:  # never replaces the page's own error either
        log.debug("torch.cuda.empty_cache failed", exc_info=True)


def _run_guarded(pipeline, document, stem: str, seconds: float):
    """``pipeline.run`` with a watch on the steps' worker threads; returns
    the tree the run ended with -- the one its Exports wrote, which after an
    image step (htrflow's ``ProcessImages``) is not the one handed in.

    An Inference step hands its batch to a daemon thread and waits on a
    Future (htrflow steps.py). An exception in that thread -- 2026-09-08: a
    YOLO detection without a polygon -- kills the thread, and ``run`` then
    waits forever for a future nobody will complete: the pod stood still
    with its GPU reserved until the 6 h deadline and was retried onto the
    same page three times. So the run goes into a helper thread and the
    liveness check runs before it starts and every second while it waits.
    There is no check afterwards: a worker thread dies before it can
    complete the batch's futures, so a run that HAS returned got its results
    -- failing that page would throw away complete outputs, and the next
    page's check before the run catches the dead pipeline anyway.

    The helper is a daemon and is never joined: when a run IS stuck it stays
    parked on the dead queue for the life of the process, holding that one
    page's document. Nothing waits on it.

    A run whose threads are all alive can hang too -- a model call that
    never returns. One that makes no progress (``_progress_mark``) for
    ``seconds`` is treated as dead (W-8, audit 0923): the page fails and the
    pipeline is rebuilt, instead of the GPU being held until
    activeDeadlineSeconds and every retry hanging the same way. It is a
    no-progress window, not a total (review I-2): a broadsheet page of
    thousands of lines takes many minutes and moves all the while. Its
    helper, still inside htrflow, is counted by ``leaked_threads``, and the
    pipeline is buried so the helper can start no further step.
    """

    failure: list[BaseException] = []
    result: list = []
    done = threading.Event()

    def check() -> None:
        step = _dead_step(pipeline)
        # W17: a thread that dies in the same tick the run completes must not
        # fail a page that is finished -- its outputs are written, and the
        # failure path below deletes them, so the page would be redone on the
        # retry for nothing. The dead pipeline is caught by the next page's
        # check before its run, which is the same guarantee as the one this
        # function's docstring makes for a run that has already returned.
        if step is not None and not done.is_set():
            _bury(pipeline)
            raise _dead(step, stem)

    check()  # never enqueue onto a dead queue: that is what blocks forever

    def run() -> None:
        try:
            result.append(pipeline.run(document))
        except BaseException as e:  # re-raised below, in the page's own thread
            failure.append(e)
        finally:
            done.set()

    helper = threading.Thread(target=run, name=f"htrflow-page-{stem}", daemon=True)
    helper.start()
    mark, quiet_since = _progress_mark(pipeline), time.monotonic()
    while not done.wait(THREAD_POLL_SECONDS):
        check()
        now = _progress_mark(pipeline)
        if now != mark:
            mark, quiet_since = now, time.monotonic()
        elif time.monotonic() - quiet_since > seconds and not done.is_set():
            _ABANDONED.append(helper)
            _bury(pipeline)
            raise PipelineDead(
                f"page {stem}: htrflow made no progress for {seconds:g} s; "
                "the page is marked failed and the pipeline is rebuilt"
            )
    if failure:
        raise failure[0]
    return result[0] if result and result[0] is not None else document


def _outputs(
    out_dir: Path, stem: str, formats: tuple[str, ...] = tuple(EXTENSION)
) -> dict[str, Path]:
    """The files this page's Export steps actually wrote, by format, in the
    order of ``formats`` (every format there is, when not said)."""
    found: dict[str, Path] = {}
    for fmt in formats:
        matches = (
            sorted((out_dir / fmt).glob(f"**/{stem}*{EXTENSION[fmt]}"))
            if (out_dir / fmt).exists()
            else []
        )
        if matches:
            found[fmt] = matches[0]
    return found


#: Default no-progress window of one page (env ``PAGE_TIMEOUT_SECONDS``).
PAGE_TIMEOUT_SECONDS = 600.0


def process_page(
    pipeline,
    image_path: Path,
    out_dir: Path,
    seconds: float = PAGE_TIMEOUT_SECONDS,
    formats: tuple[str, ...] = EXPECTED_FORMATS,
) -> dict[str, Path]:
    from htrflow.pipeline.steps import auto_import  # ty: ignore[unresolved-import]

    stem = image_path.stem
    try:
        tree = None
        for document in auto_import([str(image_path)]):
            tree = _run_guarded(pipeline, document, stem, seconds)
        files = _outputs(out_dir, stem, formats)
        missing = [fmt for fmt in formats if fmt not in files]
        if missing:
            # W2: a half-written page must fail here, not be uploaded with one
            # format and later counted as done.
            raise RuntimeError(f"page {stem}: no {', '.join(missing)} output written")
        # Before the upload, while the tree is still here: a page exported
        # without the text htrflow recognized must not publish as done.
        # The XML, that is: the templates leave text out, where the JSON is
        # the tree itself.
        xml = {fmt: path for fmt, path in files.items() if fmt in EXPECTED_FORMATS}
        check_export(tree, xml, stem)
        return files
    except BaseException:
        # X2: consume's rolling delete reaches only the files we RETURN, so a
        # page that fails after one Export landed must take that file with it
        # -- the memory-backed workdir would keep it for the whole volume.
        try:  # the cleanup must never replace the exception being raised
            for path in _outputs(out_dir, stem).values():
                discard(path)
        except OSError:
            pass
        raise
    finally:
        # A failed page registered documents too, so this belongs on every
        # path out, not only the successful one.
        release_documents()


def htrflow_version() -> str:
    try:
        from importlib.metadata import version

        return version("htrflow")
    except Exception:
        return "unknown"
