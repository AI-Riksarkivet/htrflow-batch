import base64
import hashlib
from pathlib import Path

import pytest

from htrflow_batch.store import ResultStore
from htrflow_batch.stream import MalformedOutput


def _mk(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def test_done_pages_empty(cfg, s3):
    store = ResultStore(cfg)
    assert store.done_pages() == set()


def test_upload_page_and_listing(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    store.upload_page("0001", {"alto": alto, "page": page})
    assert store.done_pages() == {"0001"}
    obj = s3.get_object(Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/alto/0001.xml")
    assert obj["ContentType"] == "application/xml"
    assert obj["Body"].read() == b"<alto/>"


def test_the_viewer_manifest_is_json_ld_with_the_presentation_3_profile(cfg, s3):
    """Presentation 3 (6.3): a manifest SHOULD be served as application/ld+json
    with the context as its profile."""
    store = ResultStore(cfg)
    store.put_viewer_manifest({"type": "Manifest"})
    obj = s3.get_object(Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/iiif.json")
    assert obj["ContentType"] == (
        'application/ld+json;profile="http://iiif.io/api/presentation/3/context.json"'
    )


def test_put_json_content_type(cfg, s3):
    store = ResultStore(cfg)
    store.put_json("manifest.json", {"ok": True})
    obj = s3.get_object(Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/manifest.json")
    assert obj["ContentType"] == "application/json"


def test_put_text(cfg, s3):
    store = ResultStore(cfg)
    store.put_text("pipeline.yaml", "steps: []", "text/yaml")
    obj = s3.get_object(Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/pipeline.yaml")
    assert obj["ContentType"] == "text/yaml"


def test_get_bytes(cfg, s3):
    store = ResultStore(cfg)
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/alto/0001.xml", Body=b"<alto/>"
    )
    assert store.get_bytes("alto/0001.xml") == b"<alto/>"


def test_upload_page_puts_page_before_alto(cfg, s3, tmp_path, monkeypatch):
    """W2: ALTO is what done_pages()/the viewer key on, so it must land last —
    a crash between the two uploads then leaves no ALTO without its PAGE."""
    store = ResultStore(cfg)
    order = []
    real = store.client.put_object

    def spy(**kw):
        order.append(kw["Key"].split("/")[-2])
        return real(**kw)

    monkeypatch.setattr(store.client, "put_object", spy)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    store.upload_page("0001", {"alto": alto, "page": page})
    assert order == ["page", "alto"]


def test_an_alto_put_that_fails_takes_the_page_put_with_it(
    cfg, s3, tmp_path, monkeypatch
):
    """Audit 0923 W-1: the PAGE PUT landed, the ALTO PUT did not, and the
    orphan page/NNNN.xml stayed behind for a page the run then records as not
    done. The half pair goes, and the store's error is what the caller sees."""
    store = ResultStore(cfg)
    real = store.client.put_object

    def put(**kw):
        if kw["Key"].endswith("alto/0001.xml"):
            raise ConnectionError("SlowDown")
        return real(**kw)

    monkeypatch.setattr(store.client, "put_object", put)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    with pytest.raises(ConnectionError, match="SlowDown"):
        store.upload_page("0001", {"alto": alto, "page": page})
    assert store.stored_pages() == {"page": set(), "alto": set()}


def test_done_pages_requires_both_formats(cfg, s3):
    store = ResultStore(cfg)
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/alto/0001.xml", Body=b"<a/>"
    )
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/page/0002.xml", Body=b"<p/>"
    )
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/alto/0003.xml", Body=b"<a/>"
    )
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/page/0003.xml", Body=b"<p/>"
    )
    assert store.done_pages() == {"0003"}


def test_upload_page_refuses_missing_format(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    with pytest.raises(ValueError, match="page"):
        store.upload_page("0001", {"alto": alto})
    assert store.done_pages() == set()


def test_upload_page_rejects_malformed_xml_before_any_put(cfg, s3, tmp_path):
    """W3: an unparseable ALTO used to be uploaded, fail publish, and then be
    accepted as 'done' on the retry. Parse both files first; PUT nothing."""
    store = ResultStore(cfg)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto><Layout></alto>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    with pytest.raises(ValueError, match="not well-formed"):
        store.upload_page("0001", {"alto": alto, "page": page})
    assert s3.list_objects_v2(Bucket=cfg.s3_bucket).get("Contents", []) == []


def test_upload_page_rejects_malformed_page_xml(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts><Page></PcGts>")
    with pytest.raises(ValueError, match="page XML is not well-formed"):
        store.upload_page("0001", {"alto": alto, "page": page})


def test_upload_page_refuses_xml_with_a_dtd_before_any_put(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = _mk(
        tmp_path,
        "alto/0001.xml",
        '<!DOCTYPE alto [<!ENTITY x SYSTEM "file:///etc/passwd">]><alto>&x;</alto>',
    )
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    with pytest.raises(MalformedOutput, match="alto XML is not well-formed"):
        store.upload_page("0001", {"alto": alto, "page": page})
    assert s3.list_objects_v2(Bucket=cfg.s3_bucket).get("Contents", []) == []


def test_a_malformed_page_is_refused_with_its_files(cfg, s3, tmp_path):
    """The refusal carries the page's files, so the page loop can keep a
    copy aside for debugging before the workdir loses them."""
    store = ResultStore(cfg)
    files = {
        "alto": _mk(
            tmp_path, "alto/0001.xml", '<alto><String CONTENT="a & b"/></alto>'
        ),
        "page": _mk(tmp_path, "page/0001.xml", "<PcGts/>"),
    }
    with pytest.raises(MalformedOutput) as excinfo:
        store.upload_page("0001", files)
    assert isinstance(excinfo.value, ValueError)
    assert excinfo.value.files == files


def test_quarantine_keeps_a_refused_pages_files_beside_its_results(cfg, s3, tmp_path):
    """Under failed/, as text: never where a reader of results looks (alto/,
    page/, iiif.json), and readable in a browser through the results proxy,
    which would show a parse error for a malformed file served as XML."""
    store = ResultStore(cfg)
    bad = '<alto><String CONTENT="a & b"/></alto>'
    store.quarantine_page(
        "0001",
        {
            "alto": _mk(tmp_path, "alto/0001.xml", bad),
            "page": _mk(tmp_path, "page/0001.xml", "<PcGts/>"),
        },
    )
    prefix = "demo-v1/SE-RA-1234/failed"
    alto = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{prefix}/alto/0001.xml")
    page = s3.get_object(Bucket=cfg.s3_bucket, Key=f"{prefix}/page/0001.xml")
    assert alto["Body"].read() == bad.encode()
    assert page["Body"].read() == b"<PcGts/>"
    assert alto["ContentType"] == "text/plain; charset=utf-8"
    assert store.done_pages() == set()
    assert store.quarantined_pages() == {"0001"}


def test_quarantine_keeps_what_the_page_has(cfg, s3, tmp_path):
    """A page refused with one file (the ALTO stamp) keeps that one."""
    store = ResultStore(cfg)
    store.quarantine_page("0002", {"alto": _mk(tmp_path, "a/0002.xml", "<alto>")})
    assert store.quarantined_pages() == {"0002"}
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=cfg.s3_bucket)["Contents"]]
    assert keys == ["demo-v1/SE-RA-1234/failed/alto/0002.xml"]


def test_delete_quarantined_drops_both_formats(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    for name in ("0001", "0002"):
        store.quarantine_page(
            name,
            {
                "alto": _mk(tmp_path, f"alto/{name}.xml", "<alto>"),
                "page": _mk(tmp_path, f"page/{name}.xml", "<PcGts/>"),
            },
        )
    store.delete_quarantined({"0001"})
    assert store.quarantined_pages() == {"0002"}


def test_main_client_has_bounded_timeouts_and_retries(cfg, s3):
    """W6: default boto timeouts (60 s connect, legacy retries) turned an S3
    outage into a 6 h zombie; the result client must give up in minutes."""
    store = ResultStore(cfg)
    c = store.client.meta.config
    assert c.connect_timeout == 10
    assert c.read_timeout == 60
    # botocore normalises max_attempts=3 (retries) to 4 total attempts
    assert c.retries == {"mode": "standard", "total_max_attempts": 4}


@pytest.mark.parametrize("concurrency,pool", [(12, 16), (40, 44), (1, 10)])
def test_the_main_clients_pool_covers_the_download_threads_and_the_uploader(
    cfg, s3, concurrency, pool
):
    """With the image cache on, every download thread and the uploader share
    this client; botocore's default pool of 10 left urllib3's "Connection pool
    is full" warnings in the run log."""
    cfg = cfg.model_copy(update={"download_concurrency": concurrency})
    assert ResultStore(cfg).client.meta.config.max_pool_connections == pool


def test_the_clients_send_what_an_s3_compatible_store_accepts(cfg, s3, tmp_path):
    """Audit 0923 W-10: botocore's default flexible checksums send PutObject
    as `aws-chunked` with a CRC32 trailer and DeleteObjects with a CRC32 in
    place of the Content-MD5 the S3 API first required -- which several
    S3-compatible stores (HCP, older MinIO and Ceph) refuse. Checksums only
    where an operation requires one, and DeleteObjects carries Content-MD5."""
    store = ResultStore(cfg)
    for client in (store.client, store._log_client):
        c = client.meta.config
        assert c.request_checksum_calculation == "when_required"
        assert c.response_checksum_validation == "when_required"
    sent = {}

    def record(request, **_):
        op = "delete" if "delete" in request.url else "put"
        sent.setdefault(op, (dict(request.headers), request.body))

    store.client.meta.events.register("before-send", record)
    store._log_client.meta.events.register("before-send", record)
    store.upload_page(
        "0001",
        {
            "alto": _mk(tmp_path, "alto/0001.xml", "<alto/>"),
            "page": _mk(tmp_path, "page/0001.xml", "<PcGts/>"),
        },
    )
    store.delete_pages(["0001"])
    put, _ = sent["put"]
    assert "aws-chunked" not in str(put.get("Content-Encoding", b""))
    assert not any(k.lower().startswith("x-amz-trailer") for k in put)
    # Review M-1: Content-MD5 and nothing in its place or beside it -- a
    # store that refuses the CRC32 headers must not meet them either.
    delete, body = sent["delete"]
    body = body if isinstance(body, bytes) else body.read()
    md5 = base64.b64encode(hashlib.md5(body).digest())
    assert delete["Content-MD5"] in (md5, md5.decode())
    checksums = [
        k
        for k in delete
        if k.lower().startswith(("x-amz-checksum", "x-amz-sdk-checksum"))
    ]
    assert checksums == []
    assert store.done_pages() == set()


def test_the_log_client_makes_two_attempts_not_three(cfg, s3):
    """Audit 0923 W-7: `max_attempts` counts RETRIES, so the log client's
    `max_attempts: 2` was three attempts -- the SIGTERM budget assumed two."""
    c = ResultStore(cfg)._log_client.meta.config
    assert c.retries == {"mode": "standard", "total_max_attempts": 2}
    assert (c.connect_timeout, c.read_timeout) == (5, 15)


def test_deleting_a_missing_key_is_no_error_on_any_store(cfg, s3):
    """Review M-2: a single-object DELETE of a key that is not there answers
    204 on AWS, MinIO and Ceph, but a store that answers 404 made resume
    raise on every attempt after a SIGTERM before publish. DeleteObjects
    reports per key and treats a missing one as deleted, so every delete
    goes through it -- here against a store that 404s the single-object
    DELETE on the wire."""
    from botocore.awsrequest import AWSResponse

    class _Body:
        def __init__(self, data):
            self._data = data

        def stream(self, **_):
            yield self._data

        def read(self, *_):
            return self._data

    def missing(request, **_):
        body = b"<Error><Code>NoSuchKey</Code><Message>gone</Message></Error>"
        return AWSResponse(request.url, 404, {}, _Body(body))

    store = ResultStore(cfg)
    store.client.meta.events.register("before-send.s3.DeleteObject", missing)
    store.delete(["manifest.json"])
    store.delete(["iiif.json"])


def test_delete_removes_the_keys_it_is_given(cfg, s3):
    store = ResultStore(cfg)
    store.put_json("manifest.json", {})
    store.put_json("progress.json", {})
    store.delete(["manifest.json"])
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=cfg.s3_bucket)["Contents"]]
    assert keys == ["demo-v1/SE-RA-1234/progress.json"]


def test_get_json_or_none(cfg, s3):
    store = ResultStore(cfg)
    assert store.get_json_or_none("manifest.json") is None
    store.put_json("manifest.json", {"pages": 1})
    assert store.get_json_or_none("manifest.json") == {"pages": 1}
    store.put_text("manifest.json", "not json", "application/json")
    assert store.get_json_or_none("manifest.json") is None


def test_delete_pages_removes_both_formats(cfg, s3, tmp_path):
    """W3: a page about to be reprocessed must not leave the previous run's
    objects behind -- if this run then FAILS the page, the stale pair would
    make the verify gate count it as accounted for and publish would read the
    stale ALTO into iiif.json while manifest.json says the page failed."""
    store = ResultStore(cfg)
    for name in ("0001", "0002"):
        store.upload_page(
            name,
            {
                "alto": _mk(tmp_path, f"alto/{name}.xml", "<alto/>"),
                "page": _mk(tmp_path, f"page/{name}.xml", "<PcGts/>"),
            },
        )
    store.delete_pages({"0001"})
    assert store.done_pages() == {"0002"}
    assert store.stored_pages() == {"page": {"0002"}, "alto": {"0002"}}


def test_delete_pages_tolerates_a_page_that_is_not_there(cfg, s3):
    """Nothing to delete is the normal case on a first run."""
    ResultStore(cfg).delete_pages({"0007"})


def test_delete_pages_batches_to_the_api_limit(cfg, s3, monkeypatch):
    """RESUME=false clears a whole volume: one DeleteObjects call per 1000
    keys, not one DELETE per object."""
    store = ResultStore(cfg)
    batches: list[int] = []
    real = store.client.delete_objects

    def spy(**kw):
        batches.append(len(kw["Delete"]["Objects"]))
        return real(**kw)

    monkeypatch.setattr(store.client, "delete_objects", spy)
    store.delete_pages({f"{i:04d}" for i in range(1, 502)})
    assert batches == [1000, 2]


def test_delete_pages_fails_loudly_when_a_key_survives(cfg, s3, monkeypatch):
    store = ResultStore(cfg)
    monkeypatch.setattr(
        store.client,
        "delete_objects",
        lambda **kw: {"Errors": [{"Key": "k", "Message": "AccessDenied"}]},
    )
    with pytest.raises(RuntimeError, match="could not delete 1 stale"):
        store.delete_pages({"0001"})


def test_page_sources_reads_back_the_digest_each_alto_was_stamped_with(
    cfg, s3, tmp_path
):
    """3096: what resume compares a page's current source against."""
    store = ResultStore(cfg)
    store.upload_page(
        "0001",
        {
            "alto": _mk(tmp_path, "alto/0001.xml", "<alto/>"),
            "page": _mk(tmp_path, "page/0001.xml", "<PcGts/>"),
        },
        source="abc123",
    )
    # an older wrapper's page: no digest on it
    s3.put_object(
        Bucket=cfg.s3_bucket, Key="demo-v1/SE-RA-1234/alto/0002.xml", Body=b"<a/>"
    )
    assert store.page_sources({"0001", "0002"}) == {"0001": "abc123", "0002": None}


def test_upload_records_the_page_score_beside_its_size(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = tmp_path / "0001.alto.xml"
    alto.write_text(
        '<alto><Layout><Page WIDTH="10" HEIGHT="20" PC="0.5"/></Layout></alto>'
    )
    page = tmp_path / "0001.page.xml"
    page.write_text("<PcGts/>")
    store.upload_page("0001", {"alto": alto, "page": page})
    assert store.page_quality == {"0001": 0.5}
    assert store.page_dims == {"0001": (10, 20)}


def test_upload_of_an_unscored_page_records_no_score(cfg, s3, tmp_path):
    store = ResultStore(cfg)
    alto = tmp_path / "a.xml"
    alto.write_text(
        '<alto><Layout><Page WIDTH="10" HEIGHT="20" PC="x"/></Layout></alto>'
    )
    page = tmp_path / "p.xml"
    page.write_text("<PcGts/>")
    store.upload_page("0001", {"alto": alto, "page": page})
    assert store.page_quality == {}


def test_the_s3_clients_verify_tls_by_default(cfg, monkeypatch):
    seen = []
    real = __import__("boto3").client
    monkeypatch.setattr(
        "htrflow_batch.store.boto3.client",
        lambda *a, **kw: seen.append(kw.get("verify")) or real(*a, **kw),
    )
    ResultStore(cfg)
    assert seen and all(v is None for v in seen)


def test_s3_verify_tls_false_skips_the_check_on_every_s3_client(cfg, monkeypatch):
    """The results client and the run-log client both go to the same
    endpoint, so both skip the check; nothing else is affected (page images
    are fetched with httpx, not these clients)."""
    seen = []
    real = __import__("boto3").client
    monkeypatch.setattr(
        "htrflow_batch.store.boto3.client",
        lambda *a, **kw: seen.append(kw.get("verify")) or real(*a, **kw),
    )
    ResultStore(cfg.model_copy(update={"s3_verify_tls": False}))
    assert len(seen) == 2 and all(v is False for v in seen)


def test_a_cleanup_that_fails_too_is_logged_and_the_store_error_raised(
    cfg, s3, tmp_path, monkeypatch, caplog
):
    store = ResultStore(cfg)
    real = store.client.put_object

    def put(**kw):
        if kw["Key"].endswith("alto/0001.xml"):
            raise ConnectionError("SlowDown")
        return real(**kw)

    def delete(names):
        raise ConnectionError("still down")

    monkeypatch.setattr(store.client, "put_object", put)
    monkeypatch.setattr(store, "delete_pages", delete)
    alto = _mk(tmp_path, "alto/0001.xml", "<alto/>")
    page = _mk(tmp_path, "page/0001.xml", "<PcGts/>")
    with caplog.at_level("WARNING", logger="htrflow_batch"):
        with pytest.raises(ConnectionError, match="SlowDown"):
            store.upload_page("0001", {"alto": alto, "page": page})
    assert "page 0001: partial upload not deleted; the resume clears it" in caplog.text


def _json_page(tmp_path: Path, name: str = "0001", json: str = '{"label": "x"}'):
    return {
        "json": _mk(tmp_path, f"json/{name}.json", json),
        "page": _mk(tmp_path, f"page/{name}.xml", "<PcGts/>"),
        "alto": _mk(tmp_path, f"alto/{name}.xml", "<alto/>"),
    }


def _keys(s3, cfg) -> list[str]:
    listed = s3.list_objects_v2(Bucket=cfg.s3_bucket).get("Contents", [])
    return sorted(o["Key"].removeprefix("demo-v1/SE-RA-1234/") for o in listed)


def test_a_pages_json_is_stored_beside_its_xml_and_before_the_alto(
    json_cfg, s3, tmp_path, monkeypatch
):
    """ALTO still lands last: with it there, everything else is there."""
    store = ResultStore(json_cfg)
    order = []
    real = store.client.put_object

    def spy(**kw):
        order.append(kw["Key"].split("/")[-2])
        return real(**kw)

    monkeypatch.setattr(store.client, "put_object", spy)
    store.upload_page("0001", _json_page(tmp_path), "sha256:abc")

    assert order == ["json", "page", "alto"]
    obj = s3.get_object(
        Bucket=json_cfg.s3_bucket, Key="demo-v1/SE-RA-1234/json/0001.json"
    )
    assert obj["ContentType"] == "application/json"
    assert obj["Body"].read() == b'{"label": "x"}'
    assert obj["Metadata"] == {"source-digest": "sha256:abc"}
    assert store.done_pages() == {"0001"}


def test_a_run_that_asked_for_json_refuses_a_page_without_it(json_cfg, s3, tmp_path):
    store = ResultStore(json_cfg)
    files = _json_page(tmp_path)
    del files["json"]
    with pytest.raises(ValueError, match="page 0001: missing json output"):
        store.upload_page("0001", files)
    assert _keys(s3, json_cfg) == []


def test_json_that_does_not_parse_is_refused_before_any_put(json_cfg, s3, tmp_path):
    store = ResultStore(json_cfg)
    files = _json_page(tmp_path, json='{"label": ')
    with pytest.raises(MalformedOutput, match="page 0001: json is not well-formed"):
        store.upload_page("0001", files)
    assert _keys(s3, json_cfg) == []


def test_a_page_whose_json_is_gone_is_not_done(json_cfg, s3, tmp_path):
    store = ResultStore(json_cfg)
    store.upload_page("0001", _json_page(tmp_path))
    s3.delete_object(Bucket=json_cfg.s3_bucket, Key="demo-v1/SE-RA-1234/json/0001.json")
    assert store.done_pages() == set()
    assert store.stored_pages()["json"] == set()


def test_delete_pages_takes_the_json_with_the_xml(json_cfg, s3, tmp_path):
    store = ResultStore(json_cfg)
    for name in ("0001", "0002"):
        store.upload_page(name, _json_page(tmp_path, name))
    store.delete_pages({"0001"})
    assert _keys(s3, json_cfg) == ["alto/0002.xml", "json/0002.json", "page/0002.xml"]


def test_a_refused_pages_json_is_kept_under_its_own_name(json_cfg, s3, tmp_path):
    store = ResultStore(json_cfg)
    store.quarantine_page("0001", {"json": _mk(tmp_path, "json/0001.json", "{")})
    assert _keys(s3, json_cfg) == ["failed/json/0001.json"]
    assert store.quarantined_pages() == {"0001"}
    store.delete_quarantined({"0001"})
    assert _keys(s3, json_cfg) == []


def test_a_run_that_asked_for_no_json_stores_none(cfg, s3, tmp_path):
    """The file is not the run's to publish, whatever the page loop hands over."""
    store = ResultStore(cfg)
    store.upload_page("0001", _json_page(tmp_path))
    assert _keys(s3, cfg) == ["alto/0001.xml", "page/0001.xml"]
