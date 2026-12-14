from pathlib import Path
import json

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import _v1_native_settings, compile_preparation
from astrid.packs.h3_av.shared.generation import PIKA_REF2VA_FILENAME
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.request_v2 import H3RequestError, _settings
from vibecomfy.security.provenance import Provenance
from vibecomfy.workflow_bundle import load_bundle

ROOT = Path(__file__).resolve().parents[3]


def test_choice_defaults_and_refusals():
    defaults = _settings({})
    assert defaults['turbo'] == {'enabled': True, 'lora': 'pika_flex_8step', 'strength': 1.0}
    assert [defaults[k] for k in ('steps', 'sampler', 'scheduler', 'cfg', 'video_shift', 'audio_shift')] == [8, 'res_multistep', 'simple', 1.0, 12.0, 3.0]
    override = _settings({'steps': 7, 'sampler': 'euler', 'video_shift': 10, 'audio_shift': 2, 'guidance': 0.7})
    assert [override[k] for k in ('steps', 'sampler', 'video_shift', 'audio_shift')] == [7, 'euler', 10, 2]
    assert override['turbo']['strength'] == 0.7
    with pytest.raises(H3RequestError, match='unknown.*absent'):
        _settings({'turbo': {'lora': 'absent'}})
    with pytest.raises(H3RequestError, match='lightx2v_8step.*no matching variant'):
        _settings({'turbo': {'lora': 'lightx2v_8step'}})
    with pytest.raises(H3RequestError, match='pika_flex_8step.*no matching variant'):
        _settings({'model': 'other-model'})
    assert _v1_native_settings({'guidance': 0.9})['turbo']['strength'] == 0.9
    with pytest.raises(H3RequestError, match='lightx2v_8step.*no matching variant'):
        _v1_native_settings({'turbo_lora': 'lightx2v_8step'})
    with pytest.raises(H3RequestError, match='settings.cfg'):
        _settings({'cfg': 2})


@pytest.mark.parametrize('source', ['native_h3_continuation', 'native_h3_continuation_refs'])
def test_continuation_emits_selected_asset_and_settings(tmp_path, valid_h3_av_source, source):
    rows = json.loads((ROOT / 'astrid/packs/runpod/models.lock.json').read_text())['models']
    locked = {row["destination"]: row for row in rows}
    settings = {"sampler": "euler", "video_shift": 9, "audio_shift": 2, "turbo": {"strength": 0.7}}
    media = [{"id": "prefix", "asset": "prefix", "role": "timeline", "modality": "video",
              "at": {"frame": 0}, "range": [0, 2]}]
    files = {"prefix": str(valid_h3_av_source)}
    with_ref = source == "native_h3_continuation_refs"
    if with_ref:
        reference = tmp_path / "look.png"
        Image.new("RGB", (32, 32), (32, 64, 128)).save(reference)
        files["look"] = str(reference)
        media.append({"id": "look", "asset": "look", "role": "reference", "modality": "image"})

    request = normalize_request({
        "version": 2, "prompt": "Continue the shot.", "duration": 3,
        "media": media, "settings": settings,
    })
    prepared = prepare_request(request, asset_map=files)
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert compiled["capabilities"]["reference_order"] == (["look"] if with_ref else [])
    workflow = load_bundle(
        compiled["workflow"]["workflow.py"]["path"], trust=Provenance.USER_CONFIRMED,
    ).workflow
    graph = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    assert graph["prefix_context"]["inputs"]["insert_frame"] == 0
    refs = {k: v for k, v in graph["target"]["inputs"].items() if k.startswith("ref_images.")}
    assert refs == ({"ref_images.ref_image_0": ["reference_0", 0]} if with_ref else {})
    assert graph["turbo_lora"]["inputs"]["lora_name"] == PIKA_REF2VA_FILENAME
    assert graph["turbo_lora"]["inputs"]["strength_model"] == 0.7
    assert graph["sampler"]["inputs"]["sampler_name"] == "euler"
    shift, = [node["inputs"] for node in graph.values() if node["class_type"] == "MiniMaxH3SigmaShift"]
    assert shift["shift_video"] == 9
    assert shift["shift_audio"] == 2
    loras = [r for r in workflow.requirements.models if r['subdir'] == 'loras']
    assert [r['name'] for r in loras] == [PIKA_REF2VA_FILENAME]
    assert loras[0]['sha256'] == locked['loras/' + PIKA_REF2VA_FILENAME]["sha256"]
