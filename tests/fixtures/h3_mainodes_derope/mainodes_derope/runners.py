"""The four pinned ComfyUI-MAINodes de-rope steps, as plain functions H3's passes can drive.

Each function calls the node class MAINodes ships at the pinned commit, with its settings fixed here, and
returns what the node returns, as plain values. They add no retiming, no resizing and no new defaults:

* ``jerk_oracle``    H3JerkOracle: a pass's latent -> the per-frame hold map (an action after the base pass)
* ``time_smear``     H3TimeSmear: frames + hold map -> held frames and the map it really used (a media transform
                     that emits the time map)
* ``exact_recover``  H3ExactRecover: the first frame of every hold group (an exact inverse)
* ``audio_recover``  H3AudioRecover: each hold run compressed back to world time (a soft inverse)

True Clock and DyRoPE are not exposed: they assign ``MiniMaxH3Model.rope_freqs`` on the class, which the pack
test kit refuses. Nothing here reads an environment variable, a user registry, a sidecar or a dump directory:
the model profile is the pinned ``minimax-h3`` data point in ``data/model_profile.json``.

``node`` is the node class. On a worker it is ComfyUI's registered ``NODE_CLASS_MAPPINGS[<name>]``; a test
passes the class from the pinned source.
"""
from __future__ import annotations

import json
from pathlib import Path

PIN = {'repository': 'https://github.com/matlowai/ComfyUI-MAINodes.git',
       'commit': 'e019112ad20cdec3b1483c68fc1aefff401d2452'}
CLASSES = {'jerk_oracle': 'H3JerkOracle', 'time_smear': 'H3TimeSmear',
           'exact_recover': 'H3ExactRecover', 'audio_recover': 'H3AudioRecover'}
PROFILE_ID = 'minimax-h3'
JERK_DEFAULTS = {'q': 0.75, 'd_max': 4, 'ramp': True, 'bridge': 8}
_DATA = Path(__file__).with_name('data') / 'model_profile.json'


def profile() -> dict:
    """The pinned data point: the model facts H3 de-rope is run with (frame rate, legal length grid)."""
    return json.loads(_DATA.read_text(encoding='utf-8'))[PROFILE_ID]


def _class(step: str, node):
    if node is not None:
        return node
    from nodes import NODE_CLASS_MAPPINGS  # on a worker, ComfyUI's registry holds the pinned pack's classes
    return NODE_CLASS_MAPPINGS[CLASSES[step]]


def jerk_oracle(samples, length: int, parameters=None, *, node=None) -> dict:
    """The hold map (``{"holds": [...], "world_len": length}``) read from ``samples``, a LATENT mapping."""
    settings = {**JERK_DEFAULTS, **(parameters or {})}
    unknown = set(settings) - set(JERK_DEFAULTS)
    if unknown:
        raise ValueError(f'jerk_oracle does not take {sorted(unknown)}')
    hold_map = _class('jerk_oracle', node)().read(
        samples, int(length), settings['q'], settings['d_max'], settings['ramp'], preset='custom',
        bridge=settings['bridge'], model_profile=PROFILE_ID, fps=profile()['fps'])[0]
    return json.loads(hold_map)


def time_smear(images, hold_map: dict, parameters=None, *, node=None):
    """``(held images, hold map used, length)``; the map used records the padded last hold, so pass it on."""
    expand = bool((parameters or {}).get('expand_to_end', True))
    held, used, length, _ = _class('time_smear', node)().smear(
        images, 1, hold_map=json.dumps(hold_map), expand_to_end=expand, fps=profile()['fps'])
    return held, json.loads(used), int(length)


def exact_recover(images, hold_map_used: dict, *, node=None):
    """The world-clock frames: the first frame of every hold group, selected and never resampled."""
    return _class('exact_recover', node)().recover(images, json.dumps(hold_map_used))[0]


def audio_recover(audio, hold_map_used: dict, *, node=None):
    """The regenerated audio compressed back to world time. Soft: a phase vocoder, never sample-exact.

    ``reference_mix`` is 0, so only the regenerated track is returned; the original track is never blended in.
    """
    return _class('audio_recover', node)().recover(
        audio, json.dumps(hold_map_used), fps=profile()['fps'], reference=None, reference_mix=0.0)[0]
