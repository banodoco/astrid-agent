"""A10/C42: the cloud_tools skill's worked ``COMFY_DYNAMICCOMBO_V3`` example.

The example in ``astrid/packs/cloud_tools/docs/SKILL.md`` is read back and
executed offline against the pinned ComfyUI ``/object_info`` row for
``SaveVideo`` (VibeComfy 2.8.0's own dynamic-combo fixture, whose options match
the release's engine pin, ``packs/runpod/pins.json``: comfyui
``6bfaacc67c2103481e5f0c84d75257cd0581d86a``), through the same schema provider
the generation backend uses. Offline: no engine boot, no GPU, no network.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from vibecomfy.schema.validate import validate_api_against_schema

from astrid.core.generation.backends.comfy_schema import TargetSchemaProvider

ROOT = Path(__file__).resolve().parents[3]
SKILL = ROOT / "astrid/packs/cloud_tools/docs/SKILL.md"
FIXTURE = Path(__file__).parent / "fixtures/save_video_dynamic_combo_object_info.json"
SECTION = "## API-format prompts"
SERVER_URL = "http://127.0.0.1:8188"


def _provider() -> TargetSchemaProvider:
    return TargetSchemaProvider.from_object_info(json.loads(FIXTURE.read_text()), server_url=SERVER_URL)


def _issues(prompt: dict, provider: TargetSchemaProvider) -> list:
    return list(validate_api_against_schema(prompt, provider))


def _documented_examples() -> tuple[dict, dict]:
    """The section's worked example and its contrasting invalid shape, in that order."""
    text = SKILL.read_text(encoding="utf-8")
    assert SECTION in text, "the cloud_tools skill has no API-format prompt section"
    section = text.split(SECTION, 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"```json\n(.*?)```", section, re.S)
    assert len(blocks) == 2, f"expected a worked example and one invalid contrast, found {len(blocks)}"
    worked, invalid = (json.loads(block) for block in blocks)
    return worked, invalid


def _single_node(prompt: dict) -> tuple[str, dict]:
    assert len(prompt) == 1, prompt
    node = next(iter(prompt.values()))
    return node["class_type"], node["inputs"]


def test_documented_example_validates_and_the_nested_object_shape_is_refused():
    worked, invalid = _documented_examples()
    provider = _provider()

    assert _issues(worked, provider) == []

    refused = _issues(invalid, provider)
    class_type, inputs = _single_node(invalid)
    assert class_type == "SaveVideo"
    nested = inputs["format"]
    assert isinstance(nested, dict), "the contrast must be the nested-object shape"
    assert any(issue.code == "value_not_in_enum" and issue.detail.get("input") == "format"
               for issue in refused), refused


def test_documented_dotted_names_are_the_declared_children_of_the_chosen_option():
    worked = _documented_examples()[0]
    class_type, inputs = _single_node(worked)
    assert class_type == "SaveVideo"

    spec = _provider().get_schema(class_type).inputs["format"]
    assert inputs["format"] in spec.choices, "the value is the option key string"
    dotted = [name for name in inputs if name.startswith("format.")]
    assert dotted, "the example must show the dotted child names"
    assert set(dotted) <= set(spec.dynamic_fields[inputs["format"]])
    for name in inputs:
        assert name in spec.dynamic_fields[inputs["format"]] or name in (
            _provider().get_schema(class_type).inputs), name


def test_documented_auto_key_uses_the_same_shape_with_no_deeper_values():
    worked = _documented_examples()[0]
    class_type, inputs = _single_node(worked)
    spec = _provider().get_schema(class_type).inputs["format"]
    assert "auto" in spec.choices

    auto = {name: value for name, value in inputs.items() if not name.startswith("format.")}
    auto["format"] = "auto"
    assert _issues({next(iter(worked)): {"class_type": class_type, "inputs": auto}}, _provider()) == []
