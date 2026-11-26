"""Which files a page publishes (formats.py): ALTO and PAGE XML always, and
htrflow's JSON for a pipeline that ends with an Export step for it."""

from __future__ import annotations

import pytest

from htrflow_batch import formats

SEG = {"step": "Segmentation", "settings": {"model": "yolo"}}
JSON_EXPORT = {"step": "Export", "settings": {"format": "json"}}


def test_a_pipeline_with_no_export_step_asks_for_no_json():
    assert formats.json_export({"steps": [SEG]}) is False


@pytest.mark.parametrize("name,fmt", [("Export", "json"), ("export", "JSON")])
def test_a_last_export_step_for_json_asks_for_it(name, fmt):
    """htrflow lower-cases a step's name and its format."""
    export = {"step": name, "settings": {"format": fmt}}
    assert formats.json_export({"steps": [SEG, export]}) is True


@pytest.mark.parametrize(
    "steps,words",
    [
        ([SEG, {"step": "Export", "settings": {"format": "alto"}}], "format: json"),
        ([SEG, {"step": "Export"}], "format: json"),
        ([JSON_EXPORT, SEG], "last step"),
        ([SEG, JSON_EXPORT, JSON_EXPORT], "last step"),
        (
            [SEG, {"step": "Export", "settings": {"format": "json", "dest": "out"}}],
            "dest",
        ),
    ],
    ids=["alto", "no-format", "not-last", "twice", "dest"],
)
def test_any_other_export_step_is_a_config_mistake(steps, words):
    with pytest.raises(ValueError, match="must not contain Export steps") as refusal:
        formats.json_export({"steps": steps})
    assert words in str(refusal.value)


def test_a_pipeline_file_that_asks_for_json_publishes_it_before_the_xml(tmp_path):
    """Upload order, ALTO last: its presence is what makes a page done."""
    path = tmp_path / "pipeline.yaml"
    path.write_text(
        "steps:\n- step: Segmentation\n- step: Export\n  settings: {format: json}\n"
    )
    assert formats.of_pipeline(str(path)) == ("json", "page", "alto")


@pytest.mark.parametrize(
    "text",
    [
        "steps:\n- step: Segmentation\n",
        "steps: [",  # not YAML: the load stage says so, not this
        "steps:\n- step: Export\n  settings: {format: alto}\n",
        None,  # no file at all
    ],
    ids=["no-export", "malformed", "refused-export", "missing"],
)
def test_every_other_pipeline_file_publishes_the_xml_alone(tmp_path, text):
    path = tmp_path / "pipeline.yaml"
    if text is not None:
        path.write_text(text)
    assert formats.of_pipeline(str(path)) == ("page", "alto")
