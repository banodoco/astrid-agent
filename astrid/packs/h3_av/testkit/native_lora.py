"""Measure real pinned LoRA tensors against Comfy's native H3 meta topology.

This loads the actual adapter bytes and uses the actual mapping and patch code.
Meta shape application allocates no production base weights and is not inference.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import sys
from pathlib import Path

from ..shared.pack_testkit import _digest, _identity


def measure_native_lora(asset: Path, identity: dict, engine: Path) -> dict:
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    if digest != identity['sha256'] or asset.stat().st_size != identity['bytes']:
        raise ValueError('native LoRA bytes do not match the pinned SHA256 and size')
    pins = _identity(engine)
    sys.path.insert(0, str(engine))
    import comfy.options
    comfy.options.enable_args_parsing(False)
    from comfy.cli_args import args
    args.cpu = True
    import comfy.ops
    import torch
    from comfy import latent_formats, lora, model_base, model_patcher, supported_models_base
    from comfy.ldm.minimax.model import MiniMaxH3Model
    from safetensors.torch import load_file

    class NativeConfig(supported_models_base.BASE):
        unet_extra_config = {}
        custom_operations = comfy.ops.disable_weight_init
        latent_format = latent_formats.MiniMaxH3AV
        sampling_settings = {'shift': 12.0, 'audio_shift': 3.0}

    model = model_base.MiniMaxH3(NativeConfig({'dtype': torch.float32}), device=torch.device('meta'))
    patcher = model_patcher.ModelPatcher(model, torch.device('cpu'), torch.device('cpu'))
    weights = load_file(str(asset))
    mapping = lora.model_lora_keys_unet(model, {})
    patches = lora.load_lora(weights, mapping)
    consumed = set().union(*(patch.loaded_keys for patch in patches.values()))
    if consumed != set(weights):
        raise ValueError(f'native LoRA tensors not consumed: {sorted(set(weights) - consumed)}')
    accepted = set(patcher.add_patches(patches))
    if accepted != set(patches) or not accepted:
        raise ValueError('native H3 did not accept every measured LoRA patch key')
    with torch.inference_mode():
        state = model.state_dict()
        shapes = {}
        for key in sorted(accepted):
            result = lora.calculate_weight(patcher.patches[key], state[key], key)
            if result is None or tuple(result.shape) != tuple(state[key].shape):
                raise ValueError(f'native LoRA shape application refused: {key}')
            shapes[key] = list(result.shape)
    defaults = {name: parameter.default for name, parameter in inspect.signature(MiniMaxH3Model).parameters.items()
                if parameter.default is not inspect.Parameter.empty}
    result = {'api': 1, 'status': 'measured native patch keys', 'asset': identity,
              'engine': pins, 'topology': {'source': 'MiniMaxH3Model defaults in pinned engine', 'parameters': defaults},
              'adapter_tensor_count': len(weights), 'accepted_key_count': len(accepted),
              'surfaces': ['weights:' + key for key in sorted(accepted)],
              'shape_application': shapes,
              'limits': ['real pinned adapter bytes; meta base tensors; no production inference',
                         'topology is pinned engine defaults, not a downloaded base checkpoint',
                         'does not measure other adapters or authorize a generic wildcard replacement']}
    result['receipt_digest'] = _digest(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--asset', type=Path, required=True)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--identity', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = measure_native_lora(args.asset, json.loads(args.identity.read_text()), args.engine)
    with args.output.open('x') as stream:
        stream.write(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print(f"Measured {result['accepted_key_count']} exact native patch keys; no inference claim")


if __name__ == '__main__':
    main()
