"""SM-3 probe fixture: a real MODEL identity node outside the H3 base recipe.

The H3 base recipe emits ComfyUI's stock ``ModelAttentionBackend``. This fixture
emits a different, real class so the probe can tell node delivery (the install
surface) apart from the attention path (the attention surface). It is a probe
node, not a provider: it changes no model state, is pinned to nothing real and
is never admitted by the host.

Two surfaces, one fixture:

* the class below is the *emitted* class the compiled graph must carry; and
* ``build`` is the kit adapter that calls that real class and installs the
  keyed diffusion wrapper the probe measures as the attention surface.
"""
from __future__ import annotations

PROBE_CLASS = 'SteerableMotionProbeModelIdentity'
PROBE_REPOSITORY = 'https://example.invalid/steerable-motion-probe.git'
PROBE_COMMIT = 'b' * 40
PROBE_SURFACE = 'wrapper:diffusion_model/sm_probe_attention'


class SteerableMotionProbeModelIdentity:
    """MODEL -> MODEL identity. Returns the patcher it was handed, unchanged.

    ``model_in`` is the keyword the compiler binds for a ``model`` socket lowering
    (``ports`` and ``lowerings[].inputs`` in ``provider.yaml``). ComfyUI calls a node
    with the graph's input names, so the class declares that name, not ``model``.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'model_in': ('MODEL',)}}

    RETURN_TYPES = ('MODEL',)
    FUNCTION = 'apply'
    CATEGORY = 'steerable_motion/probe'

    def apply(self, model_in):
        return (model_in,)


def build(context):
    """Kit adapter: exercise the real probe node, then the attention wrapper."""
    node = SteerableMotionProbeModelIdentity()
    (model,) = node.apply(context.patcher)
    if model is not context.patcher:
        raise ValueError('probe identity node changed the MODEL identity')

    def attention(executor, *args, **kwargs):
        return executor(*args, **kwargs)

    context.patcher.add_wrapper_with_key('diffusion_model', 'sm_probe_attention', attention)
