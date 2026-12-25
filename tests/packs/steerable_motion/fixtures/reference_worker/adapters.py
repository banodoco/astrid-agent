"""SM-8 kit adapters: two reference providers whose declared strength really changes the step.

Each adapter installs one keyed ``diffusion_model`` wrapper on the real tiny H3 and appends the
digest of what that wrapper handed back to ``observed.log`` in the kit's managed scratch. The log is
the adapter's own observation of the step output; the kit's receipt is checked against it, never
the other way round. ``*_ignored`` declares the same wrapper and strength but never applies it.
"""
from __future__ import annotations

import hashlib
import os
import signal

import torch

A_STRENGTH = 0.25
B_STRENGTH = -0.5


def _tensors(value):
    if isinstance(value, torch.Tensor):
        return [value]
    if isinstance(value, (list, tuple)):
        return [tensor for item in value for tensor in _tensors(item)]
    return _tensors(list(value.unbind()))


def _scaled(value, factor):
    if isinstance(value, torch.Tensor):
        return value * factor
    if isinstance(value, (list, tuple)):
        return type(value)(_scaled(item, factor) for item in value)
    return type(value)([_scaled(item, factor) for item in value.unbind()])


def _digest(value):
    hasher = hashlib.sha256()
    for tensor in _tensors(value):
        hasher.update(tensor.detach().contiguous().numpy().tobytes())
    return hasher.hexdigest()


def _install(context, owner, key, strength):
    def wrapper(executor, *args, **kwargs):
        output = _scaled(executor(*args, **kwargs), 1.0 + strength)
        with (context.scratch / 'observed.log').open('a') as log:
            log.write(f'{owner} {_digest(output)}\n')
        return output
    context.patcher.add_wrapper_with_key('diffusion_model', key, wrapper)


def reference_a(context):
    _install(context, 'a', 'sm_reference_a', A_STRENGTH)


def reference_b(context):
    _install(context, 'b', 'sm_reference_b', B_STRENGTH)


def reference_a_ignored(context):
    """Declares strength A_STRENGTH and installs the wrapper, but applies a neutral factor."""
    _install(context, 'a', 'sm_reference_a', 0.0)


def reference_a_interrupted(context):
    """The worker process dies after the adapter starts, before any step runs."""
    os.kill(os.getpid(), signal.SIGKILL)
