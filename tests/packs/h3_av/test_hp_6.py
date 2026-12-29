"""HP-6: per-pass provenance, and kept content owned by the source on the world clock."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared import take
from astrid.packs.h3_av.shared.compose import (
    CompositionError,
    build_pass_receipt,
    check_pass_rows,
    compose_candidate,
    pass_receipt_rows,
    restore_world_clock,
)
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.timing import SampledClock, hold_map_frame_map
from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate, verify_world_ownership
from tests.packs.h3_av.test_verify_fail_closed import media_ownership

REPO = Path(__file__).resolve().parents[3]
SOURCE_SHA = "ab" * 32
PIN = "cd" * 20
WORLD = 8
KEPT = [0, 1, 2, 6]
KEPT_SAMPLES = [[8, 24], [40, 48]]
CHANNELS = 2


def _clock():
    # A stretch: frame 1 is held twice, and one padding slot follows the last frame.
    holds = [1, 2, 1, 1, 1, 1, 1, 1]
    return SampledClock.from_frame_map([*hold_map_frame_map(holds, path='fixture'), WORLD - 1],
                                       canvas_frames=WORLD, padding_frames=1, path='fixture')


def _source_frames():
    return [bytes([10 + frame]) * 12 for frame in range(WORLD)]


def _source_samples():
    return bytes((index * 7 + 3) % 256 for index in range(64 * CHANNELS * 2))


def _pass_outputs(clock, source):
    """The final pass's sampled frames: generated everywhere, kept slots corrupted."""
    frames = [bytes([200 + slot]) * 12 for slot in range(len(clock.reads))]
    samples = bytearray(b'\x55' * len(_source_samples()))
    return frames, bytes(samples)


def _restore(**changes):
    clock = _clock()
    source = _source_frames()
    frames, samples = _pass_outputs(clock, source)
    arguments = dict(clock=clock, picks=clock.recovery(path='fixture'), pass_frames=frames, source_frames=source,
                     kept_frames=KEPT, pass_samples=samples, source_samples=_source_samples(),
                     kept_samples=KEPT_SAMPLES, channels=CHANNELS)
    arguments.update(changes)
    return clock, source, frames, restore_world_clock(**arguments)


def _records():
    return [{'id': 'pass-1', 'init': None, 'sampling': {'seed': 11, 'steps': 8, 'sampler': 'euler'},
             'overrides': [], 'providers': []},
            {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'},
             'sampling': {'seed': 12, 'steps': 4, 'sampler': 'euler'}, 'overrides': ['steps'], 'providers': []}]


def _transform(provider='mainodes.time_smear', time_map='emits', exactness='exact'):
    return {'provider': provider, 'wire_type': 'IMAGE', 'at': 'after_decode', 'time_map': time_map,
            'exactness': exactness, 'pin': PIN}


def _rows():
    return pass_receipt_rows(_records(), source_sha256=SOURCE_SHA,
                             transforms={'pass-1': [_transform()], 'pass-2': [_transform('mainodes.recover', 'inverts')]})


def test_kept_pixels_and_samples_are_restored_from_the_source_after_the_inverse():
    clock, source, frames, composed = _restore()
    picks = clock.recovery(path='fixture')
    assert len(composed.frames) == WORLD == clock.delivered_length
    for frame in range(WORLD):
        expected = source[frame] if frame in KEPT else frames[picks[frame]]
        assert composed.frames[frame] == expected
    # the corrupted intermediate pixel in every kept position never reaches delivery
    assert all(composed.frames[frame] == source[frame] != frames[picks[frame]] for frame in KEPT)
    width = CHANNELS * 2
    original, output = _source_samples(), composed.samples
    assert len(output) == len(original)
    for index in range(64):
        kept = any(a <= index < b for a, b in KEPT_SAMPLES)
        piece = slice(index * width, (index + 1) * width)
        assert output[piece] == (original[piece] if kept else b'\x55' * width)
    assert [run['owner'] for run in composed.ownership['video'] + composed.ownership['audio']] == ['source'] * 4
    assert [run['frames'] for run in composed.ownership['video']] == [[0, 3], [6, 7]]


def test_a_stretch_recovers_exact_frames_and_samples_that_verify_against_the_source():
    clock, source, frames, composed = _restore()
    proof = verify_world_ownership(composed.ownership, source_frames=source, final_frames=composed.frames,
                                   source_samples=_source_samples(), final_samples=composed.samples)
    assert proof == {'status': 'source_owned_byte_identical', 'owner': 'source',
                     'video': [[0, 3], [6, 7]], 'audio': KEPT_SAMPLES}


def test_pass_output_pixels_never_satisfy_exactness():
    clock, source, frames, composed = _restore()
    ownership = copy.deepcopy(composed.ownership)
    # a kept frame that came from a pass output fails even by one byte
    forged = list(composed.frames)
    forged[1] = frames[clock.recovery(path='fixture')[1]]
    with pytest.raises(VerificationError, match='kept frame 1 is not byte-identical to the source'):
        verify_world_ownership(ownership, source_frames=source, final_frames=forged,
                               source_samples=_source_samples(), final_samples=composed.samples)
    # a corrupted kept sample fails too
    broken = bytearray(composed.samples)
    broken[9 * CHANNELS * 2] ^= 1
    with pytest.raises(VerificationError, match=r'kept samples \[8, 24\] are not byte-identical'):
        verify_world_ownership(ownership, source_frames=source, final_frames=composed.frames,
                               source_samples=_source_samples(), final_samples=bytes(broken))
    # a pass named as owner is refused even when its bytes equal the source's
    ownership['video'][0]['owner'] = 'pass:pass-2'
    with pytest.raises(VerificationError, match='only the source can own a kept span'):
        verify_world_ownership(ownership, source_frames=source, final_frames=composed.frames)
    # the recorded digest must be reproduced from the source, not from what was delivered
    ownership = copy.deepcopy(composed.ownership)
    ownership['video'][0]['sha256'] = '0' * 64
    with pytest.raises(VerificationError, match='do not match the source digest'):
        verify_world_ownership(ownership, source_frames=source, final_frames=composed.frames,
                               source_samples=_source_samples(), final_samples=composed.samples)


def test_a_delivered_container_may_round_a_sample_by_one_step_and_no_more():
    clock, source, frames, composed = _restore()
    samples = bytearray(composed.samples)
    samples[8 * CHANNELS * 2] ^= 1  # kept sample 8 moves by one step
    proof = verify_world_ownership(composed.ownership, source_frames=source, final_frames=composed.frames,
                                   source_samples=_source_samples(), final_samples=bytes(samples), sample_tolerance=1)
    assert proof['audio'] == KEPT_SAMPLES
    samples[8 * CHANNELS * 2] ^= 3
    with pytest.raises(VerificationError, match=r'kept samples \[8, 24\] are not byte-identical'):
        verify_world_ownership(composed.ownership, source_frames=source, final_frames=composed.frames,
                               source_samples=_source_samples(), final_samples=bytes(samples), sample_tolerance=1)


def test_restoration_follows_a_checked_inverse_and_a_whole_world_clock():
    clock = _clock()
    picks = list(clock.recovery(path='fixture'))
    with pytest.raises(CompositionError, match='slot'):
        _restore(picks=[*picks[:-1], picks[-1] + 1])
    with pytest.raises(CompositionError, match='inverse length'):
        _restore(picks=picks[:-1])
    with pytest.raises(CompositionError, match='kept frames must be integer world frames'):
        _restore(kept_frames=[WORLD])
    with pytest.raises(CompositionError, match='disjoint'):
        _restore(kept_samples=[[8, 24], [20, 30]])
    with pytest.raises(CompositionError, match='both the source and the final pass samples'):
        _restore(pass_samples=None)


def test_pass_rows_carry_seed_settings_inputs_transforms_and_pins():
    rows = _rows()
    assert [row['id'] for row in rows] == ['pass-1', 'pass-2']
    assert rows[0]['seed'] == 11 and rows[1]['seed'] == 12
    assert rows[1]['settings'] == {'steps': 4, 'sampler': 'euler'}
    assert rows[0]['inputs'] == [{'role': 'canvas', 'owner': 'source', 'sha256': SOURCE_SHA}]
    assert rows[1]['inputs'] == [{'role': 'init', 'owner': 'pass:pass-1', 'output': 'decoded'}]
    assert rows[1]['transforms'][0]['time_map'] == 'inverts' and rows[1]['transforms'][0]['pin'] == PIN
    assert check_pass_rows(rows) is rows


def test_pass_rows_refuse_edits_missing_pins_and_forward_inputs():
    rows = _rows()
    edited = copy.deepcopy(rows)
    edited[0]['seed'] = 99
    with pytest.raises(CompositionError, match='digest does not match'):
        check_pass_rows(edited)
    with pytest.raises(CompositionError, match='pinned provider'):
        pass_receipt_rows(_records(), source_sha256=SOURCE_SHA,
                          transforms={'pass-1': [{**_transform(), 'pin': 'main'}]})
    forward = _records()
    forward[0]['init'] = {'pass': 'pass-2', 'output': 'latent'}
    with pytest.raises(CompositionError, match='earlier pass'):
        pass_receipt_rows(forward, source_sha256=SOURCE_SHA)
    with pytest.raises(CompositionError, match='unknown passes'):
        pass_receipt_rows(_records(), source_sha256=SOURCE_SHA, transforms={'pass-9': []})
    with pytest.raises(CompositionError, match='seed'):
        pass_receipt_rows([{'id': 'p', 'sampling': {}}], source_sha256=SOURCE_SHA)


# -- the receipt through composition, verification and a fresh read ----------

def _av(path: Path, *, color: str, freq: int, seconds: int) -> None:
    subprocess.run(
        ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', f'color=c={color}:s=1024x576:r=24',
         '-f', 'lavfi', '-i', f'sine=frequency={freq}:sample_rate=48000', '-t', str(seconds),
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path)], check=True)


def _request():
    return normalize_request({
        'version': 2, 'duration': 2, 'prompt': 'preserve the protected source',
        'media': [{'id': 'source', 'asset': 'source', 'role': 'timeline', 'modality': 'video',
                   'at': {'frame': 0}, 'range': [0, 1],
                   'edit': [{'stream': 'video', 'during': [1, 2], 'mask': {'full_frame': True}},
                            {'stream': 'audio', 'during': [1, 2]}]}]})


@pytest.mark.ffmpeg
def test_a_two_pass_receipt_round_trips_through_a_fresh_sdk_read_without_the_graph(tmp_path: Path):
    source, generated = tmp_path / 'source.mp4', tmp_path / 'generated.mp4'
    _av(source, color='blue', freq=440, seconds=1)
    _av(generated, color='red', freq=880, seconds=2)
    preparation = prepare_request(_request(), asset_map={'source': str(source)})
    import hashlib
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    rows = pass_receipt_rows(_records(), source_sha256=source_sha,
                             transforms={'pass-1': [_transform()], 'pass-2': [_transform('mainodes.recover', 'inverts')]})
    composition = compose_candidate(preparation=preparation, generated=generated, source=source,
                                    out_dir=tmp_path / 'composition')
    # the ownership is computed from this round trip's own source and delivered media
    ownership = media_ownership(source, Path(composition['candidate']['path']))
    assert ownership['frames'] == 48 and ownership['video'][0]['frames'] == [0, 24]
    pass_receipt = build_pass_receipt(rows, ownership)
    composition['pass_receipt'] = pass_receipt
    verification = verify_candidate(preparation=preparation, composition=composition, source=source)
    assert verification['status'] == 'verified' and verification['pass_receipt'] == pass_receipt

    selected = take.take_range(composition, lead_in='drop', media_duration=2.0)
    receipt = take.build_receipt(verification=verification, composition=composition, selected_range=selected)
    path = take.write_receipt(tmp_path, receipt)

    reader = (
        'import json, sys\n'
        'from astrid.packs.h3_av.shared import take\n'
        'rows = json.loads(sys.argv[2])\n'
        'print(json.dumps(take.read_receipt(sys.argv[1], project="demo", media_rows=rows)))\n')
    digest = verification['candidate_sha256']
    rows_json = json.dumps([{'digest': f'sha256:{digest}', 'filename': 'candidate.mkv'},
                            {'digest': 'sha256:' + '9' * 64, 'filename': 'other.mp4'}])
    done = subprocess.run([sys.executable, '-c', reader, str(path), rows_json], check=True, capture_output=True,
                          text=True, cwd=REPO, env={'PYTHONPATH': str(REPO), 'PATH': '/usr/bin:/bin'})
    view = json.loads(done.stdout)
    assert view['media_id'] == f'sha256:{digest}' and view['digest'] == digest
    assert (view['width'], view['height']) == (1024, 576)
    assert view['timing']['fps'] == 24.0 and view['timing']['frames'] == 48
    assert view['audio_policy']['rate'] == 48000 and view['audio_policy']['policy'] == 'job-sample-rate' and view['audio_policy']['channels'] in (1, 2)
    assert view['range'] == selected == [1.0, 2.0]
    assert [row['seed'] for row in view['passes']] == [11, 12]
    assert view['passes'][0]['inputs'][0]['sha256'] == source_sha
    assert view['ownership']['video'][0]['owner'] == 'source'

    # the receipt refuses edits, and a media id the project does not hold
    edited = json.loads(path.read_text())
    edited['delivery']['width'] = 640
    with pytest.raises(take.TakeError, match='digest does not match'):
        take.read_receipt(edited)
    with pytest.raises(take.TakeError, match='not in the project'):
        take.read_receipt(path, project='demo', media_rows=[{'digest': 'sha256:' + '9' * 64}])
    # a unique prefix resolves through the SDK's one media-id contract
    other = take.read_receipt(path, project='demo', media_rows=[{'digest': f'sha256:{digest}'}])
    assert other['media_id'] == f'sha256:{digest}'

    # verification refuses a pass receipt whose kept span is not owned by the source
    forged = copy.deepcopy(composition)
    forged['pass_receipt']['ownership']['video'][0]['owner'] = 'pass:pass-2'
    with pytest.raises(VerificationError, match='only the source can own a kept span'):
        verify_candidate(preparation=preparation, composition=forged, source=source)
    # ... or whose recorded frame count or source digest the media does not reproduce
    short = copy.deepcopy(composition)
    short['pass_receipt']['ownership']['frames'] = 8
    with pytest.raises(VerificationError, match='frame range the receipt declares'):
        verify_candidate(preparation=preparation, composition=short, source=source)
    unreproduced = copy.deepcopy(composition)
    unreproduced['pass_receipt']['ownership']['video'][0]['sha256'] = '0' * 64
    with pytest.raises(VerificationError, match='do not match the source digest'):
        verify_candidate(preparation=preparation, composition=unreproduced, source=source)
    wrong_input = copy.deepcopy(composition)
    row = wrong_input['pass_receipt']['passes'][0]
    row['inputs'][0]['sha256'] = '0' * 64
    row['digest'] = __import__('astrid.packs.h3_av.shared.compose', fromlist=['_row_digest'])._row_digest(row)
    with pytest.raises(VerificationError, match='not the composed source'):
        verify_candidate(preparation=preparation, composition=wrong_input, source=source)


def test_a_receipt_needs_a_verified_candidate_and_its_pass_rows():
    with pytest.raises(take.TakeError, match='only a verified candidate'):
        take.build_receipt(verification={'status': 'failed'}, composition={}, selected_range=[0, 1])
    with pytest.raises(take.TakeError, match='different candidates'):
        take.build_receipt(verification={'status': 'verified', 'candidate_sha256': 'a'},
                           composition={'candidate': {'sha256': 'b'}}, selected_range=[0, 1])
    with pytest.raises(take.TakeError, match='no pass receipt'):
        take.build_receipt(verification={'status': 'verified', 'candidate_sha256': 'a'},
                           composition={'candidate': {'sha256': 'a'}}, selected_range=[0, 1])
