"""Which files a page publishes (docs: wrapper, s3-layout).

ALTO and PAGE XML always: the wrapper appends those Export steps to every
pipeline itself. htrflow's JSON as well for a pipeline that asks for it, by
ending with an Export step for it -- the one Export step a pipeline file may
carry (the converter's ``models._export_problem`` is the same rule on its
side). The JSON is the page's tree as htrflow holds it, so it keeps what the
XML templates have no place for.
"""

from __future__ import annotations

import yaml

#: What every page publishes, in upload order. ALTO is what the viewer
#: manifest and every reader key on, so it lands LAST: a crash between PUTs
#: can leave other files without their ALTO (harmless, reprocessed), never
#: the reverse.
XML_FORMATS = ("page", "alto")

#: The format a pipeline may ask for on top.
JSON = "json"

#: Every format's file extension; a page's file is ``<format>/<page><ext>``.
EXTENSION = {"page": ".xml", "alto": ".xml", JSON: ".json"}

_REFUSED = "pipeline YAML must not contain Export steps but a last one for JSON"


def json_export(config: object) -> bool:
    """Whether a parsed pipeline YAML asks for JSON; ``ValueError`` for an
    Export step that is anything but that request. htrflow resolves a step,
    and a format, by its lower-cased name."""
    steps = config.get("steps") if isinstance(config, dict) else None
    steps = steps if isinstance(steps, list) else []
    asked = False
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict) or str(step.get("step", "")).lower() != "export":
            continue
        settings = step.get("settings")
        fmt = settings.get("format") if isinstance(settings, dict) else None
        if not isinstance(fmt, str) or fmt.lower() != JSON:
            raise ValueError(
                f"{_REFUSED}: step {i} is not for JSON — the wrapper appends "
                'the ALTO and PAGE XML exports, and writes JSON for "format: '
                'json" (docs: wrapper)'
            )
        extra = sorted(str(key) for key in settings if key != "format")
        if extra:
            raise ValueError(
                f"{_REFUSED} with no setting beside format: step {i} sets "
                f"{', '.join(extra)} — the wrapper decides where the JSON goes "
                "and how it is written (docs: wrapper)"
            )
        if i != len(steps):
            raise ValueError(
                f"{_REFUSED}: step {i} is not the last step — the JSON is of "
                "the finished page, like the ALTO and PAGE XML (docs: wrapper)"
            )
        asked = True
    return asked


def of_pipeline(pipeline_path: str) -> tuple[str, ...]:
    """The formats a run on this pipeline file publishes, in upload order.
    Never raises: a file that cannot be read, or that the rule above refuses,
    publishes the XML alone as far as this goes -- the load stage builds the
    pipeline from the same file and fails the run with the reason."""
    try:
        with open(pipeline_path) as f:
            asked = json_export(yaml.safe_load(f))
    except (OSError, ValueError, yaml.YAMLError):
        return XML_FORMATS
    return (JSON, *XML_FORMATS) if asked else XML_FORMATS
