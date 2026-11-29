"""CPU contracts for the shared imported/native single-operation edit binder."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.spec import normalize_spec

CASES = json.loads((Path(__file__).parent / "fixtures/edit_binding.json").read_text())
SCHEMA = json.loads((Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/schemas/request.v2.json").read_text())


def _assets(tmp_path: Path) -> dict[str, str]:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source fixture; native GPU execution is not under test")
    mask = tmp_path / "mask.png"
    image = Image.new("L", (1024, 576), 0)
    image.paste(255, (8, 12, 40, 36))
    image.save(mask)
    result = {"source.mp4": str(source), "mask.png": str(mask)}
    for name, value in (("look.png", 64), ("other.png", 128)):
        path = tmp_path / name
        Image.new("RGB", (32, 32), (value, value, value)).save(path)
        result[name] = str(path)
    return result


def _compile(raw: dict, tmp_path: Path, assets: dict[str, str], name: str):
    from vibecomfy.cli_loader import load_workflow_any

    preparation = prepare_request(normalize_request(raw), asset_map=assets)
    manifest = compile_preparation(preparation, out_dir=tmp_path / name)
    workflow = load_workflow_any(manifest["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=manifest["workflow_inputs"])
    return manifest, api


def _node(api: dict, class_type: str) -> dict:
    nodes = [row for row in api.values() if row["class_type"] == class_type]
    assert len(nodes) == 1
    return nodes[0]["inputs"]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_imported_v1_and_v2_use_the_same_native_lowering(case, tmp_path, monkeypatch):
    compiler = importlib.import_module("astrid.packs.h3_av.shared.compile")

    def legacy_route(*args, **kwargs):
        pytest.fail("an edit reached the legacy compiler")

    monkeypatch.setattr(compiler, "_compile_lanpaint", legacy_route)
    assets = _assets(tmp_path)
    assert normalize_request(case["v1"]).canonical == normalize_request(case["v2"]).canonical
    compiled = [_compile(case[f"v{version}"], tmp_path, assets, f"v{version}") for version in (1, 2)]
    for manifest, api in compiled:
        edit = _node(api, "H3V2VGranularFractionalDenoise")
        assert (edit["mode"], edit["crop"], edit["audio_strength"], edit["outside_strength"]) == ("spatial", "disabled", 0, 0)
        assert _node(api, "RandomNoise")["noise_seed"] == 123456789
        assert not any("LanPaint" in row["class_type"] for row in api.values())
        fitted_source = api[edit["source_frames"][0]]
        assert fitted_source["class_type"] == "ImageBatch"
        source = api[fitted_source["inputs"]["image1"][0]]
        assert source["inputs"]["start_time"] == 2
        assert source["inputs"]["frame_load_cap"] == 96
        mask = api[edit["source_mask"][0]]
        assert mask["inputs"]["channel"] == "red"
        if mask["class_type"] == "ImageToMask":
            fitted_mask = api[mask["inputs"]["image"][0]]
            assert fitted_mask["class_type"] == "ImageBatch"
            loader = api[fitted_mask["inputs"]["image1"][0]]
            assert loader["class_type"] == "VHS_LoadVideoFFmpeg"
            assert loader["inputs"]["frame_load_cap"] == 96
            assert loader["inputs"]["start_time"] == 0
            preserve = api[fitted_mask["inputs"]["image2"][0]]
            assert preserve["class_type"] == "EmptyImage"
            assert preserve["inputs"]["color"] == 0
            assert preserve["inputs"]["batch_size"] == 11
        else:
            assert mask["class_type"] == "LoadImageMask"
        assert manifest["capabilities"]["reference_order"] == ["look.png"]
    # API identities and sealed input contents agree across compatibility import.
    assert compiled[0][1] == compiled[1][1]
    assert compiled[0][0]["managed_assets"]["sha256"] == compiled[1][0]["managed_assets"]["sha256"]


def test_static_mask_is_the_canonical_b2_raster(tmp_path):
    from astrid.packs.h3_av.shared.static_regions import resolve_static_region

    assets = _assets(tmp_path)
    request = normalize_request(CASES[2]["v2"])
    manifest, api = _compile(CASES[2]["v2"], tmp_path, assets, "compiled")
    expected = resolve_static_region(request.canonical.regions[0], width=1024, height=576,
                                     assets=assets, polarity="black_preserve_white_edit")
    row = next(row for row in manifest["managed_assets"]["manifest"]["assets"] if row["binding"] == "mask_0")
    with zipfile.ZipFile(manifest["managed_assets"]["path"]) as archive:
        assert archive.read(row["member"]) == expected.mask_png
    assert _node(api, "LoadImageMask")["channel"] == "red"


@pytest.mark.ffmpeg
def test_partial_interval_mask_is_black_outside_and_repeatable(tmp_path):
    assets = _assets(tmp_path)
    raw = CASES[3]["v2"]
    first, api = _compile(raw, tmp_path, assets, "first")
    second, _ = _compile(raw, tmp_path, assets, "second")
    assert first["compilation_digest"] == second["compilation_digest"]
    assert first["managed_assets"]["sha256"] == second["managed_assets"]["sha256"]
    path = tmp_path / "first/bounded-mask.mkv"
    with Image.open(assets["mask.png"]) as image:
        expected = image.convert("RGB").tobytes()
    # Decode one hash per actual frame. The shared composition iterator's
    # trim/setpts filter can make ffmpeg infer 25 fps and duplicate 24 fps mask
    # frames; passthrough keeps this compiler contract about frame identity.
    decoded = subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(path), "-vf", "format=gbrp,format=rgb24",
        "-fps_mode", "passthrough", "-an", "-pix_fmt", "rgb24", "-f", "framehash",
        "-hash", "sha256", "-",
    ], check=True, capture_output=True, text=True, timeout=30)
    rows = [line.split(",") for line in decoded.stdout.splitlines() if line and not line.startswith("#")]
    assert len(rows) == 96
    assert all(int(row[-2]) == 1024 * 576 * 3 for row in rows)
    observed = [bytes.fromhex(row[-1].strip()) for row in rows]
    black = hashlib.sha256(bytes(1024 * 576 * 3)).digest()
    white = hashlib.sha256(expected).digest()
    assert observed == [black] * 24 + [white] * 48 + [black] * 24
    assert _node(api, "ImageToMask")["channel"] == "red"


@pytest.mark.parametrize("strength", [0, 0.5, 1])
@pytest.mark.parametrize("guides", [["other", "look"], [], None])
def test_per_operation_strength_seed_and_selected_reference_order(tmp_path, strength, guides):
    raw = copy.deepcopy(CASES[2]["v2"])
    raw["media"].append({"id": "other", "asset": "other.png", "role": "reference", "modality": "image"})
    edit = raw["media"][0]["edit"][0]
    edit.update(strength=strength, seed=0)
    if guides is not None:
        edit["guides"] = guides
    raw["settings"] = {"seed": 99}
    jsonschema.validate(raw, SCHEMA)
    canonical = normalize_request(raw).canonical
    assert canonical.ops[0].strength == strength
    assert canonical.ops[0].seed == 0
    manifest, api = _compile(raw, tmp_path, _assets(tmp_path), "compiled")
    assert _node(api, "H3V2VGranularFractionalDenoise")["inside_strength"] == strength
    assert _node(api, "RandomNoise")["noise_seed"] == 0
    expected = ["other.png", "look.png"] if guides else ([] if guides == [] else ["look.png", "other.png"])
    assert manifest["capabilities"]["reference_order"] == expected
    target = _node(api, "MiniMaxH3ReferenceToVideo")
    ports = [target[key] for key in target if key.startswith("ref_images.")]
    assert len(ports) == len(expected)
    for index, port in enumerate(ports):
        assert api[port[0]]["inputs"]["image"] == manifest["workflow_inputs"][f"reference_{index}"]


@pytest.mark.parametrize("control,value", [
    ("strength", -0.01), ("strength", 1.01), ("strength", float("nan")),
    ("strength", True), ("seed", -1), ("seed", 2**64), ("seed", True),
])
def test_unsupported_operation_controls_fail_closed(control, value):
    raw = copy.deepcopy(CASES[2]["v2"])
    raw["media"][0]["edit"][0][control] = value
    with pytest.raises(H3RequestError):
        normalize_request(raw)
    spec = normalize_request(CASES[2]["v2"]).canonical
    with pytest.raises(H3RequestError):
        normalize_spec(replace(spec, ops=(replace(spec.ops[0], **{control: value}),)))


@pytest.mark.parametrize("mutation", ["multiple", "polygon", "preserve-control"])
def test_unsupported_edits_fail_before_any_legacy_route(tmp_path, monkeypatch, mutation):
    compiler = importlib.import_module("astrid.packs.h3_av.shared.compile")
    monkeypatch.setattr(compiler, "_compile_lanpaint", lambda *a, **kw: pytest.fail("legacy route reached"))
    raw = copy.deepcopy(CASES[2]["v2"])
    edits = raw["media"][0]["edit"]
    if mutation == "multiple":
        edits[0]["during"] = [0, 2]
        edits.append({**edits[0], "during": [2, 4], "seed": 17})
    elif mutation == "polygon":
        edits[0]["mask"] = {"polygon": [[0, 0], [20, 0], [20, 20]]}
    else:
        edits[0].update(action="preserve", seed=1)
    with pytest.raises((H3RequestError, CompilationError)):
        _compile(raw, tmp_path, _assets(tmp_path), "rejected")


def test_audio_edit_binds_time_mask_to_native_v2v(tmp_path, monkeypatch):
    compiler = importlib.import_module("astrid.packs.h3_av.shared.compile")
    monkeypatch.setattr(compiler, "_compile_lanpaint", lambda *a, **kw: pytest.fail("legacy route reached"))
    raw = copy.deepcopy(CASES[2]["v2"])
    raw["media"][0]["edit"].append({"stream": "audio", "during": [0, 4]})
    assets = _assets(tmp_path)
    source = Path(assets["source.mp4"])
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=size=1024x576:rate=24:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    manifest, api = _compile(raw, tmp_path, assets, "compiled-audio")
    assert "audio_time_mask" in manifest["workflow_inputs"]
    assert any(row["binding"] == "audio_time_mask" for row in manifest["managed_assets"]["manifest"]["assets"])
    v2v_id = next(node_id for node_id, row in api.items() if row["class_type"] == "H3V2VGranularFractionalDenoise")
    setter = _node(api, "MiniMaxH3SetAVNoiseMask")
    assert setter["latent"] == [v2v_id, 0]
    crop = api[setter["audio_mask"][0]]
    assert crop["class_type"] == "CropMask"
    image_to_mask = api[crop["inputs"]["mask"][0]]
    assert image_to_mask["class_type"] == "ImageToMask"
    loader = api[image_to_mask["inputs"]["image"][0]]
    assert loader["inputs"]["video"] == manifest["workflow_inputs"]["audio_time_mask"]


@pytest.mark.parametrize("control,value", [("strength", 0.5), ("seed", 17)])
@pytest.mark.parametrize("route", ["character_swap", "continuation"])
def test_per_operation_controls_fail_closed_on_other_native_routes(tmp_path, control, value, route):
    if route == "character_swap":
        from tests.packs.h3_av.test_character_swap import _files, _preparation, _request

        raw = _request(source=True)
        raw["media"][0]["edit"][0][control] = value
        preparation = _preparation(raw, _files(tmp_path, source=True))
        message = "character_swap_v1 does not bind per-operation strength or seed"
    else:
        raw = copy.deepcopy(CASES[2]["v2"])
        raw.update(continuation=True, duration=5)
        raw["media"][0]["edit"][0]["during"] = [4, 5]
        raw["media"][0]["edit"][0][control] = value
        preparation = prepare_request(normalize_request(raw), asset_map=_assets(tmp_path))
        message = "native-v2 continuation has no per-operation strength or seed binding"
    with pytest.raises(CompilationError, match=message):
        compile_preparation(preparation, out_dir=tmp_path / "rejected")


def test_reference_port_order_deduplicates_and_ignores_cross_modality_interleaving():
    from astrid.packs.h3_av.shared.compile import _reference_port_order

    modalities = {"a": "image", "b": "image", "v": "video"}
    order = _reference_port_order(("a", "v", "a", "b"), modalities)
    assert order == _reference_port_order(("v", "a", "b"), modalities)
    assert order == (("a", "b"), ("v",), ())
    assert order != _reference_port_order(("b", "a", "v"), modalities)


def test_selected_reference_occurrences_bind_once_in_first_use_order(tmp_path):
    from astrid.packs.h3_av.shared.compile import _conditioning_rows

    raw = copy.deepcopy(CASES[2]["v2"])
    raw["media"].append({"id": "other", "asset": "other.png", "role": "reference", "modality": "image"})
    request = normalize_request(raw)
    refs = [item for item in request.value["media"] if item["role"] == "reference"]
    first, second = (item["occurrence_id"] for item in refs)
    assets = {name: Path(path) for name, path in _assets(tmp_path).items()}
    rows, bindings = _conditioning_rows(request, assets, selected=(second, first, second))
    assert [row["occurrence"] for row in rows] == [second, first]
    assert [bindings[f"reference_{index}"].name for index in range(2)] == ["other.png", "look.png"]
