"""S3 result store: deterministic keys, explicit content types (docs: wrapper)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import urllib3
from botocore.config import Config as BotoConfig

from . import safexml
from .config import Config
from .formats import EXTENSION, JSON
from .quality import parse_alto_quality
from .stream import MalformedOutput
from .viewer import parse_alto_dims

log = logging.getLogger("htrflow_batch")

#: How each format is served. A run's formats, in upload order with ALTO
#: last, are ``Config.page_formats`` (formats.py).
_CONTENT_TYPE = {".xml": "application/xml", ".json": "application/json"}

#: The user-metadata key every page output carries the digest of the source
#: image it was made from under (``iiif.source_digest``, 3096). S3 hands it
#: back lower-cased, as ``x-amz-meta-source-digest``.
SOURCE_META = "source-digest"

#: HEADs in flight at once when resume reads those digests back: one per done
#: page, so a sequential pass over a few thousand pages would be the slowest
#: part of a retry.
HEAD_CONCURRENCY = 16

#: Where a page refused as malformed keeps its files, as they came out
#: (``failed/<format>/<page>.xml``, ``.json`` for JSON): beside the results,
#: under the same login, but never under ``alto/`` or ``page/``, so nothing
#: that reads results -- resume, verify, the viewer manifest -- ever sees one.
QUARANTINE = "failed"

#: The most keys one DeleteObjects call takes (the S3 API's own limit).
DELETE_BATCH = 1000

#: The viewer manifest's Content-Type: JSON-LD, profiled by its context.
IIIF_JSON = (
    'application/ld+json;profile="http://iiif.io/api/presentation/3/context.json"'
)


def _content_md5(params, **_) -> None:
    """DeleteObjects as the S3 API first defined it: a Content-MD5 and no
    other checksum (audit 0923 W-10, review M-1). botocore resolves a CRC32
    for it -- ``x-amz-checksum-crc32`` and ``x-amz-sdk-checksum-algorithm``
    -- which stores that predate flexible checksums refuse. ``before-call``
    comes between that resolution and applying it, so the resolved CRC32 is
    withdrawn here and the MD5 set in its place."""
    checksum = params["context"].get("checksum", {})
    checksum.pop("request_algorithm", None)
    checksum.pop("request_algorithm_header", None)
    digest = hashlib.md5(params["body"], usedforsecurity=False).digest()
    params["headers"]["Content-MD5"] = base64.b64encode(digest).decode()


def _s3_client(cfg: Config, **settings):
    """An S3 client that sends a checksum only where an operation requires
    one (W-10): botocore's default streams every PutObject `aws-chunked` with
    a CRC32 trailer, which HCP and older MinIO or Ceph refuse.

    ``S3_VERIFY_TLS=false`` skips the certificate check for this endpoint
    only. urllib3 would warn on every request; main logs it once instead."""
    if not cfg.s3_verify_tls:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    client = boto3.client(
        "s3",
        endpoint_url=cfg.s3_endpoint or None,
        verify=None if cfg.s3_verify_tls else False,
        config=BotoConfig(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            **settings,
        ),
    )
    client.meta.events.register("before-call.s3.DeleteObjects", _content_md5)
    return client


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode()


class ResultStore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.bucket = cfg.s3_bucket
        self.prefix = cfg.volume_prefix
        #: What each page of this run publishes, in upload order.
        self.formats: tuple[str, ...] = cfg.page_formats
        #: Page dimensions taken off the ALTO upload_page parses anyway, for
        #: publish's viewer manifest: the local file is deleted as soon as the
        #: page is uploaded (X2), and reading each one back would be one
        #: sequential S3 GET of a full ALTO body per page.
        self.page_dims: dict[str, tuple[int, int]] = {}
        #: Pages whose own ALTO carries no usable WIDTH/HEIGHT. Counted, not
        #: forgotten (W11): progress.py skips the interim viewer manifest
        #: while the dimensions in hand cover fewer pages than the run has
        #: finished -- a rule for a RESUMED page, whose dimensions are in the
        #: bucket and not here. One page that simply has none looked the same
        #: and switched the live viewer off for the rest of the volume.
        self.dimless_pages: set[str] = set()
        #: Each page's predicted quality, off the same parse (quality.py);
        #: a page with no score is simply absent.
        self.page_quality: dict[str, float] = {}
        # W6: default boto timeouts (60 s connect/read, legacy retries) let an
        # S3 outage pin every PUT for minutes and the run for hours. Bounded
        # here; stream.consume aborts after N consecutive upload failures.
        # 10 s to connect is an endpoint that is not there; 60 s without a
        # byte is a stalled one (a page's files are a few MB). `max_attempts`
        # counts RETRIES: three, after the first try, rides out a throttle.
        self.client = _s3_client(
            cfg,
            connect_timeout=10,
            read_timeout=60,
            retries={"max_attempts": 3, "mode": "standard"},
            # The image cache shares this client with every download thread
            # and the uploader: past botocore's 10, urllib3 warns in the log.
            max_pool_connections=max(10, cfg.download_concurrency + 4),
        )
        # Run-log uploads are best-effort and periodic: a dead S3 must not
        # pin a shipping thread (or the final upload at exit) for the default
        # minutes of connect/read timeouts times legacy retries. Two attempts
        # in all -- `max_attempts` would count retries, and 2 was three (W-7)
        # -- so one upload is ~42 s at worst, and logship.FINAL_SHIP_SECONDS
        # holds a periodic one in flight plus the final one.
        self._log_client = _s3_client(
            cfg,
            connect_timeout=5,
            read_timeout=15,
            retries={"total_max_attempts": 2, "mode": "standard"},
        )

    def _key(self, rel: str) -> str:
        return f"{self.prefix}/{rel}"

    def _put(
        self,
        key: str,
        body: bytes,
        content_type: str,
        client=None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        """The single put_object call: every write below goes through here, so
        bucket, explicit content type and client choice are stated once."""
        (client or self.client).put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType=content_type,
            **({"Metadata": metadata} if metadata else {}),
        )

    def _list_stems(self, fmt: str, under: str = "") -> set[str]:
        """The pages with a ``fmt`` file, among the results or ``under``
        another folder of the volume (``failed``)."""
        names: set[str] = set()
        paginator = self.client.get_paginator("list_objects_v2")
        prefix = self._key(f"{under}/{fmt}/" if under else f"{fmt}/")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                stem = obj["Key"].rsplit("/", 1)[-1]
                if stem.endswith(EXTENSION[fmt]):
                    names.add(stem.removesuffix(EXTENSION[fmt]))
        return names

    def stored_pages(self) -> dict[str, set[str]]:
        """The page names each format has an object for."""
        return {fmt: self._list_stems(fmt) for fmt in self.formats}

    def done_pages(self) -> set[str]:
        """Pages with EVERY format present (W2): a page whose PAGE XML never
        landed is not done, whatever its ALTO says."""
        return set.intersection(*self.stored_pages().values())

    # fresh listing after the run — the D8 verify gate reads this
    uploaded_pages = done_pages

    def upload_page(
        self, name: str, files: dict[str, Path], source: str | None = None
    ) -> None:
        """Every output of one page, each stamped with ``source`` -- the
        digest of the image it was made from, which a later resume compares
        (3096)."""
        missing = [fmt for fmt in self.formats if fmt not in files]
        if missing:
            raise ValueError(f"page {name}: missing {', '.join(missing)} output")
        # W3: parse before the first PUT. An unparseable file that reached S3
        # would fail publish once and then count as done on the retry.
        bodies: dict[str, bytes] = {}
        roots: dict[str, ET.Element] = {}
        for fmt in self.formats:
            data = files[fmt].read_bytes()
            try:
                if fmt == JSON:
                    json.loads(data)
                else:
                    roots[fmt] = safexml.fromstring(data)
            except ET.ParseError as e:
                raise MalformedOutput(
                    f"page {name}: {fmt} XML is not well-formed: {e}", files
                ) from e
            except ValueError as e:  # the JSON; a ParseError is no ValueError
                raise MalformedOutput(
                    f"page {name}: {fmt} is not well-formed: {e}", files
                ) from e
            bodies[fmt] = data
        metadata = {SOURCE_META: source} if source else None
        try:
            for fmt in self.formats:
                ext = EXTENSION[fmt]
                key = self._key(f"{fmt}/{name}{ext}")
                self._put(key, bodies[fmt], _CONTENT_TYPE[ext], metadata=metadata)
        except Exception:
            # W-1 (audit 0923): a PAGE without its ALTO is a page not done;
            # best-effort, since the store has just failed, and the next
            # attempt's resume clears whatever this leaves.
            try:
                self.delete_pages([name])
            except Exception:
                log.warning(
                    "page %s: partial upload not deleted; the resume clears it",
                    name,
                    exc_info=True,
                )
            raise
        try:
            self.page_dims[name] = parse_alto_dims(roots["alto"])
        except ValueError:
            # publish leaves a page with no dims out, it does not fail
            self.dimless_pages.add(name)
        if (score := parse_alto_quality(roots["alto"])) is not None:
            self.page_quality[name] = score

    def quarantine_page(self, name: str, files: dict[str, Path]) -> None:
        """Keep a refused page's files under ``failed/`` for debugging, the
        page itself staying failed. As text: a malformed file served as XML
        shows the browser's parse error instead of the file."""
        for fmt, path in sorted(files.items()):
            key = self._key(f"{QUARANTINE}/{fmt}/{name}{EXTENSION.get(fmt, '.xml')}")
            self._put(key, path.read_bytes(), "text/plain; charset=utf-8")
            log.warning("page %s: kept its %s output at %s", name, fmt, key)

    def quarantined_pages(self) -> set[str]:
        """The pages with any file under ``failed/``."""
        return set().union(*(self._list_stems(fmt, QUARANTINE) for fmt in self.formats))

    def delete_quarantined(self, names) -> None:
        """Drop pages' kept files before they are processed again: ``failed/``
        holds what the LAST attempt at a page produced, so a page that now
        comes out right leaves nothing behind there."""
        self.delete(
            [
                f"{QUARANTINE}/{fmt}/{name}{EXTENSION[fmt]}"
                for name in sorted(names)
                for fmt in self.formats
            ]
        )

    def page_sources(self, names) -> dict[str, str | None]:
        """The source digest each page's ALTO -- the output that makes a page
        done -- was stamped with, or None for one an older wrapper wrote
        without it. HEADs, since a listing carries no user metadata."""
        names = sorted(names)

        def source(name: str) -> str | None:
            head = self.client.head_object(
                Bucket=self.bucket, Key=self._key(f"alto/{name}.xml")
            )
            return (head.get("Metadata") or {}).get(SOURCE_META)

        with ThreadPoolExecutor(max_workers=HEAD_CONCURRENCY) as pool:
            return dict(zip(names, pool.map(source, names)))

    def delete_pages(self, names) -> None:
        """Drop pages' stored outputs, before they are processed again (W3,
        2026-09-14 audit; 3096). The verify gate subtracts a LIVE listing of
        the bucket, so a page reprocessed and FAILED this run would be
        accounted for by the previous run's objects -- and publish would read
        that stale ALTO into iiif.json while manifest.json records the page
        as failed. A key that is not there is not an error."""
        self.delete(
            [
                f"{fmt}/{name}{EXTENSION[fmt]}"
                for name in sorted(names)
                for fmt in self.formats
            ]
        )

    def delete(self, rel_keys: list[str]) -> None:
        """Objects under the volume prefix, through DeleteObjects: it reports
        per key and treats a missing one as deleted, where a single-object
        DELETE of a missing key may answer 404 on some stores (review M-2)."""
        keys = [{"Key": self._key(rel)} for rel in rel_keys]
        for i in range(0, len(keys), DELETE_BATCH):
            response = self.client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": keys[i : i + DELETE_BATCH], "Quiet": True},
            )
            errors = response.get("Errors") or []
            if errors:
                # a stale object left standing is the very thing this prevents
                raise RuntimeError(
                    f"could not delete {len(errors)} stale object(s), "
                    f"first: {errors[0].get('Key')}: {errors[0].get('Message')}"
                )

    def put_json(self, rel_key: str, obj: dict) -> None:
        self._put(self._key(rel_key), _json_bytes(obj), "application/json")

    def put_viewer_manifest(self, obj: dict) -> None:
        """``iiif.json`` as Presentation 3 (6.3) says a manifest is served."""
        self._put(self._key("iiif.json"), _json_bytes(obj), IIIF_JSON)

    def put_progress(self, body: dict) -> None:
        """``progress.json`` beside the results (docs: s3-layout): a few
        hundred bytes, rewritten after every page. It goes through the run
        log's short-timeout client, not the results one — a status write must
        never pin the page loop for the minutes a result PUT is allowed to
        spend retrying."""
        self._put(
            self._key("progress.json"),
            _json_bytes(body),
            "application/json",
            self._log_client,
        )

    def put_text(self, rel_key: str, text: str, content_type: str) -> None:
        self._put(self._key(rel_key), text.encode(), content_type)

    def run_log_key(self) -> str:
        """Where the run log goes: ``<S3_PREFIX>/status/logs/<pipeline>/
        <volume>.txt``, outside ``volume_prefix`` but under the namespace
        like every other key -- the results proxy serves nothing else."""
        return self.cfg.root_key(
            f"status/logs/{self.cfg.pipeline_id}/{self.cfg.volume_ref}.txt"
        )

    def put_run_log(self, text: str) -> None:
        self._put(
            self.run_log_key(),
            text.encode("utf-8", errors="replace"),
            "text/plain; charset=utf-8",
            self._log_client,
        )

    def get_bytes(self, rel_key: str) -> bytes:
        obj = self.client.get_object(Bucket=self.bucket, Key=self._key(rel_key))
        return obj["Body"].read()

    def get_json_or_none(self, rel_key: str) -> dict | None:
        """A JSON object under the volume prefix, or None when the key is
        missing or not a JSON object (a store/network error still raises)."""
        try:
            data = self.get_bytes(rel_key)
        except self.client.exceptions.NoSuchKey:
            return None
        try:
            obj = json.loads(data)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None
