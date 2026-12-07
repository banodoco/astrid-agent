from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from astrid.packs.h3_av.shared import engine_facts
from astrid.packs.h3_av.shared.compile import compile_preparation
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
    with pytest.raises(H3RequestError, match='settings.cfg'):
        _settings({'cfg': 2})


@pytest.mark.parametrize('arrangement', ['context', 'canvas'])
def test_prefix_continuation_emits_selected_asset_and_settings(tmp_path, monkeypatch, arrangement):
    """Both native prefix routes bind the selected Turbo LoRA, sampler and shifts."""
    from tests.packs.h3_av.test_real_media_preflight import _ffmpeg

    rows = json.loads((ROOT / 'astrid/packs/runpod/models.lock.json').read_text())['models']
    locked = {r['destination']: SimpleNamespace(**r) for r in rows}
    host = engine_facts.facts()
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'locked_models': lambda: locked}))
    source = tmp_path / 'source.mkv'
    _ffmpeg('-f', 'lavfi', '-i', 'color=c=blue:s=1024x576:r=24', '-f', 'lavfi', '-i', 'sine=sample_rate=48000',
            '-frames:v', '96', '-t', '4', '-c:v', 'ffv1', '-c:a', 'pcm_s16le', '-ac', '2', str(source))
    # A whole-timeline audio regeneration keeps no prefix PCM, so it samples the full canvas.
    edits = [] if arrangement == 'context' else [{'stream': 'audio', 'during': [0, 5], 'action': 'generate'}]
    request = normalize_request({
        'version': 2, 'duration': 5, 'prompt': 'Continue the shot.',
        'media': [{'id': 'source', 'asset': 'source', 'role': 'timeline', 'modality': 'video',
                   'at': {'frame': 0}, 'range': [0, 2], 'edit': edits}],
        'settings': {'sampler': 'euler', 'video_shift': 9, 'audio_shift': 2, 'turbo': {'strength': 0.7}},
    })
    compiled = compile_preparation(prepare_request(request, asset_map={'source': str(source)}), out_dir=tmp_path / 'out')
    assert ('continuation_timing' in compiled) is (arrangement == 'context')
    workflow = load_bundle(compiled['workflow']['workflow.py']['path'], trust=Provenance.USER_CONFIRMED).workflow
    graph = workflow.compile('api', run_inputs=compiled['workflow_inputs'])
    assert graph['turbo_lora']['inputs']['lora_name'] == PIKA_REF2VA_FILENAME
    assert graph['turbo_lora']['inputs']['strength_model'] == 0.7
    assert graph['sampler']['inputs']['sampler_name'] == 'euler'
    (shift,) = [node for node in graph.values() if node['class_type'] == 'MiniMaxH3SigmaShift']
    assert shift['inputs']['shift_video'] == 9
    assert shift['inputs']['shift_audio'] == 2
    loras = [r for r in workflow.requirements.models if r['subdir'] == 'loras']
    assert [r['name'] for r in loras] == [PIKA_REF2VA_FILENAME]
    assert loras[0]['sha256'] == locked['loras/' + PIKA_REF2VA_FILENAME].sha256
