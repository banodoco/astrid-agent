"""The two torchaudio names the pinned MAINodes code reaches, for a lane that cannot install torchaudio.

The engine_deps lane installs CPU torch from the PyTorch index and every other package from PyPI. The PyPI
torchaudio wheel links libtorch_cuda and does not import beside CPU torch, so the lane has no torchaudio, yet
ComfyUI's ``comfy_extras.nodes_minimax_h3`` (imported by the Dials package) and MAINodes' H3AudioRecover both
``import torchaudio``. This module is that import and nothing more: ``functional.phase_vocoder`` is the
published torchaudio algorithm (``tests/packs/h3_av/test_hp_8.py`` pins it to values computed with the real
torchaudio 2.10.0+cpu), and ``functional.resample`` refuses, because nothing the proof runs calls it. It is
installed only inside the proof's own interpreter, never into H3 or a worker.
"""
from __future__ import annotations

import math
import sys
import types

import torch


def phase_vocoder(complex_specgrams, rate, phase_advance):
    if rate == 1.0:
        return complex_specgrams
    shape = complex_specgrams.size()
    complex_specgrams = complex_specgrams.reshape([-1] + list(shape[-2:]))
    time_steps = torch.arange(0, complex_specgrams.size(-1), rate, device=complex_specgrams.device,
                              dtype=complex_specgrams.real.dtype)
    alphas = time_steps % 1.0
    phase_0 = complex_specgrams[..., :1].angle()
    complex_specgrams = torch.nn.functional.pad(complex_specgrams, [0, 2])
    first = complex_specgrams.index_select(-1, time_steps.long())
    second = complex_specgrams.index_select(-1, (time_steps + 1).long())
    phase = second.angle() - first.angle() - phase_advance
    phase = phase - 2 * math.pi * torch.round(phase / (2 * math.pi))
    phase = phase + phase_advance
    phase = torch.cat([phase_0, phase[..., :-1]], dim=-1)
    magnitude = alphas * second.abs() + (1.0 - alphas) * first.abs()
    stretched = torch.polar(magnitude, torch.cumsum(phase, -1))
    return stretched.reshape(shape[:-2] + stretched.shape[1:])


def resample(*args, **kwargs):
    raise NotImplementedError('torchaudio.functional.resample is not available in the engine_deps lane')


def install() -> types.ModuleType:
    """Register the stand-in as ``torchaudio`` unless a real torchaudio imports."""
    try:
        import torchaudio
        return torchaudio
    except ImportError:
        pass
    functional = types.ModuleType('torchaudio.functional')
    functional.phase_vocoder, functional.resample = phase_vocoder, resample
    module = types.ModuleType('torchaudio')
    module.functional = functional
    module.__version__ = 'lane-stand-in'
    sys.modules['torchaudio'], sys.modules['torchaudio.functional'] = module, functional
    return module
