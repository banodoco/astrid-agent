"""Kit adapters that run the Dial Rack node of the pinned ComfyUI-MAINodes dials package on the tiny real H3.

The caller (``tests/packs/h3_av/test_hp_8.py``) writes the pinned MAINodes files into the kit's scratch
directory first, because the kit refuses reads of the user folder; this adapter imports them from there with
the ordinary import system, builds a dial, and applies ``MAIDialRack``'s own ``execute`` to the real patcher.

Three lane limits are stood in here, none on the measured path:

* ``torchaudio`` (see ``torchaudio_lane``): the engine_deps lane cannot install it;
* ``server``: ComfyUI's ``server`` module imports ``nodes``, which imports torchaudio and ``comfy.ldm.minimax.vae``;
  the kit counts a new ``comfy.ldm.minimax`` module as a global patch. Only ``PromptServer.instance.routes`` is
  used, and the kit records the routes the Dials package registers on it, which are never served;
* ``comfy_extras.nodes_minimax_h3``: Dials takes four constants (``CANVAS_MULTIPLE``, ``REF_IMAGE_SHORT_EDGE``,
  ``FPS``, ``AUDIO_LATENT_FPS``, which the proof compares with the engine's file) and ``adapt_canvas`` from it; the
  rack never calls the function;
* ``aiohttp.web``: its import reads ``AIOHTTP_NOSENDFILE``, which the kit attributes to the importing adapter. The Dials
  routes use ``web`` only inside request handlers, which the kit never serves, so any use of the stand-in refuses.
"""
import json
import sys
import types
from pathlib import Path

import torch

PACK_DIR = 'custom_nodes/ComfyUI-MAINodes'
DIAL = {'post': 'token_refiner', 'pre': 'condition_proj'}


def _install_stand_ins(context):
    sys.path.insert(0, str(Path(__file__).parent))
    import torchaudio_lane
    torchaudio_lane.install()
    server = types.ModuleType('server')

    class PromptServer:
        instance = types.SimpleNamespace(routes=context.routes, client_id='kit')
    server.PromptServer = PromptServer
    sys.modules['server'] = server
    minimax = types.ModuleType('comfy_extras.nodes_minimax_h3')
    minimax.CANVAS_MULTIPLE, minimax.REF_IMAGE_SHORT_EDGE, minimax.FPS, minimax.AUDIO_LATENT_FPS = 32, 2048, 24, 40

    def adapt_canvas(width, height):
        raise NotImplementedError('adapt_canvas is not part of the measured Dial Rack path')
    minimax.adapt_canvas = adapt_canvas
    sys.modules['comfy_extras.nodes_minimax_h3'] = minimax
    import aiohttp
    web = types.ModuleType('aiohttp.web')

    def unserved(name):
        raise NotImplementedError(f'aiohttp.web.{name}: the kit never serves the registered routes')
    web.__getattr__ = unserved
    sys.modules['aiohttp.web'] = aiohttp.web = web


def _rack(context, modes):
    _install_stand_ins(context)
    pack = types.ModuleType('mainodes_pinned')
    pack.__path__ = [str(context.scratch / PACK_DIR)]
    sys.modules['mainodes_pinned'] = pack
    import mainodes_pinned.dials.nodes as nodes
    dials = {f'dial_{index}': {'vec': torch.full((12,), 0.1), 'target': DIAL[mode], 'mode': mode,
                               'meta': {'model_family': 'MiniMax H3', 'name': f'kit-{mode}'}}
             for index, mode in enumerate(modes)}
    rack = json.dumps([{'input': name, 'strength': 1} for name in dials])
    nodes.DialRack.hidden = types.SimpleNamespace(unique_id='kit')
    context.patcher = nodes.DialRack.execute(context.patcher, rack, dials=dials).args[0]


def post(context):
    _rack(context, ['post'])


def pre(context):
    _rack(context, ['pre'])


def both(context):
    """One rack holding a pre dial and a post dial: the union the rack provider declares."""
    _rack(context, ['pre', 'post'])
