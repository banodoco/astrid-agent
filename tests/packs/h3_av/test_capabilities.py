from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from astrid.packs.h3_av.shared.generation import LIMITS
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request

SCHEMA = json.loads((Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/schemas/request.v2.json").read_text())


def _request():
    return {"version": 2, "prompt": "A scene.", "duration": 5,
            "media": [{"asset": "image.png", "role": "reference", "modality": "image"}],
            "settings": {}}


def test_control_is_structural_but_unavailable():
    request = _request()
    request["media"][0]["role"] = "control"
    jsonschema.validate(request, SCHEMA)
    assert LIMITS["control"]["status"] == "unavailable"
    with pytest.raises(H3RequestError, match=r"media\[0\]\.role control is unavailable"):
        normalize_request(request)


def test_adapter_phase_is_structural_but_unavailable():
    request = _request()
    request["settings"]["adapter"] = {"id": LIMITS["LoRA"]["adapters"][0], "phase": "late"}
    jsonschema.validate(request, SCHEMA)
    assert LIMITS["LoRA"]["shared_fields"]["phase"]["status"] == "compiles"
    with pytest.raises(H3RequestError, match=r"settings\.adapter\.phase is unavailable"):
        normalize_request(request)


def test_unknown_adapter_is_structural_but_rejected_by_table():
    request = _request()
    request["settings"]["adapter"] = {"id": "unknown"}
    jsonschema.validate(request, SCHEMA)
    assert "unknown" not in LIMITS["LoRA"]["adapters"]
    with pytest.raises(H3RequestError, match=r"settings\.adapter\.id"):
        normalize_request(request)


def test_description_projects_table_with_worker_pins():
    from astrid.packs.h3_av.shared.engine_facts import facts
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    description = describe_capabilities()
    pins = facts().custom_node_sources()
    assert description == LIMITS
    for row in LIMITS.values():
        for requirement in row["node_requirements"]:
            pin = pins[requirement["source"]]
            assert requirement["repository"] == pin.repository
            assert requirement["commit"] == pin.revision
    json.dumps(description)


def test_adapter_continuation_conflict_names_both_features_and_fix():
    request = _request()
    request["settings"]["adapter"] = {"id": "character_swap_v1"}
    # A typed prefix continuation whose end-relative range the adapter cannot
    # bound before preparation replaces the retired continuation switch.
    request["media"].insert(0, {"asset": "clip.mp4", "role": "timeline", "modality": "video",
                                "at": {"frame": 0}, "range": [0, "end"]})
    request["media"].append({"asset": "reference.mp4", "role": "reference", "modality": "video"})
    conflict = LIMITS["LoRA"]["conflicts"][0]
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    for feature in conflict["features"]:
        assert feature in str(exc.value)
    assert conflict["fix"] in str(exc.value)
    _assert_retired_switch_refused(request)


def test_continuation_prefix_edit_is_refused_with_two_job_fix():
    request = _request()
    # A typed continuation: the clip is placed at frame zero for 3 s of 5 s.
    request.update(duration=5)
    request["media"] = [{"asset": "clip.mp4", "role": "timeline", "modality": "video",
                         "at": {"frame": 0}, "range": [0, 3],
                         "edit": [{"stream": "video", "during": [1, 2],
                                   "mask": {"rectangle": [0, 0, 20, 20]}}]}]
    conflict = LIMITS["place"]["conflicts"][0]
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    assert "continuation prefix" in str(exc.value)
    assert "media[0].edit[0]" in str(exc.value)
    assert conflict["fix"] in str(exc.value)
    _assert_retired_switch_refused(request)
    # A full-length placement has no continuation suffix.
    request["media"][0]["range"] = [0, 5]
    assert normalize_request(request)


@pytest.mark.parametrize("control,value", [("strength", 0.5), ("seed", 17)])
def test_continuation_prefix_edit_with_control_refuses_before_build(control, value):
    cases = json.loads((Path(__file__).parent / "fixtures/edit_binding.json").read_text())
    request = cases[2]["v2"]
    # A typed continuation: the source is placed at frame zero for 4 s of 5 s.
    request.update(duration=5)
    request["media"][0]["edit"][0][control] = value
    conflict = LIMITS["place"]["conflicts"][0]
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    assert "continuation prefix" in str(exc.value)
    assert "media[0].edit[0]" in str(exc.value)
    assert conflict["fix"] in str(exc.value)
    _assert_retired_switch_refused(request)


def test_prefix_check_uses_half_open_intervals_and_requires_continuation():
    from astrid.packs.h3_av.shared.request_v2 import continuation_prefix_conflict

    media = [{"role": "timeline", "modality": "video", "resolved_at": {"value": 0},
              "resolved_range": [0, 72], "edit": [{"stream": "video", "action": "generate",
                  "resolved": {"range": [72, 96]}}]}]
    assert continuation_prefix_conflict(media, True) is None
    media[0]["edit"][0]["resolved"]["range"] = [71, 96]
    assert continuation_prefix_conflict(media, True) is not None
    assert continuation_prefix_conflict(media, False) is None


def test_unmeasured_prefix_is_checked_when_its_range_is_resolved():
    from astrid.packs.h3_av.shared.request_v2 import continuation_prefix_conflict

    media = [{"role": "timeline", "modality": "video", "resolved_at": {"value": 0},
              "edit": [{"stream": "video", "action": "generate", "resolved": {"range": [1, 2]}}]}]
    assert continuation_prefix_conflict(media, True) is None
    media[0]["resolved_range"] = [0, 48]
    assert "media[0].edit[0]" in continuation_prefix_conflict(media, True)


def test_adapter_model_conflict_names_both_features_and_fix():
    request = _request()
    request["settings"] = {"model": "other-model", "turbo": {"enabled": False}, "adapter": {"id": "character_swap_v1"}}
    conflict = LIMITS["LoRA"]["conflicts"][1]
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    for feature in conflict["features"]:
        assert feature in str(exc.value)
    assert conflict["fix"] in str(exc.value)


@pytest.mark.parametrize("with_video", [False, True])
def test_builtin_description_matches_generated_graph_requirements(with_video):
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, describe_capabilities, generation_inputs_from_bindings

    inputs = generation_inputs_from_bindings(
        references=["reference.png"], prompt="A scene", frames=24,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
        video_references=[{"binding": "video", "audio": False}] if with_video else [],
    )
    graph = build_generation_workflow(inputs)
    actual = {row["slug"]: row for row in graph.requirements.custom_node_refs}
    expected = {}
    active = {"generated_builder"} | ({"video_reference"} if with_video else set())
    for kind in describe_capabilities().values():
        for requirement in kind["node_requirements"]:
            if requirement["when"] in active:
                entry = expected.setdefault(requirement["source"], {"classes": set(),
                    "url": requirement["repository"], "commit": requirement["commit"]})
                entry["classes"].update(requirement["classes"])
    assert set(actual) == set(expected)
    for name, row in expected.items():
        assert set(actual[name]["classes"]) == row["classes"]
        assert actual[name]["url"] == row["url"]
        assert actual[name]["commit"] == row["commit"]


@pytest.mark.parametrize("workflow", ["native_h3_continuation", "native_h3_continuation_refs"])
def test_builtin_description_matches_continuation_requirements(workflow):
    from astrid.packs.h3_av.shared.generation import build_prefix_continuation_workflow, describe_capabilities
    from tests.packs.h3_av.test_compile_generalized import _native_prefix_inputs

    # CC-7a uses native prefix requirements; retain the no-reference/two-reference cases.
    inputs = _native_prefix_inputs(images=0 if workflow == "native_h3_continuation" else 2)
    graph = build_prefix_continuation_workflow(inputs)
    actual = {row["slug"]: {"classes_used": row["classes"], "url": row["url"], "commit": row["commit"]}
              for row in graph.requirements.custom_node_refs}
    expected = {row["source"]: row for row in describe_capabilities()["place"]["node_requirements"]
                if row["when"] == "continuation"}
    assert set(actual) == set(expected)
    for name, row in expected.items():
        assert set(actual[name]["classes_used"]) == set(row["classes"])
        assert actual[name]["url"] == row["repository"]
        assert actual[name]["commit"] == row["commit"]


@pytest.mark.parametrize("audio_mask", [False, True])
def test_builtin_description_matches_masked_graph_requirements(audio_mask):
    from dataclasses import replace
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, describe_capabilities, generation_inputs_from_bindings

    inputs = generation_inputs_from_bindings(
        references=[], prompt="A scene", frames=25,
        model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1,
        masked_edit={"source_binding": "source", "mask_binding": "mask", "mask_channel": "red",
                     "mask_kind": "video", "frame_load_cap": 24, "start_time": 0, "strength": 1},
    )
    if audio_mask:
        inputs = replace(inputs, placed=({**inputs.placed[0], "audio_mask_binding": "audio_mask"},))
    actual = {row["slug"]: row for row in build_generation_workflow(inputs).requirements.custom_node_refs}
    active = {"generated_builder", "masked_edit"} | ({"masked_edit_audio_mask"} if audio_mask else set())
    expected = {}
    for kind in describe_capabilities().values():
        for row in kind["node_requirements"]:
            if row["when"] in active:
                expected.setdefault(row["source"], set()).update(row["classes"])
    assert set(actual) == set(expected)
    for name, classes in expected.items():
        assert set(actual[name]["classes"]) == classes


def test_canvas_limit_and_one_step_past():
    row = LIMITS["settings"]["limits"]["canvas_dimension"]
    limits = row["value"]
    for dimension in (limits["min"], limits["max"]):
        request = _request()
        request["output"] = {"size": [dimension, dimension]}
        assert normalize_request(request).value["canvas"]["width"] == dimension, row["source_ref"]
    for dimension in (limits["min"] - limits["multiple"], limits["max"] + limits["multiple"]):
        request = _request()
        request["output"] = {"size": [dimension, dimension]}
        with pytest.raises(H3RequestError, match="output.size") as exc:
            normalize_request(request)
        assert str(exc.value), row["source_ref"]


def test_job_length_grid_limit_and_next_frame():
    from fractions import Fraction
    from astrid.packs.h3_av.shared.generation import generation_timing

    row = LIMITS["settings"]["limits"]["job_length_frames"]
    grid = row["value"]
    highest = grid["min"] + ((grid["max"] - grid["min"]) // grid["stride"]) * grid["stride"]
    for frames in (grid["min"], highest):
        assert generation_timing(Fraction(frames, 24))["raw_frames"] == frames, row["source_ref"]
    for frames in (grid["min"] - 1, highest + 1):
        with pytest.raises(ValueError) as exc:
            generation_timing(Fraction(frames, 24))
        assert str(exc.value), row["source_ref"]


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
def test_reference_slot_limit_and_one_past(modality):
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, generation_inputs_from_bindings

    row = LIMITS["reference"]["limits"]["builder_slots"]
    limit = row["value"][modality]

    def build(count):
        kwargs = {"references": [], "video_references": [], "audio_references": []}
        key = {"image": "references", "video": "video_references", "audio": "audio_references"}[modality]
        kwargs[key] = ([f"image-{n}" for n in range(count)] if modality == "image"
                       else [{"binding": f"{modality}-{n}"} for n in range(count)])
        return build_generation_workflow(generation_inputs_from_bindings(
            **kwargs, prompt="A scene", frames=24,
            model="minimax_h3_ref2va_pruned_int8_convrot.safetensors", steps=8, seed=1))

    assert build(limit) is not None, row["source_ref"]
    with pytest.raises(ValueError) as exc:
        build(limit + 1)
    assert str(exc.value), row["source_ref"]


@pytest.mark.parametrize("stream", ["audio", "video"])
def test_grant_strength_limit_and_one_past(stream):
    row = LIMITS["edit"]["limits"][f"{stream}_grant_strength"]
    low, high = row["value"]
    def request_with(strength):
        request = _request()
        request["media"] = [{"asset": "source.mp4", "role": "timeline", "modality": "video",
                             "at": {"frame": 0}, "range": [0, 5],
                             "edit": [{"stream": stream, "during": [0, 1], "strength": strength}]}]
        return request
    for strength in (low, high):
        assert normalize_request(request_with(strength)).value["media"][0]["edit"][0]["strength"] == strength, row["source_ref"]
    for strength in (low - 0.1, high + 0.1):
        with pytest.raises(H3RequestError) as exc:
            normalize_request(request_with(strength))
        assert str(exc.value), row["source_ref"]


@pytest.mark.parametrize("index,timeline", [
    (2, [{"asset": "audio.wav", "role": "timeline", "modality": "audio", "at": {"frame": 0}}]),
    (3, [{"asset": "image.png", "role": "timeline", "modality": "image", "at": {"frame": 0}}]),
    (4, [{"asset": f"source-{n}.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0}, "range": [0, 2]} for n in range(2)]),
])
def test_adapter_timeline_conflicts_name_features_and_fix(index, timeline):
    request = _request()
    request["settings"] = {"adapter": {"id": "character_swap_v1"}}
    request["media"] += [{"asset": "reference.mp4", "role": "reference", "modality": "video"}, *timeline]
    conflict = LIMITS["LoRA"]["conflicts"][index]
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    for feature in conflict["features"]:
        assert feature in str(exc.value)
    assert conflict["fix"] in str(exc.value)



@pytest.mark.parametrize("kind,rule,accepted,refused", [
    ("LoRA", "legacy_adapter", {"strength": 1}, {"seed": 1}),
    ("LoRA", "sealed_adapter", {"strength": 1, "seed_authored": False}, {"strength": 1, "seed_authored": True}),
    ("place", "legacy_continuation", {}, {"strength": 1}),
    ("place", "sealed_continuation", {"strength_authored": False}, {"strength_authored": True}),
])
def test_authored_control_rule_reports_its_original_boundary(kind, rule, accepted, refused):
    from astrid.packs.h3_av.shared.generation import authored_control_refusal, describe_capabilities

    row = describe_capabilities()[kind]["control_rules"][rule]
    assert row["boundary"]
    assert authored_control_refusal(kind, rule, [accepted]) is None
    assert authored_control_refusal(kind, rule, [refused]) == row["message"]


def test_adapter_minimum_reference_counts():
    row = LIMITS["LoRA"]["limits"]["character_swap_references"]
    request = _request()
    request["settings"] = {"adapter": {"id": "character_swap_v1"}}
    request["media"] += [{"asset": "ref.mp4", "role": "reference", "modality": "video"}]
    assert normalize_request(request), row["source_ref"]
    for missing in ("image", "video"):
        reduced = {**request, "media": [item for item in request["media"] if item["modality"] != missing]}
        with pytest.raises(H3RequestError) as exc:
            normalize_request(reduced)
        assert str(exc.value), row["source_ref"]


def _assert_retired_switch_refused(raw):
    """The public route refuses the retired continuation switch for both values before admission."""
    for flag in (True, False):
        with pytest.raises(H3RequestError) as exc:
            normalize_request({**raw, "continuation": flag})
        assert str(exc.value) == "request contains unsupported field(s): continuation"


def _has_warning(prepared, limit, message):
    return any(row["limit"] == limit and message in row["message"] for row in prepared["warnings"])


def _write_reference(path, modality, index=0, seconds=2):
    """Real typed media: a still, an ffv1 clip with a pcm soundtrack, or a 48 kHz pcm clip."""
    import subprocess
    import wave

    from PIL import Image

    if modality == "image":
        Image.new("RGB", (64, 32), (32 + index * 20, 64, 128)).save(path)
    elif modality == "video":
        frames = int(seconds * 24)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x32:r=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-frames:v", str(frames),
                        "-t", f"{frames / 24:.6f}", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(path)],
                       check=True, capture_output=True)
    else:
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0\0" * int(seconds * 48000))


_SUFFIX = {"image": "png", "video": "mkv", "audio": "wav"}


def _typed_reference(tmp_path, modality, name, index=0, seconds=2, span=2, audio=False):
    """One declared reference bound to its own real file; span=None leaves the clip untrimmed."""
    path = tmp_path / f"{name}.{_SUFFIX[modality]}"
    _write_reference(path, modality, index, seconds)
    item = {"id": name, "asset": name, "role": "reference", "modality": modality}
    if modality != "image" and span is not None:
        item["range"] = [0, span]
    if modality == "video":
        item["audio"] = audio
    return item, str(path)


def _reference_only_request(media):
    return {"version": 2, "prompt": "Use every declared reference.", "duration": 6, "media": media}


def _prefix_extension_request(media):
    """A public frame-zero prefix from 0 to 39/24, extended to 63/24; no retired switch."""
    prefix = {"id": "prefix", "asset": "prefix", "role": "timeline", "modality": "video",
              "at": {"frame": 0}, "range": [0, "39/24"]}
    return {"version": 2, "prompt": "Continue with every declared reference.", "duration": "63/24",
            "output": {"size": [64, 32]}, "media": [prefix, *media]}


def _prefix_files(tmp_path):
    """The prefix source is a real ffv1 file with its own pcm soundtrack."""
    _write_reference(tmp_path / "prefix.mkv", "video")
    return {"prefix": str(tmp_path / "prefix.mkv")}


def _compiled_api(prepared, out_dir):
    from vibecomfy.cli_loader import load_workflow_any

    from astrid.packs.h3_av.shared.compile import compile_preparation

    compiled = compile_preparation(prepared, out_dir=out_dir)
    api = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=compiled["workflow_inputs"])
    return compiled, api


def _assert_slots_bind_declared_order(api, compiled, modality, names):
    """Slot i of the target node loads the i-th declared reference, in declaration order."""
    plural = {"image": "images", "video": "videos", "audio": "audios"}[modality]
    kind = {"image": "reference", "video": "video_reference", "audio": "audio_reference"}[modality]
    for index, name in enumerate(names):
        node, output = api["target"]["inputs"][f"ref_{plural}.ref_{modality}_{index}"]
        assert output == 0
        bound = compiled["workflow_inputs"][f"{kind}_{index}"]
        assert bound in api[node]["inputs"].values() or [f"{kind}_{index}", 0] in api[node]["inputs"].values()
        assert bound.endswith(f"-{name}.{_SUFFIX[modality]}")


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
def test_public_reference_only_limit_and_one_past_by_modality(tmp_path, modality):
    """Replaces test_cc8_join_reference_only_legacy_one_past_by_modality; the limit is the builder slot count."""
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    limit = LIMITS["reference"]["limits"]["builder_slots"]["value"][modality]
    files, media = {}, []
    for index in range(limit + 1):
        item, path = _typed_reference(tmp_path, modality, f"ref-{index}", index)
        files[item["asset"]] = path
        media.append(item)
    prepared = prepare_request(normalize_request(_reference_only_request(media[:limit])), asset_map=files)
    rows = prepared["conditioning_measurements"]
    plural = {"image": "images", "video": "videos", "audio": "audios"}[modality]
    label = {"image": "Picture", "video": "Video", "audio": "Audio"}[modality]
    assert [row["slot"] for row in rows] == [f"ref_{plural}.ref_{modality}_{index}" for index in range(limit)]
    assert [row["tag"] for row in rows] == [f"<{label} {index + 1}>" for index in range(limit)]
    with pytest.raises(PreparationError,
                       match=rf"builder slots .*{modality} has {limit + 1} references \(limit {limit}\)"):
        prepare_request(normalize_request(_reference_only_request(media)), asset_map=files, out_dir=tmp_path / "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))
    _assert_retired_switch_refused(_reference_only_request(media))


def test_public_reference_only_combined_limit_and_one_past(tmp_path):
    """Replaces test_continuation_reference_limits_and_one_past: 12 conditioning files admitted, 13 refused."""
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    limits = LIMITS["reference"]["limits"]
    file_limit = limits["conditioning_files"]["value"]
    files, groups = {}, []
    for modality, count in (("image", limits["builder_slots"]["value"]["image"]),
                            ("audio", limits["builder_slots"]["value"]["audio"]), ("video", 1)):
        group = []
        for index in range(count):
            item, path = _typed_reference(tmp_path, modality, f"{modality}-{index}", index)
            files[item["asset"]] = path
            group.append(item)
        groups.append(group)
    images, audios, videos = groups
    combined = images + audios
    assert len(combined) == file_limit
    prepared = prepare_request(normalize_request(_reference_only_request(combined)), asset_map=files)
    assert len(prepared["conditioning_measurements"]) == file_limit
    assert _has_warning(prepared, "conditioning_files", "at the 12-file limit")
    with pytest.raises(PreparationError, match=f"conditioning files {file_limit}"):
        prepare_request(normalize_request(_reference_only_request(combined + videos)), asset_map=files,
                        out_dir=tmp_path / "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))
    _assert_retired_switch_refused(_reference_only_request(combined))


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
def test_public_prefix_extension_keeps_reference_capacity(tmp_path, modality):
    """Real native prefixes keep capacity at the builder limit, one modality at a time.

    Replaces the ``True`` arm of test_cc8_join_native_prefix_keeps_reference_capacity and keeps the valid
    assertions of its ``None`` arm; the count now comes from the builder slots, not the retired 2/0/0 row.
    """
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    files = _prefix_files(tmp_path)
    count = LIMITS["reference"]["limits"]["builder_slots"]["value"][modality]
    media = []
    for index in range(count + 1):
        item, path = _typed_reference(tmp_path, modality, f"ref-{index}", index)
        files[item["asset"]] = path
        media.append(item)
    raw = _prefix_extension_request(media[:count])
    prepared = prepare_request(normalize_request(raw), asset_map=files)
    compiled, api = _compiled_api(prepared, tmp_path / "compiled")
    assert [row["modality"] for row in prepared["conditioning_measurements"]] == [modality] * count
    plural = {"image": "images", "video": "videos", "audio": "audios"}[modality]
    slots = {key: value for key, value in api["target"]["inputs"].items()
             if key.startswith(f"ref_{plural}.ref_{modality}_")}
    assert set(slots) == {f"ref_{plural}.ref_{modality}_{index}" for index in range(count)}
    assert len({tuple(value) for value in slots.values()}) == count
    _assert_slots_bind_declared_order(api, compiled, modality, [f"ref-{index}" for index in range(count)])
    assert api["prefix_context"]["inputs"]["insert_frame"] == 0
    assert api["prefix_context"]["inputs"]["latent"] == ["target", 1]
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == 63
    assert "continuation" not in prepared["job"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]
    with pytest.raises(PreparationError,
                       match=rf"builder slots .*{modality} has {count + 1} references \(limit {count}\)"):
        prepare_request(normalize_request(_prefix_extension_request(media)), asset_map=files,
                        out_dir=tmp_path / "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))
    _assert_retired_switch_refused(raw)


def test_public_prefix_extension_combined_limit_and_one_past(tmp_path):
    """A prefix extension admits 12 conditioning references with a warning and refuses a 13th before build."""
    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    limits = LIMITS["reference"]["limits"]
    file_limit = limits["conditioning_files"]["value"]
    files = _prefix_files(tmp_path)
    images, audios, videos = [], [], []
    for modality, count, group in (("image", limits["builder_slots"]["value"]["image"], images),
                                    ("audio", limits["builder_slots"]["value"]["audio"], audios), ("video", 1, videos)):
        for index in range(count):
            item, path = _typed_reference(tmp_path, modality, f"{modality}-{index}", index)
            files[item["asset"]] = path
            group.append(item)
    combined = images + audios
    assert len(combined) == file_limit
    prepared = prepare_request(normalize_request(_prefix_extension_request(combined)), asset_map=files)
    assert len(prepared["conditioning_measurements"]) == file_limit
    assert _has_warning(prepared, "conditioning_files", "at the 12-file limit")
    compiled, api = _compiled_api(prepared, tmp_path / "compiled")
    assert compiled["capabilities"]["reference_modality_counts"] == {"image": len(images), "video": 0, "audio": len(audios)}
    _assert_slots_bind_declared_order(api, compiled, "image", [item["id"] for item in images])
    _assert_slots_bind_declared_order(api, compiled, "audio", [item["id"] for item in audios])
    assert compiled["continuation_timing"]["expected_graph_output_frames"] == 63
    with pytest.raises(PreparationError, match=f"conditioning files {file_limit}"):
        prepare_request(normalize_request(_prefix_extension_request(combined + videos)), asset_map=files,
                        out_dir=tmp_path / "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))
    _assert_retired_switch_refused(_prefix_extension_request(combined))


@pytest.mark.parametrize("modality", ["video", "audio"])
def test_public_prefix_extension_clip_endpoints_and_one_past(tmp_path, modality):
    """Reference clips of 2 s and 15 s are admitted; one frame or one sample beyond either end is refused."""
    from fractions import Fraction

    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    row = LIMITS["reference"]["limits"]["clip_seconds"]
    unit = Fraction(1, 24) if modality == "video" else Fraction(1, 48000)
    files = _prefix_files(tmp_path)
    accepted = None
    for index, (span, admitted) in enumerate(((Fraction(row["value"][0]), True), (Fraction(row["value"][0]) - unit, False),
                                              (Fraction(row["value"][1]), True), (Fraction(row["value"][1]) + unit, False))):
        item, path = _typed_reference(tmp_path, modality, f"clip-{index}", index,
                                      seconds=Fraction(row["value"][1]) + 2 * unit, span=span, audio=False)
        files[item["asset"]] = path
        raw = _prefix_extension_request([item])
        if admitted:
            prepared = prepare_request(normalize_request(raw), asset_map=files)
            assert len(prepared["conditioning_measurements"]) == 1
            assert _has_warning(prepared, "clip_seconds", f"selects {float(span):.3f}s near the clip duration limit")
            accepted = raw
        else:
            with pytest.raises(PreparationError, match="conditioning clip") as exc:
                prepare_request(normalize_request(raw), asset_map=files)
            assert str(exc.value), row["source_ref"]
    assert accepted is not None
    _assert_retired_switch_refused(accepted)


@pytest.mark.parametrize("modality", ["video", "audio"])
def test_public_prefix_extension_modality_total_limit(tmp_path, modality):
    """Each modality selects at most 15 s in total: exactly 15 s is admitted, one frame or sample more is refused."""
    from fractions import Fraction

    from astrid.packs.h3_av.shared.prepare import PreparationError, prepare_request

    row = LIMITS["reference"]["limits"]["modality_seconds"]
    total = Fraction(str(row["value"]))
    unit = Fraction(1, 24) if modality == "video" else Fraction(1, 48000)
    files = _prefix_files(tmp_path)
    item, path = _typed_reference(tmp_path, modality, "first", 0, seconds=total, span=Fraction(7), audio=False)
    files[item["asset"]] = path
    first = item
    accepted = None
    cases = ((total - 7, total - 7, True), (total - 7 + unit, None, False),
             (None, total - 7, True), (None, total - 7 + 2 * unit, False))
    for index, (span, length, admitted) in enumerate(cases):
        item, path = _typed_reference(tmp_path, modality, f"second-{index}", index + 1, seconds=length or total,
                                      span=span, audio=False)
        files[item["asset"]] = path
        raw = _prefix_extension_request([first, item])
        if admitted:
            prepared = prepare_request(normalize_request(raw), asset_map=files)
            assert len(prepared["conditioning_measurements"]) == 2
            # An untrimmed clip (span None) is counted at its measured duration and gains one frame
            # or sample of tolerance; the untrimmed arms pin that a two-unit excess is past it.
            assert _has_warning(prepared, "modality_seconds", f"{modality} selects 15.000s near the modality duration limit")
            accepted = raw
        else:
            with pytest.raises(PreparationError, match=f"per modality total 15 seconds: {modality}") as exc:
                prepare_request(normalize_request(raw), asset_map=files)
            assert str(exc.value), row["source_ref"]
    assert accepted is not None
    _assert_retired_switch_refused(accepted)


def test_public_prefix_extension_soundtracks_share_the_audio_total(tmp_path):
    """Video soundtracks and standalone audio share one 15 s audio total.

    The timeline prefix carries its own 2 s soundtrack, which preparation leaves out of that total.
    """
    from fractions import Fraction

    from astrid.packs.h3_av.shared.compose import _duration, _streams
    from astrid.packs.h3_av.shared.prepare import PreparationError, _probe_conditioning, prepare_request

    unit = Fraction(1, 48000)
    files = _prefix_files(tmp_path)
    # The prefix source really carries a 2 s soundtrack of its own.
    prefix_audio = _streams(_probe_conditioning(tmp_path / "prefix.mkv"), "audio")
    prefix_probe = _probe_conditioning(tmp_path / "prefix.mkv")
    prefix_audio = _streams(prefix_probe, "audio")
    assert len(prefix_audio) == 1 and _duration(prefix_probe, prefix_audio[0]) == 2
    soundtracks = []
    for index in range(3):
        item, path = _typed_reference(tmp_path, "video", f"clip-{index}", index, seconds=6, span=5, audio=True)
        files[item["asset"]] = path
        soundtracks.append(item)
    item, path = _typed_reference(tmp_path, "audio", "voice", seconds=6, span=5)
    files[item["asset"]] = path
    voice = item

    def prepare(media):
        return prepare_request(normalize_request(_prefix_extension_request(media)), asset_map=files)

    near = "audio selects 15.000s near the modality duration limit"
    # Three 5 s soundtracks fill the audio total. The prefix source carries a 2 s soundtrack of its
    # own; admission counts only role "reference" media, so counting it would make 17 s and refuse this request.
    prepared = prepare(soundtracks)
    rows = prepared["conditioning_measurements"]
    assert [row["audio_tag"] for row in rows] == ["<Audio 1>", "<Audio 2>", "<Audio 3>"]
    assert [row["audio_duration_seconds"] for row in rows] == [5.0, 5.0, 5.0]
    assert _has_warning(prepared, "modality_seconds", near)
    compiled, api = _compiled_api(prepared, tmp_path / "compiled")
    assert compiled["capabilities"]["effective_audio_tags"] == ["<Audio 1>", "<Audio 2>", "<Audio 3>"]
    assert api["target"]["inputs"]["ref_video_audios.ref_video_audio_2"] == ["video_reference_2", 2]

    # A standalone clip that is valid on its own is refused one sample past only because the
    # soundtracks share the audio total with it.
    assert len(prepare([voice])["conditioning_measurements"]) == 1
    prepared = prepare(soundtracks[:2] + [voice])
    assert [row.get("audio_tag", row["tag"]) for row in prepared["conditioning_measurements"]] == [
        "<Audio 1>", "<Audio 2>", "<Audio 3>"]
    assert _has_warning(prepared, "modality_seconds", near)
    item, path = _typed_reference(tmp_path, "audio", "voice-long", 1, seconds=6, span=5 + unit)
    files[item["asset"]] = path
    with pytest.raises(PreparationError, match="per modality total 15 seconds: audio"):
        prepare(soundtracks[:2] + [item])
    _assert_retired_switch_refused(_prefix_extension_request(soundtracks[:2] + [voice]))
    assert "continuation" not in prepared["job"]
    assert compiled["contribution_snapshot_digest"] == prepared["job"]["contribution_snapshot"]["digest"]


def test_conditioning_file_limit_and_one_past():
    from astrid.packs.h3_av.shared.prepare import PreparationError, _admit_conditioning

    row = LIMITS["reference"]["limits"]["conditioning_files"]
    request = _request()
    request["media"] = [{"asset": f"image-{n}", "role": "reference", "modality": "image"} for n in range(9)]
    request["media"] += [{"asset": f"audio-{n}", "role": "reference", "modality": "audio"} for n in range(3)]
    warnings = []
    assert len(_admit_conditioning(normalize_request(request), [], warnings)) == row["value"], row["source_ref"]
    assert any(warning["limit"] == "conditioning_files" for warning in warnings), row["source_ref"]
    request["media"].append({"asset": "video", "role": "reference", "modality": "video"})
    with pytest.raises(PreparationError, match="conditioning files") as exc:
        _admit_conditioning(normalize_request(request), [])
    assert str(exc.value), row["source_ref"]


def test_conditioning_duration_limits_and_one_sample_past(monkeypatch):
    from astrid.packs.h3_av.shared import prepare

    monkeypatch.setattr(prepare, "_probe_conditioning", lambda path: {"streams": [
        {"codec_type": "audio", "duration": "20", "sample_rate": "48000", "channels": 1}]})
    def admit(spans):
        request = _request()
        request["media"] = [{"asset": f"audio-{n}", "role": "reference", "modality": "audio",
                             "range": [0, span]} for n, span in enumerate(spans)]
        assets = [{"asset": f"audio-{n}", "status": "resolved", "path": f"/fixture/{n}"}
                  for n in range(len(spans))]
        return prepare._admit_conditioning(normalize_request(request), assets)

    from fractions import Fraction
    clip = LIMITS["reference"]["limits"]["clip_seconds"]
    for seconds in clip["value"]:
        assert admit([seconds]), clip["source_ref"]
    for seconds in (Fraction(clip["value"][0]) - Fraction(1, 48000), Fraction(clip["value"][1]) + Fraction(1, 48000)):
        with pytest.raises(prepare.PreparationError, match="conditioning clip") as exc:
            admit([seconds])
        assert str(exc.value), clip["source_ref"]
    total = LIMITS["reference"]["limits"]["modality_seconds"]
    assert len(admit([7, total["value"] - 7])) == 2, total["source_ref"]
    with pytest.raises(prepare.PreparationError, match="per modality total") as exc:
        admit([7, Fraction(total["value"] - 7) + Fraction(1, 48000)])
    assert str(exc.value), total["source_ref"]


@pytest.mark.parametrize("shape", ["empty", "reference", "prefix"])
@pytest.mark.parametrize("size", [(1024, 576), (1056, 576), (512, 288)])
def test_prepared_output_size(tmp_path, shape, size):
    import subprocess

    from PIL import Image

    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.request_v2 import has_preserved_video_prefix

    request = _request()
    if shape == "empty":
        request["media"] = []
    elif shape == "reference":
        Image.new("RGB", (64, 32), "red").save(tmp_path / "image.png")
    else:
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x32:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "2", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(tmp_path / "prefix.mkv"),
        ], check=True, capture_output=True)
        request["media"] = [{"asset": "prefix.mkv", "role": "timeline", "modality": "video",
                             "at": {"frame": 0}, "range": [0, 2]}]

    request["output"] = {"size": list(size)}
    normalized = normalize_request(request)
    assert has_preserved_video_prefix(normalized.value["media"], request["duration"]) == (shape == "prefix")
    files = {item["asset"]: str(tmp_path / item["asset"]) for item in request["media"]}
    prepared = prepare_request(normalized, asset_map=files, out_dir=tmp_path / "prepared")
    assert (prepared["media"]["width"], prepared["media"]["height"]) == size

    if size == (1024, 576):
        for width in (0, 16416, 1057):
            request["output"] = {"size": [width, 576]}
            with pytest.raises(H3RequestError) as exc:
                normalize_request(request)
            assert str(exc.value) == "output.size width and height must each be 32–16384 inclusive and divisible by 32"


def test_continuation_canvas_and_timeline_image_frame_limits():
    from astrid.packs.h3_av.shared.request_v2 import timeline_image_limit_error

    canvas = LIMITS["place"]["limits"]["continuation_canvas"]
    assert canvas["value"] == [1024, 576], canvas["source_ref"]
    assert normalize_request(_request()).value["canvas"] == {"width": 1024, "height": 576}

    row = LIMITS["place"]["limits"]["timeline_image_frame"]
    request = _request()
    assert row["value"] == {"min": 0, "max_exclusive": "delivered_frame_count"}
    frames = int(request["duration"] * 24)
    request["media"] = [{"asset": "still.png", "role": "timeline", "modality": "image", "at": {"frame": 0}}]
    for frame in (0, 1, frames // 2, frames - 1):
        request["media"][0]["at"]["frame"] = frame
        assert timeline_image_limit_error(normalize_request(request).value) is None, row["source_ref"]
    for frame in (frames, frames + 1, -frames - 1):
        request["media"][0]["at"]["frame"] = frame
        assert timeline_image_limit_error(normalize_request(request).value), row["source_ref"]


def test_advisory_job_duration_edges_and_one_frame_past():
    from fractions import Fraction
    from astrid.packs.h3_av.shared.prepare import prepare_request

    row = LIMITS["settings"]["limits"]["job_duration_seconds"]
    def warnings(frames):
        request = {"version": 2, "prompt": "A scene", "duration": Fraction(frames, 24), "media": []}
        return prepare_request(normalize_request(request))["warnings"]
    for frames in (124, 362):
        assert not any(item["limit"] == "job_duration_seconds" for item in warnings(frames)), row["source_ref"]
    for frames in (123, 363):
        assert any(item["limit"] == "job_duration_seconds" for item in warnings(frames)), row["source_ref"]


@pytest.mark.parametrize("vary", ["seeds", "reference_sets"])
def test_regions_per_pass_limit_and_one_past(vary):
    from astrid.packs.h3_av.shared.prepare import _GrantConflictError, _resolved_job

    row = LIMITS["edit"]["limits"]["regions_per_pass"]
    request = _request()
    request["media"] = [
        {"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
         "at": {"frame": 0}, "range": [0, 5], "edit": [
             {"stream": "video", "during": [0, 1], "seed": 1, "guides": ["first"]},
             {"stream": "video", "during": [1, 2], "seed": 1, "guides": ["first"]}]},
        {"id": "first", "asset": "first.png", "role": "reference", "modality": "image"},
        {"id": "second", "asset": "second.png", "role": "reference", "modality": "image"},
    ]
    normalized = normalize_request(request)
    assert _resolved_job(normalized, normalized, [], {}, None), row["source_ref"]
    if vary == "seeds":
        request["media"][0]["edit"][1]["seed"] = 2
    else:
        request["media"][0]["edit"][1]["guides"] = ["second"]
    normalized = normalize_request(request)
    with pytest.raises(_GrantConflictError) as exc:
        _resolved_job(normalized, normalized, [], {}, None)
    conflict = LIMITS["edit"]["conflicts"][0 if vary == "seeds" else 1]
    message = str(exc.value)
    assert "source.edit[0]" in message and "source.edit[1]" in message, row["source_ref"]
    assert conflict["fix"].removeprefix("Use ").rstrip(".").lower() in message.lower(), row["source_ref"]


@pytest.mark.parametrize("field", ["steps", "seed"])
def test_settings_integer_limits_and_one_past(field):
    row = LIMITS["settings"]["limits"][field]
    lower, upper = row["value"]
    for value in (lower, upper):
        request = _request()
        request["settings"][field] = value
        assert normalize_request(request).value["settings"][field] == value, row["source_ref"]
    for value in (lower - 1, upper + 1):
        request = _request()
        request["settings"][field] = value
        with pytest.raises(H3RequestError) as exc:
            normalize_request(request)
        assert str(exc.value), row["source_ref"]


def test_adapter_strength_limit_and_one_past():
    row = LIMITS["LoRA"]["limits"]["adapter_strength"]
    lower, upper = row["value"]
    def request_with(strength):
        request = _request()
        request["settings"]["adapter"] = {"id": "character_swap_v1", "strength": strength}
        request["media"].append({"asset": "ref.mp4", "role": "reference", "modality": "video"})
        return request
    for value in (lower, upper):
        assert normalize_request(request_with(value)).value["settings"]["adapter"]["strength"] == value, row["source_ref"]
    for value in (lower - 0.1, upper + 0.1):
        with pytest.raises(H3RequestError) as exc:
            normalize_request(request_with(value))
        assert str(exc.value), row["source_ref"]



@pytest.mark.parametrize("settings", [
    {"cfg": 2}, {"sampler": "unknown"}, {"sampler": "euler_cfg_pp"},
    {"scheduler": "unknown"}, {"turbo": {"lora": "lightx2v_8step"}},
])
def test_settings_refusals_name_request_field_without_node_classes(settings):
    request = _request()
    request["settings"] = settings
    with pytest.raises(H3RequestError) as exc:
        normalize_request(request)
    message = str(exc.value)
    assert "settings." in message
    assert not any(name in message for name in ("BasicGuider", "KSamplerSelect", "BasicScheduler", "native route"))


def test_each_builtin_kind_has_discoverable_contract_metadata():
    assert set(LIMITS) == {"place", "edit", "guide", "reference", "prompt", "LoRA", "control", "settings"}
    for kind, row in LIMITS.items():
        assert row["family"] in {"Output", "Context", "Process"}, kind
        assert row["status"] in {"compiles", "live-tested", "unavailable"}, kind
        assert {"shared_fields", "params", "limits", "conflicts", "node_requirements", "source_kind", "source_ref"} <= row.keys(), kind
        assert row["source_kind"] in {"node_schema", "model_card", "astrid_rule"} and row["source_ref"], kind
        if row["status"] == "live-tested":
            assert row.get("run_reference") and row.get("date"), kind
        for limit in row["limits"].values():
            assert limit["source_kind"] in {"node_schema", "model_card", "astrid_rule"} and limit["source_ref"], kind
        for conflict in [*row["conflicts"], *row.get("control_rules", {}).values()]:
            assert len(conflict["features"]) == 2 and all(conflict["features"]), kind
            assert conflict["reason"] and conflict["fix"] and conflict["source_ref"], kind


def test_fixed_cfg_limit_and_values_on_each_side():
    row = LIMITS["settings"]["limits"]["cfg"]
    request = _request()
    request["settings"]["cfg"] = row["value"][0]
    assert normalize_request(request), row["source_ref"]
    for value in (row["value"][0] - 1, row["value"][1] + 1):
        request["settings"]["cfg"] = value
        with pytest.raises(H3RequestError) as exc:
            normalize_request(request)
        assert str(exc.value), row["source_ref"]


@pytest.mark.parametrize("field", ["video_shift", "audio_shift", "turbo_strength"])
def test_nonnegative_settings_limit_and_one_past(field):
    key = "turbo_strength" if field == "turbo_strength" else "shift"
    row = LIMITS["settings"]["limits"][key]
    for value, admitted in ((row["value"]["min"], True), (row["value"]["min"] - 0.1, False)):
        request = _request()
        if field == "turbo_strength":
            request["settings"]["turbo"] = {"strength": value}
        else:
            request["settings"][field] = value
        if admitted:
            assert normalize_request(request), row["source_ref"]
        else:
            with pytest.raises(H3RequestError) as exc:
                normalize_request(request)
            assert str(exc.value), row["source_ref"]


@pytest.mark.parametrize("missing", [False, True])
def test_description_refuses_drift_from_worker_pins(monkeypatch, missing):
    from types import SimpleNamespace
    from astrid.packs.h3_av.shared import generation

    real = generation.facts().custom_node_sources()
    altered = dict(real)
    key = next(iter(LIMITS["settings"]["node_requirements"]))["source"]
    if missing:
        del altered[key]
    else:
        altered[key] = SimpleNamespace(repository=real[key].repository, revision="0" * 40)
    monkeypatch.setattr(generation, "facts", lambda: SimpleNamespace(custom_node_sources=lambda: altered))
    with pytest.raises(ValueError, match="does not match the worker pins"):
        generation.describe_capabilities()


def test_public_entry_and_cli_description_match_admission_table(capsys):
    from astrid.core.generation import cli, entries

    description = entries.describe_entry("h3")
    assert description["capabilities"] == LIMITS
    assert description["id"] == "h3" and description["modes"]
    assert cli.main(["describe", "--entry", "h3", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["capabilities"] == LIMITS
    assert document["id"] == description["id"]


def test_generic_host_accepts_only_a_mapping_from_the_optional_hook(monkeypatch):
    from astrid.core.generation import entries, workflows

    contribution = object()
    monkeypatch.setattr(entries, "_entry_contribution", lambda entry, registry=None: contribution)
    monkeypatch.setattr(workflows, "hook", lambda registry, selected, name: lambda *, engine: {"arbitrary": [1, 2]})
    assert entries._entry_capabilities({"id": "example"}) == {"arbitrary": [1, 2]}
    monkeypatch.setattr(workflows, "hook", lambda registry, selected, name: lambda *, engine: [1, 2])
    with pytest.raises(ValueError, match="must be a mapping"):
        entries._entry_capabilities({"id": "example"})


@pytest.mark.parametrize("feature", ["control", "phase", "prefix"])
def test_public_sdk_and_cli_refuse_before_build(feature, tmp_path, monkeypatch, capsys):
    from astrid.core.generation import cli, entries, preflight, settings
    from astrid.core.generation.preflight import GenerationReadinessError
    from astrid.sdk.generation import GenerationFacade

    monkeypatch.setattr(settings, "read", lambda *args, **kwargs: settings.Snapshot({"defaults": {}}, 1, "runtime"))
    monkeypatch.setattr(preflight, "select_generation_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(preflight, "require_generation_target_readiness", lambda *args, **kwargs: None)
    monkeypatch.setattr(entries, "build_entry", lambda *args, **kwargs: pytest.fail("refusal reached build"))
    document = _request()
    if feature == "control":
        document["media"][0]["role"] = "control"
        label = "control"
    elif feature == "phase":
        document["settings"]["adapter"] = {"id": "character_swap_v1", "phase": "late"}
        label = "settings.adapter.phase"
    else:
        document["media"] = [{"asset": "clip.mp4", "role": "timeline", "modality": "video",
                              "at": {"frame": 0}, "range": [0, 3],
                              "edit": [{"stream": "video", "during": [1, 2], "mask": {"full_frame": True}}]}]
        label = "media[0].edit[0]"
    path = tmp_path / "request.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(GenerationReadinessError) as caught:
        GenerationFacade().video(entry="h3", placement="local", request=str(path), dry_run=True)
    assert label in str(caught.value)
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"request": str(path)}), encoding="utf-8")
    assert cli.main(["video", "--entry", "h3", "--placement", "local", "--inputs-json", str(inputs), "--json", "--dry-run"]) == 2
    assert label in capsys.readouterr().out


def test_native_rows_have_the_same_immutable_snapshot_as_provider_inventory():
    from astrid.packs.h3_av.shared.contributions import assemble_snapshot

    snapshot = assemble_snapshot(LIMITS, used_kinds=['prompt'])
    assert snapshot.as_dict()['capabilities'] == LIMITS
    assert snapshot.document['selected'] == ('h3_av.prompt',)
    assert snapshot.document['node_requirements'] == ()
    assert {p['id'] for p in snapshot.document['providers']} == {
        f'h3_av.{kind.lower()}' for kind in LIMITS}
    for row in LIMITS.values():
        assert 'footprint' in row
    with pytest.raises(TypeError):
        snapshot.capabilities['prompt']['footprint']['writes'] = []


def test_native_refusal_pair_provenance_distinguishes_limits_from_observations():
    from copy import deepcopy
    from astrid.packs.h3_av.shared.contributions import validate_pair_provenance

    assert LIMITS['place']['conflicts'][0]['pair_kind'] == 'arrangement_limit'
    assert all(row['pair_kind'] == 'capability_limit' for row in LIMITS['LoRA']['conflicts'])
    assert all(row['pair_kind'] == 'request_validation' for row in LIMITS['edit']['conflicts'])
    assert all(rule['pair_kind'] == 'request_validation' for row in LIMITS.values()
               for rule in row.get('control_rules', {}).values())
    validate_pair_provenance(LIMITS)
    changed = deepcopy(LIMITS)
    pair = changed['LoRA']['conflicts'][0]
    pair['pair_kind'] = 'model_failure'
    with pytest.raises(ValueError, match='model_failure pair requires observed evidence'):
        validate_pair_provenance(changed)
    pair['evidence'] = {'run_reference': 'runs/observed-fixture', 'date': '2026-11-29'}
    validate_pair_provenance(changed)
    pair['evidence']['date'] = 'yesterday'
    with pytest.raises(ValueError, match='model_failure pair requires observed evidence'):
        validate_pair_provenance(changed)


def test_adapter_phase_interval_admission_reports_pinned_hook_evidence():
    from astrid.packs.h3_av.shared.engine_facts import facts
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    row = LIMITS["LoRA"]["shared_fields"]["phase"]
    assert row["status"] == "compiles"
    assert "CONDITIONING" in row["reason"] and "MODEL" in row["reason"]
    assert "CPU-proven" in row["reason"]
    assert "Native execution and per-step weights are unverified" in row["reason"]
    assert facts().comfy_commit() in row["source_ref"]
    assert "comfy_extras/nodes_hooks.py#L338-L359" in row["source_ref"]
    assert "comfy_extras/nodes_hooks.py#L602-L618" in row["source_ref"]
    assert "comfy/model_base.py#L2141-L2176" in row["source_ref"]
    assert "comfy_extras/nodes_hooks.py#L90-L114" in row["source_ref"]
    assert describe_capabilities()["LoRA"]["shared_fields"]["phase"] == row

    request = _request()
    request["media"].append({"asset": "reference.mp4", "role": "reference", "modality": "video"})
    request["settings"]["adapter"] = {"id": LIMITS["LoRA"]["adapters"][0], "strength": 0.7, "phase": [0.6, 1]}
    jsonschema.validate(request, SCHEMA)
    assert normalize_request(request).value["settings"]["adapter"] == request["settings"]["adapter"]
    del request["settings"]["adapter"]["phase"]
    assert normalize_request(request).value["settings"]["adapter"] == {
        "id": LIMITS["LoRA"]["adapters"][0], "strength": 0.7,
    }


def test_adapter_phase_interval_refusal_when_route_unavailable(monkeypatch):
    row = LIMITS["LoRA"]["shared_fields"]["phase"]
    reason = "The scheduled LoRA conditioning hook route is absent."
    monkeypatch.setitem(row, "status", "unavailable")
    monkeypatch.setitem(row, "reason", reason)
    monkeypatch.setitem(row, "fix", "Remove settings.adapter.phase. " + reason)
    request = _request()
    request["media"].append({"asset": "reference.mp4", "role": "reference", "modality": "video"})
    request["settings"]["adapter"] = {"id": LIMITS["LoRA"]["adapters"][0], "strength": 0.7, "phase": [0.6, 1]}
    with pytest.raises(H3RequestError, match=r"settings\.adapter\.phase is unavailable") as exc:
        normalize_request(request)
    assert row["reason"] in str(exc.value)
    assert row["fix"] in str(exc.value)
    del request["settings"]["adapter"]["phase"]
    assert normalize_request(request).value["settings"]["adapter"] == {
        "id": LIMITS["LoRA"]["adapters"][0], "strength": 0.7,
    }


@pytest.mark.parametrize("phase", [
    "late", None, [], [0.6], [0.6, 1, 1], ["0.6", 1], [False, 1],
    [0, float("nan")], [0, float("inf")], [-0.1, 0.6], [0.6, 0.6],
    [0.8, 0.6], [0.6, 1.1],
])
def test_adapter_phase_malformed_numeric_interval_refused(phase):
    request = _request()
    request["media"].append({"asset": "reference.mp4", "role": "reference", "modality": "video"})
    request["settings"]["adapter"] = {"id": LIMITS["LoRA"]["adapters"][0], "phase": phase}
    with pytest.raises(H3RequestError, match=r"settings\.adapter\.phase is unavailable; expected a numeric"):
        normalize_request(request)


def test_control_unavailable_row_records_candidate_without_admitting_weights():
    from astrid.packs.h3_av.shared.engine_facts import facts
    from astrid.packs.h3_av.shared.generation import describe_capabilities

    row = describe_capabilities()["control"]
    assert row["status"] == "unavailable"
    assert row["types"] == {}
    assert "effective H3 recipe" in row["reason"]
    assert "not been verified on CPU" in row["reason"]
    assert "Ref2VA" in row["reason"]
    candidate, = row["weight_candidates"]
    assert candidate == {
        "repository": "Comfy-Org/MiniMax-H3",
        "revision": "e5eb578a89295337b8ff433a035929ce0279e0b6",
        "path": "model_patches/minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors",
        "sha256": "9c645c0a308c8af361efd43b409710f6f8fec0db297c29503e141a84991fed0c",
        "size_bytes": 2296635360,
        "status": "unavailable",
    }
    assert candidate["path"] not in facts().locked_models()
    assert "43e689bd2b390f1fbd0b58dbbf272f7baad82679" in row["source_ref"]
    assert facts().comfy_commit() in row["source_ref"]
    assert "controlnet.py#L44-L50" in row["source_ref"]
    assert row["node_requirements"] == []
    assert row["footprint"]["writes"] == []
    assert row["footprint"]["node_classes"] == []
    assert "models" not in row


@pytest.mark.parametrize("masked", [False, True])
@pytest.mark.parametrize("adapter", [False, True])
def test_control_complete_request_refuses_with_source_evidence(masked, adapter, monkeypatch):
    from astrid.packs.h3_av.shared import request_v2

    request = _request()
    control = {"asset": "pose.mp4", "role": "control", "modality": "video",
               "range": [0, 5], "strength": 0.8, "phase": [0, 0.6],
               "params": {"type": "minimax_h3_fun_controlnet_union_pruned_int8_convrot.safetensors"}}
    if masked:
        control["mask"] = {"asset": "mask.png"}
        control["params"]["source"] = "source.mp4"
    request["media"].append(control)
    if adapter:
        request["settings"]["adapter"] = {"id": "character_swap_v1", "phase": [0.6, 1]}
        request["media"].insert(1, {"asset": "performance.mp4", "role": "reference", "modality": "video"})
    jsonschema.validate(request, SCHEMA)
    monkeypatch.setattr(request_v2, "_mask", lambda *a, **k: pytest.fail("unavailable control made a mask claim"))
    with pytest.raises(H3RequestError) as caught:
        normalize_request(request)
    row = LIMITS["control"]
    message = str(caught.value)
    assert f"media[{len(request['media']) - 1}].role control is unavailable" in message
    assert control["params"]["type"] in message
    assert "supported control types: none" in message
    assert row["reason"] in message
    assert row["source_ref"] in message
    assert row["fix"] in message


def test_control_unknown_type_refusal_lists_the_supported_table():
    request = _request()
    request["media"] = [{"asset": "pose.mp4", "role": "control", "modality": "video",
                         "params": {"type": "not-a-pinned-control"}}]
    with pytest.raises(H3RequestError) as caught:
        normalize_request(request)
    assert "media[0].params.type 'not-a-pinned-control'" in str(caught.value)
    assert "supported control types: none" in str(caught.value)
    assert LIMITS["control"]["reason"] in str(caught.value)


@pytest.mark.parametrize("role", ["reference", "timeline"])
@pytest.mark.parametrize("field,value", [
    ("strength", 0.8), ("phase", [0, 0.6]),
    ("mask", {"full_frame": True}), ("params", {"type": "pose"}),
])
def test_control_fields_are_not_silently_accepted_on_other_roles(role, field, value):
    request = _request()
    request["media"][0].update(role=role, **{field: value})
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(request, SCHEMA)
    with pytest.raises(H3RequestError, match="unsupported field"):
        normalize_request(request)


def test_control_without_video_refuses_even_with_mask_and_source():
    request = _request()
    request["media"] = [{"role": "control", "mask": {"full_frame": True},
                         "params": {"type": "pose", "source": "source.mp4"}}]
    with pytest.raises(H3RequestError) as caught:
        normalize_request(request)
    assert "media[0].asset" in str(caught.value)
    assert "control video is required" in str(caught.value)
