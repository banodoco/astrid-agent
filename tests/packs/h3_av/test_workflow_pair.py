"""Keep the archived H3 refs declaration, its constructor and the native port in parity.

The oracle is the archived capture (source SHA pinned below). The deleted
``native_h3_continuation_refs`` pair is not restored: its T2V and I2V / Custom
Keyframes selector arms are replaced by live generated-mode coverage, and its
node 935 Ref2V binding by the D5 distinction between the archived FL2V LoRA and
the native Pika Ref2VA LoRA. No LoRA equivalence is claimed.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from vibecomfy.security.provenance import Provenance
from vibecomfy.workflow_bundle import _semantic_edges, emit_bundle, load_bundle

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "workflows/seitanism_h3_av_extension/workflow.py"
ARCHIVE_SHA256 = "87a85563ab868d4202a3f37f02e30d4749b865bcf8b050f55991a6c980ca9fa4"
# The deleted pair selected this Ref2V LoRA on node 935; no supported caller does.
REF2V_LORA = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
FL2V_LORA = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
LORA_STRENGTH = 0.95
LOCK = ROOT / "astrid/packs/runpod/models.lock.json"
LOCK_ROW = "h3-pika-flex-turbo-8step-ref2va"
LOCK_REVISION = "dcacd93a50f714ba1cd61c7ca2cc5f65e9a1ec60"
LOCK_SHA256 = "dfe46d972408d1094053ff1f30c720bf16176ec334962009767ab0fff29e6de2"
EDGE_FIELDS = ("scope_path", "from_uid", "from_port", "to_uid", "to_port")
SELECTOR_INPUTS = ["start_mode", "generated_width", "generated_height", "source_width", "source_height"]
# link id, origin, origin slot, selector slot, socket type, selector input
FIRST_FRAME_CANVAS = (512, 288)
SELECTOR_LINKS = (
    (437, 1038, 0, 0, "STRING", "start_mode"),
    (375, 1024, 0, 1, "INT", "generated_width"),
    (376, 1024, 1, 2, "INT", "generated_height"),
    (166, 100, 1, 3, "INT", "source_width"),
    (167, 100, 2, 4, "INT", "source_height"),
)


def _declared_edges(bundle) -> set[tuple]:
    return {
        tuple(link["edge_ref"][field] for field in EDGE_FIELDS)
        for link in bundle.ui_sidecar["presentation"]["links"]
        if "edge_ref" in link
    }


def _round_trip(tmp_path: Path, source: Path, run_inputs: dict | None = None) -> dict:
    """Emit a loaded bundle elsewhere, reopen it and require digests and API parity."""
    bundle = load_bundle(source, trust=Provenance.USER_CONFIRMED)
    destination = tmp_path / "reissued" / source.name
    destination.parent.mkdir()
    shutil.copyfile(source.with_suffix(".vibe.json"), destination.with_suffix(".vibe.json"))
    api = bundle.workflow.compile("api", run_inputs=run_inputs)
    published = emit_bundle(bundle.workflow, destination, provenance=Provenance.AGENT_AUTHORED)
    reopened = load_bundle(destination, trust=Provenance.USER_CONFIRMED)
    assert published.semantic_digest == reopened.semantic_digest == bundle.semantic_digest
    assert reopened.semantic_digest == bundle.workflow.semantic_digest()
    assert published.ui_digest == reopened.ui_digest == bundle.ui_digest
    assert reopened.workflow.compile("api", run_inputs=run_inputs) == api
    return api


def _native_prefix_api(canvas: tuple[int, int] = (512, 288)):
    """Graph-only native continuation; no model weights or ComfyUI are loaded."""
    from astrid.packs.h3_av.shared.generation import build_prefix_continuation_workflow
    from tests.packs.h3_av.test_compile_generalized import _native_prefix_inputs

    inputs = _native_prefix_inputs()
    if canvas != (512, 288):
        inputs = replace(inputs, canvas={**inputs.canvas, "width": canvas[0], "height": canvas[1]})
    workflow = build_prefix_continuation_workflow(inputs)
    suffixes = {"video": ".mkv", "audio": ".wav", "image": ".png"}
    bindings = {name: name + suffixes[port.media_semantics]
                for name, port in workflow.inputs.items() if port.media_semantics}
    return workflow, workflow.compile("api", run_inputs=bindings), bindings


def _public_build(request: Path, out: Path) -> tuple[dict, dict, Path]:
    """Run the public Vibecomfy build hook and return its plan, compilation and bundle."""
    from astrid.core.generation.engine_facts import comfyui_facts

    path = ROOT / "astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py"
    spec = importlib.util.spec_from_file_location("h3_workflow_pair_hooks", path)
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    built = hooks.build({"request": str(request)}, {}, out, engine=comfyui_facts())
    compilation = json.loads((out / "h3/plan/compile/compilation.json").read_text())
    return built, compilation, Path(compilation["workflow"]["workflow.py"]["path"])


def _target(api: dict, class_type: str) -> tuple[str, dict]:
    """Return the single node of a class and its inputs."""
    found = [(uid, row["inputs"]) for uid, row in api.items() if row["class_type"] == class_type]
    assert len(found) == 1, found
    return found[0]


def test_declared_edges_match_constructor_output() -> None:
    # Use the canonical validator for every declared edge, including native
    # socket rosters. Do not reconstruct executable edges from presentation.
    assert hashlib.sha256(ARCHIVE.with_name("source.json").read_bytes()).hexdigest() == ARCHIVE_SHA256
    bundle = load_bundle(ARCHIVE, trust=Provenance.USER_CONFIRMED)
    # Reuse the canonical semantic projection so a missing declaration is
    # caught as well as a declared connection missing from Python.
    links = bundle.ui_sidecar["presentation"]["links"]
    declared_edges = _declared_edges(bundle)
    semantic_edges = _semantic_edges(bundle.workflow)
    assert declared_edges == semantic_edges
    assert len(declared_edges) == len(links) == 226
    api = bundle.workflow.compile("api")
    assert api["100"]["class_type"] == "MiniMaxH3CropTo32"
    assert api["972"]["class_type"] == "MiniMaxH3StartCanvasSelector"

    source = json.loads(ARCHIVE.with_name("source.json").read_text())
    selector = next(node for node in source["nodes"] if node["id"] == 972)
    assert [field["name"] for field in selector["inputs"]] == SELECTOR_INPUTS
    for link_id, origin, source_slot, target_slot, kind, field in SELECTOR_LINKS:
        assert [link_id, origin, source_slot, 972, target_slot, kind] in source["links"]
        assert selector["inputs"][target_slot]["name"] == field
        declared = next(link for link in links if link["id"] == link_id)
        assert declared["edge_ref"] == {
            "scope_path": "", "from_uid": str(origin), "from_port": source_slot,
            "to_uid": "972", "to_port": target_slot,
        }
        assert api["972"]["inputs"][field] == [str(origin), source_slot]
    assert api["1038"]["class_type"] == "MiniMaxH3AVStartModeParam"

    # Negative controls: an extra or retargeted declaration is not the graph.
    crop = next(link for link in links if link["id"] == 166)
    retained = tuple(crop["edge_ref"][field] for field in EDGE_FIELDS)
    assert retained in semantic_edges
    extra = declared_edges | {("", "100", 1, "972", 4)}
    retargeted = (declared_edges - {retained}) | {("", "100", 1, "972", 4)}
    assert len(extra) == len(semantic_edges) + 1 and len(extra ^ semantic_edges) == 1
    assert len(retargeted) == len(semantic_edges) and len(retargeted ^ semantic_edges) == 2
    for corrupted in (extra, retargeted):
        assert corrupted != semantic_edges
        with pytest.raises(AssertionError):
            assert corrupted == semantic_edges


def _existing_video(tmp_path: Path) -> None:
    api = _round_trip(tmp_path, ARCHIVE)
    # The upstream frontend mirrors Start into its cache-isolated parameter.
    assert api["980"]["class_type"] == "MiniMaxH3AVExtensionController"
    assert api["980"]["inputs"]["widget_0"] == "Existing Video"
    assert api["1038"]["class_type"] == "MiniMaxH3AVStartModeParam"
    assert api["1038"]["inputs"] == {"widget_0": "Existing Video"}
    canvas = api["972"]["inputs"]
    assert canvas["source_width"] == ["100", 1]
    assert canvas["source_height"] == ["100", 2]
    assert canvas["generated_width"] == ["1024", 0]
    assert canvas["generated_height"] == ["1024", 1]
    mode_node, mode_slot = canvas["start_mode"]
    assert mode_slot == 0
    assert api[mode_node]["class_type"] == "MiniMaxH3AVStartModeParam"
    assert api[mode_node]["inputs"]["widget_0"] == "Existing Video"

    # The native port measures the requested canvas itself and reads the raw
    # source frames and audio; it carries none of the captured start selectors.
    native = _native_prefix_api(canvas=(640, 352))[1]
    _, target = _target(native, "MiniMaxH3ReferenceToVideo")
    assert (target["width"], target["height"]) == (640, 352)
    source = native["99"]["inputs"]
    assert native["99"]["class_type"] == "VHS_LoadVideoFFmpeg"
    assert (source["custom_width"], source["custom_height"]) == (640, 352)
    context = native["prefix_context"]["inputs"]
    assert native["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    assert context["source_frames"] == ["99", 0]
    assert context["source_audio"] == ["99", 2]
    assert not {"MiniMaxH3StartCanvasSelector", "MiniMaxH3CropTo32", "ResolutionSelector",
                "MiniMaxH3AVStartModeParam"}.intersection(row["class_type"] for row in native.values())


def _text_only(tmp_path: Path) -> None:
    canvas = (640, 352)
    request = tmp_path / "text-only.json"
    request.write_text(json.dumps({"version": 2, "prompt": "A scene.", "duration": 6,
                                   "media": [], "output": {"size": list(canvas)}}))
    out = tmp_path / "text-only-build"
    built, compilation, emitted = _public_build(request, out)
    assert built["assets"] == {}
    preparation = json.loads((out / "h3/preparation.json").read_text())
    for rows in (built["plan"]["warnings"], preparation["warnings"]):
        assert any(row["limit"] == "text_only_documented_use"
                   and "outside the documented use" in row["message"] for row in rows)
    size = {"width": canvas[0], "height": canvas[1]}
    assert compilation["size"] == built["plan"]["size"] == size

    api = _round_trip(tmp_path, emitted, run_inputs=compilation["workflow_inputs"])
    _, target = _target(api, "MiniMaxH3ReferenceToVideo")
    assert (target["width"], target["height"]) == canvas
    sized = sorted((key, value) for row in api.values() for key, value in row["inputs"].items()
                   if key in ("width", "height"))
    assert sized == [("height", canvas[1]), ("width", canvas[0])]
    # Text-only generation binds no image: no loader, no guide and no image edge.
    classes = {row["class_type"] for row in api.values()}
    assert not {"LoadImage", "MiniMaxH3AddGuide", "MiniMaxH3ImageToVideo"}.intersection(classes)
    assert not [(uid, key, value) for uid, row in api.items() for key, value in row["inputs"].items()
                if key in ("image", "first_frame")]


def _first_frame(tmp_path: Path, references: int = 1):
    from PIL import Image

    from astrid.packs.h3_av.shared.compile import compile_job
    from astrid.packs.h3_av.shared.contributions import snapshot_for_job
    from astrid.packs.h3_av.shared.generation import LIMITS, native_runtime_requirements
    from astrid.packs.h3_av.shared.prepare import (
        _native_host_lock_identity,
        _native_model_pins,
        _native_workflow_sources,
        prepare_request,
    )
    from astrid.packs.h3_av.shared.request import normalize_request

    canvas = FIRST_FRAME_CANVAS
    tmp_path.mkdir(parents=True, exist_ok=True)
    assets = {}
    media = []
    for index in range(references):
        path = tmp_path / f"subject{index}.png"
        Image.new("RGB", (64, 64), "blue").save(path)
        assets[f"subject{index}"] = str(path)
        media.append({"id": f"subject{index}", "asset": f"subject{index}",
                      "role": "reference", "modality": "image"})
    guide = tmp_path / "guide.png"
    Image.new("RGB", (64, 64), "red").save(guide)
    assets["guide"] = str(guide)
    media.append({"id": "end", "asset": "guide", "role": "guide", "modality": "image", "at": {"frame": 3}})
    prepared = prepare_request(normalize_request({
        "version": 2, "duration": 1, "prompt": "A subject waves.", "output": {"size": list(canvas)},
        "media": media,
    }), asset_map=assets)
    job = prepared["job"]
    job["branches"] = [{"id": "first", "encoder": "FirstFrame"}]
    # This newly authored FirstFrame job is admitted before use, as in
    # test_compile_job_first_frame_branch_emits_bound_graph.
    pins = _native_model_pins(job)
    snapshot = snapshot_for_job(LIMITS, job, native_models=pins,
                                native_runtime=native_runtime_requirements(),
                                native_workflow_sources=_native_workflow_sources(job),
                                native_host_lock_identity=_native_host_lock_identity(pins))
    job["contribution_snapshot"] = {"document": snapshot.as_dict(), "digest": snapshot.digest}
    bindings = {key: prepared[key] for key in ("assets", "occurrence_bindings", "request_digest")}
    return compile_job(job, bindings, tmp_path / "compiled")


def _first_frame_graph(tmp_path: Path) -> None:
    result = _first_frame(tmp_path)
    api = _round_trip(tmp_path, Path(result["workflow"]["workflow.py"]["path"]),
                      run_inputs=result["workflow_inputs"])
    assert (result["size"]["width"], result["size"]["height"]) == FIRST_FRAME_CANVAS

    target_id, values = _target(api, "MiniMaxH3ImageToVideo")
    assert (values["width"], values["height"]) == FIRST_FRAME_CANVAS
    assert values["prompt"] == "A subject waves."
    assert values["first_frame"] == ["reference_0", 0]
    assert api["reference_0"]["class_type"] == "LoadImage"
    assert api["reference_0"]["inputs"]["image"] == result["workflow_inputs"]["reference_0"]

    guide_id, guide = _target(api, "MiniMaxH3AddGuide")
    assert guide["frame_idx"] == 3
    assert guide["image"] == ["guide_0", 0]
    assert api["guide_0"]["class_type"] == "LoadImage"
    assert api[guide["image"][0]]["inputs"]["image"] == result["workflow_inputs"]["guide_0"]
    assert guide["image"] != values["first_frame"]
    assert guide["positive"] == [target_id, 0]
    assert guide["latent"] == [target_id, 1]
    assert "audio_vae" not in guide
    _, guider = _target(api, "BasicGuider")
    assert guider["conditioning"] == [guide_id, 0]
    # A timed guide is soft conditioning. No exact keyframe is promised.
    assert "timed guides are soft conditioning; live adherence is untested" in result["limitations"]


@pytest.mark.parametrize("start", ["Existing Video", "T2V", "I2V / Custom Keyframes"])
def test_start_modes_preserve_canvas_edges_through_canonical_roundtrip(
    tmp_path: Path, start: str,
) -> None:
    if start == "Existing Video":
        _existing_video(tmp_path)
    elif start == "T2V":
        _text_only(tmp_path)
    else:
        _first_frame_graph(tmp_path)
        # Negative controls: the first-frame branch needs exactly one reference.
        for count in (0, 2):
            with pytest.raises(ValueError, match="exactly one image"):
                _first_frame(tmp_path / f"negative-{count}", references=count)


def _assert_archive_lora(api: dict) -> None:
    assert api["935"]["class_type"] == "LoraLoaderModelOnly"
    assert api["935"]["inputs"] == {"lora_name": FL2V_LORA, "strength_model": LORA_STRENGTH,
                                    "model": ["988", 0]}
    assert api["1"]["class_type"] == "UNETLoader"
    assert api["988"]["class_type"] == "ModelAttentionBackend"
    assert api["988"]["inputs"]["model"] == ["1", 0]
    assert api["5"]["class_type"] == "MiniMaxH3SigmaShift"
    assert api["5"]["inputs"]["model"] == ["935", 0]


def _assert_native_lora(api: dict) -> None:
    from astrid.packs.h3_av.shared.generation import PIKA_REF2VA_FILENAME

    assert api["turbo_lora"]["class_type"] == "LoraLoaderModelOnly"
    assert api["turbo_lora"]["inputs"] == {"lora_name": PIKA_REF2VA_FILENAME,
                                           "strength_model": LORA_STRENGTH, "model": ["5", 0]}
    assert api["model"]["class_type"] == "UNETLoader"
    assert api["5"]["class_type"] == "ModelAttentionBackend"
    assert api["5"]["inputs"]["model"] == ["model", 0]
    assert api["6"]["class_type"] == "MiniMaxH3SigmaShift"
    assert api["6"]["inputs"]["model"] == ["turbo_lora", 0]


def _assert_lock_row(row: dict) -> None:
    from astrid.packs.h3_av.shared.generation import PIKA_REF2VA_FILENAME

    assert row["repository"] == "Pika-Labs/Pika-H3-Flex-Turbo-LoRA"
    assert row["revision"] == LOCK_REVISION
    assert row["sha256"] == LOCK_SHA256
    assert row["path"] == PIKA_REF2VA_FILENAME
    assert row["destination"] == f"loras/{PIKA_REF2VA_FILENAME}"


def _assert_asset_matches_lock(asset: dict, row: dict) -> None:
    assert asset["name"] == row["path"]
    assert (asset["sha256"], asset["hf_revision"], asset["subdir"]) == (row["sha256"], row["revision"], "loras")
    assert asset["url"] == f"https://huggingface.co/{row['repository']}/resolve/{row['revision']}/{row['path']}"


def test_ref2va_uses_ref2v_lora_in_source_and_canonical_pair(tmp_path: Path) -> None:
    from astrid.packs.h3_av.shared.generation import PIKA_REF2VA_FILENAME

    assert len({REF2V_LORA, FL2V_LORA, PIKA_REF2VA_FILENAME}) == 3
    bundle = load_bundle(ARCHIVE, trust=Provenance.USER_CONFIRMED)
    api = bundle.workflow.compile("api")
    _assert_archive_lora(api)

    source = json.loads(ARCHIVE.with_name("source.json").read_text())
    lora = next(node for node in source["nodes"] if node["id"] == 935)
    assert lora["type"] == "LoraLoaderModelOnly"
    assert lora["widgets_values_named"] == {"lora_name": FL2V_LORA, "strength_model": LORA_STRENGTH}
    assert lora["widgets_values"] == [FL2V_LORA, LORA_STRENGTH]
    assert [213, 988, 0, 935, 0, "MODEL"] in source["links"]
    assert [5, 935, 0, 5, 0, "MODEL"] in source["links"]

    destination = tmp_path / "workflow.py"
    shutil.copyfile(ARCHIVE.with_suffix(".vibe.json"), destination.with_suffix(".vibe.json"))
    emitted = emit_bundle(bundle.workflow, destination, provenance=Provenance.AGENT_AUTHORED)
    reopened = load_bundle(destination, trust=Provenance.USER_CONFIRMED)
    _assert_archive_lora(emitted.workflow.compile("api"))
    _assert_archive_lora(reopened.workflow.compile("api"))
    assert emitted.semantic_digest == reopened.semantic_digest == bundle.semantic_digest

    # D5: the native port selects the Pika Ref2VA LoRA at the same strength.
    # The LoRAs are distinct weights; no equivalence is claimed.
    workflow, native, bindings = _native_prefix_api()
    _assert_native_lora(native)
    assert native["turbo_lora"]["inputs"]["strength_model"] == api["935"]["inputs"]["strength_model"]
    assert PIKA_REF2VA_FILENAME not in {REF2V_LORA, FL2V_LORA}
    row = next(row for row in json.loads(LOCK.read_text())["models"] if row["name"] == LOCK_ROW)
    _assert_lock_row(row)
    asset = next(item for item in workflow.metadata["model_assets"] if item["name"] == PIKA_REF2VA_FILENAME)
    _assert_asset_matches_lock(asset, row)

    destination = tmp_path / "native" / "workflow.py"
    destination.parent.mkdir()
    emitted = emit_bundle(workflow, destination, provenance=Provenance.AGENT_AUTHORED)
    reopened = load_bundle(destination, trust=Provenance.USER_CONFIRMED)
    _assert_native_lora(reopened.workflow.compile("api", run_inputs=bindings))
    assert emitted.semantic_digest == reopened.semantic_digest == workflow.semantic_digest()
    assert emitted.ui_digest == reopened.ui_digest

    # Negative controls: a changed weight or strength is not the pinned LoRA.
    for field, value in (("lora_name", REF2V_LORA), ("lora_name", PIKA_REF2VA_FILENAME),
                         ("strength_model", 1.0), ("model", ["1", 0])):
        mutated = deepcopy(api)
        mutated["935"]["inputs"][field] = value
        with pytest.raises(AssertionError):
            _assert_archive_lora(mutated)
    for field, value in (("lora_name", REF2V_LORA), ("lora_name", FL2V_LORA),
                         ("strength_model", 1.0), ("model", ["model", 0])):
        mutated = deepcopy(native)
        mutated["turbo_lora"]["inputs"][field] = value
        with pytest.raises(AssertionError):
            _assert_native_lora(mutated)
    for field, value in (("sha256", "0" * 64), ("revision", "0" * 40), ("path", FL2V_LORA)):
        with pytest.raises(AssertionError):
            _assert_lock_row({**row, field: value})
    for field, value in (("sha256", "0" * 64), ("hf_revision", "0" * 40),
                         ("name", FL2V_LORA), ("url", "https://example.invalid/ref2va.safetensors")):
        with pytest.raises(AssertionError):
            _assert_asset_matches_lock({**asset, field: value}, row)
