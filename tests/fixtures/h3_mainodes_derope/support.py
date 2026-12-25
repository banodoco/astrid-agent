"""Pinned ComfyUI-MAINodes sources and the CPU pieces the HP-8 de-rope proof drives.

``upstream/`` holds byte-identical copies (``.txt`` appended) of the files the proof runs, from the two pinned
commits in ``source.json``; ``materialize`` writes them back under their real names and refuses any whose git
blob differs. Nothing here reaches the network.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent
UPSTREAM = FIXTURE / 'upstream'
PACK = FIXTURE / 'mainodes_derope'
KIT = FIXTURE / 'testkit'
RECEIPT = json.loads((FIXTURE / 'source.json').read_text())
FOLDERS = {'mainodes': 'ComfyUI-MAINodes', 'dials': 'ComfyUI-Dials'}
MAINODES = RECEIPT['mainodes']
DIALS = RECEIPT['dials']
STEPS = {'jerk_oracle': 'H3JerkOracle', 'time_smear': 'H3TimeSmear',
         'exact_recover': 'H3ExactRecover', 'audio_recover': 'H3AudioRecover'}


def git_blob(data: bytes) -> str:
    return hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()


def materialize(root: Path, *which: str) -> Path:
    """Write the pinned files of ``which`` (default both) under ``root/custom_nodes/<ComfyUI folder>/``."""
    for key in which or FOLDERS:
        for name, blob in RECEIPT[key]['blobs'].items():
            data = (UPSTREAM / key / f'{name}.txt').read_bytes()
            if git_blob(data) != blob:
                raise ValueError(f'{key}/{name} is not the pinned blob {blob}')
            target = root / 'custom_nodes' / FOLDERS[key] / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return root / 'custom_nodes'


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_motion(custom_nodes: Path):
    """The pinned ``motion.py`` as a module, with the lane's torchaudio stand-in in place.

    ``motion`` falls back to a top-level ``model_profiles`` import, so the pack folder joins ``sys.path``.
    """
    folder = custom_nodes / FOLDERS['mainodes']
    sys.path.insert(0, str(KIT))
    sys.path.insert(0, str(folder))
    import torchaudio_lane
    torchaudio_lane.install()
    return load_module('mainodes_pinned_motion', folder / 'motion.py')


def load_runners():
    return load_module('mainodes_derope_runners', PACK / 'runners.py')


def classes(motion) -> dict:
    return {step: getattr(motion, klass) for step, klass in STEPS.items()}
