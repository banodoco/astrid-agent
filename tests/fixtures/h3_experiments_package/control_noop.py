"""U4 cold diagnostic A; common launcher for B/C. NOT footprint proof.

Run each launcher in a distinct cold CPU process from the orchestrator venue.
The historical kit's ordinary child main() is unchanged; the synthetic empty
fixture uses the actual test snapshot() and no_op. No verified receipt is issued.
A read-only profile callback preserves original observer fingerprints and
presence at visible capture and adapter boundaries; it does not replace the
kit's observer or preimport engine/provider modules. Python suppresses profiling
inside trace callbacks; raw transient findings remain intact even if their
original transient values are not recoverable at a visible boundary. Opaque values are the original
process-local fingerprints, not serialized objects or cross-process identities.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import traceback

AGENT = "cebc8cfe7d3b64f627eceba50ef9815d0f5e1bd2"
COMFY = "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
FOLDER = "tests/fixtures/h3_experiments_package"
SCRIPTS = ("control_noop.py", "control_import.py", "control_copy.py")
PINS = {
    "historical_agent": AGENT,
    "comfyui": COMFY,
    "runtime_context_only": "6edc705decbd5218ac9bb4278d7655e6e7f67537",
    "node_context_only": "14cc4824d965f7c900b427b4d2d0241c8e7df58c",
    "historical_poms_context_only": "9cd012022cd3381010a991761d47b152dd55e3a5",
    "corrected_poms_context_only": "02303523416e045b58c82600776fe4f0195e79d2",
    "vibecomfy_candidate_context_only": "09beab3e3d064771c38f44d053eeba1762dd206e",
}
SOURCE = {
    "astrid/packs/h3_av/shared/pack_testkit.py": "d47b197003d8ac77119c459dbbfe07afb7767edf",
    "astrid/packs/h3_av/testkit/engine.json": "aa4c6970805c924720a565b3772e93ed5090fa75",
    "tests/packs/h3_av/test_pack_testkit.py": "7e7fa4e1cb2fd3e3e98ce5dbc57d35696b6052f2",
    "tests/fixtures/h3_testkit/final_regressions.py": "377b124e9c7d98adfdd6aef53b5370241a61cc6a",
    "tests/fixtures/h3_provider/conditioning.yaml": "baa8ac2a023ac7c84d7c5b0a332cf1dcfa267e62",
}
MODULES = ("comfy.ldm.minimax.audio_vae", "comfy.ldm.minimax.vae")
SLOT = "global patch: comfy.ldm.minimax.model.PackedLayout.__slotnames__"
# Verbatim sorted names from #7340144663, original refused result.
HISTORICAL_VAE = (
    "global patch: comfy.ldm.minimax.audio_vae",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.AMPBlock1.forward",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.__doc__",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.Activation1d.forward",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.AttnProjection.forward",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.__doc__",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.BigVGAN.forward",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.CausalAttention.forward",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.DownSample1d.forward",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.Encoder.forward",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.EncoderBlock.forward",
    "global patch: comfy.ldm.minimax.audio_vae.F",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.GeGluMlp.forward",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.LowPassFilter1d.forward",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.__doc__",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.decode",
    "global patch: comfy.ldm.minimax.audio_vae.MiniMaxH3AudioVAE.encode",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.ResidualUnit.forward",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.__doc__",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.Snake1d.forward",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.__doc__",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.SnakeBeta.forward",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d.__firstlineno__",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d.__init__",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d.__module__",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d.__static_attributes__",
    "global patch: comfy.ldm.minimax.audio_vae.UpSample1d.forward",
    "global patch: comfy.ldm.minimax.audio_vae.__builtins__",
    "global patch: comfy.ldm.minimax.audio_vae.__cached__",
    "global patch: comfy.ldm.minimax.audio_vae.__file__",
    "global patch: comfy.ldm.minimax.audio_vae.__loader__",
    "global patch: comfy.ldm.minimax.audio_vae.__name__",
    "global patch: comfy.ldm.minimax.audio_vae.__package__",
    "global patch: comfy.ldm.minimax.audio_vae.__spec__",
    "global patch: comfy.ldm.minimax.audio_vae.comfy",
    "global patch: comfy.ldm.minimax.audio_vae.get_padding",
    "global patch: comfy.ldm.minimax.audio_vae.kaiser_sinc_filter1d",
    "global patch: comfy.ldm.minimax.audio_vae.math",
    "global patch: comfy.ldm.minimax.audio_vae.nn",
    "global patch: comfy.ldm.minimax.audio_vae.ops",
    "global patch: comfy.ldm.minimax.audio_vae.snake",
    "global patch: comfy.ldm.minimax.audio_vae.torch",
    "global patch: comfy.ldm.minimax.vae",
    "global patch: comfy.ldm.minimax.vae.Attention",
    "global patch: comfy.ldm.minimax.vae.Attention.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.Attention.__init__",
    "global patch: comfy.ldm.minimax.vae.Attention.__module__",
    "global patch: comfy.ldm.minimax.vae.Attention.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.Attention.forward",
    "global patch: comfy.ldm.minimax.vae.COMFY_KITCHEN_INT8_ATTENTION_IS_AVAILABLE",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d.__init__",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d.__module__",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.CausalConv3d.forward",
    "global patch: comfy.ldm.minimax.vae.Downsample3D",
    "global patch: comfy.ldm.minimax.vae.Downsample3D.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.Downsample3D.__init__",
    "global patch: comfy.ldm.minimax.vae.Downsample3D.__module__",
    "global patch: comfy.ldm.minimax.vae.Downsample3D.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.Downsample3D.forward",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D.__init__",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D.__module__",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.EncoderFCN3D.forward",
    "global patch: comfy.ldm.minimax.vae.F",
    "global patch: comfy.ldm.minimax.vae.FeedForward",
    "global patch: comfy.ldm.minimax.vae.FeedForward.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.FeedForward.__init__",
    "global patch: comfy.ldm.minimax.vae.FeedForward.__module__",
    "global patch: comfy.ldm.minimax.vae.FeedForward.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.FeedForward.forward",
    "global patch: comfy.ldm.minimax.vae.IMAGENET_MEAN",
    "global patch: comfy.ldm.minimax.vae.IMAGENET_STD",
    "global patch: comfy.ldm.minimax.vae.LATENTS_MEAN",
    "global patch: comfy.ldm.minimax.vae.LATENTS_STD",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.__init__",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.__module__",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._adaptive_decode",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._adaptive_encode",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._decode_pixels",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._decode_temporal_chunks",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._decode_temporal_frame_plan",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._decode_temporal_pad_frames",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._decode_tile_row",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._encode_moments",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._finalize_pixels",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE._normalize_pixels",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.blend",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.comfy_has_chunked_io",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.decode",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.decode_output_shape",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.decode_temporal",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.decode_tiled",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.encode",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.encode_temporal",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.encode_tiled",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.split_tiles",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.tiled_decode",
    "global patch: comfy.ldm.minimax.vae.MiniMaxH3VideoVAE.tiled_encode",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D.__init__",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D.__module__",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.ResnetBlock3D.forward",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND.__init__",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND.__module__",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.RotaryEmbeddingND.forward",
    "global patch: comfy.ldm.minimax.vae.TemporalIsolatedGroupNorm",
    "global patch: comfy.ldm.minimax.vae.TemporalIsolatedGroupNorm.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.TemporalIsolatedGroupNorm.__module__",
    "global patch: comfy.ldm.minimax.vae.TemporalIsolatedGroupNorm.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.TemporalIsolatedGroupNorm.forward",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock.__init__",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock.__module__",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock._residual_scale",
    "global patch: comfy.ldm.minimax.vae.TransformerBlock.forward",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder.__firstlineno__",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder.__init__",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder.__module__",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder.__static_attributes__",
    "global patch: comfy.ldm.minimax.vae.ViT3DDecoder.forward",
    "global patch: comfy.ldm.minimax.vae.__builtins__",
    "global patch: comfy.ldm.minimax.vae.__cached__",
    "global patch: comfy.ldm.minimax.vae.__file__",
    "global patch: comfy.ldm.minimax.vae.__loader__",
    "global patch: comfy.ldm.minimax.vae.__name__",
    "global patch: comfy.ldm.minimax.vae.__package__",
    "global patch: comfy.ldm.minimax.vae.__spec__",
    "global patch: comfy.ldm.minimax.vae._fp16_accum_conv",
    "global patch: comfy.ldm.minimax.vae._fused_norm_pad",
    "global patch: comfy.ldm.minimax.vae._kitchen_ndhwc",
    "global patch: comfy.ldm.minimax.vae.comfy",
    "global patch: comfy.ldm.minimax.vae.create_token_ids",
    "global patch: comfy.ldm.minimax.vae.group_norm_3d",
    "global patch: comfy.ldm.minimax.vae.math",
    "global patch: comfy.ldm.minimax.vae.nn",
    "global patch: comfy.ldm.minimax.vae.ops",
    "global patch: comfy.ldm.minimax.vae.optimized_attention",
    "global patch: comfy.ldm.minimax.vae.torch",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def clean(root, rev):
    require(git(root, "rev-parse", "HEAD").decode().strip() == rev, f"wrong HEAD: {root}")
    require(not git(root, "status", "--porcelain", "--untracked-files=all").strip(),
            f"dirty checkout: {root}")


def blob(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def du(root):
    return int(subprocess.check_output(["du", "-sb", str(root)]).split()[0])


def write(path, obj):
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, sort_keys=True, indent=2)
        f.write("\n")


def identity(path):
    data = path.read_bytes()
    return {"blob": blob(data), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def checked_snapshot(agent):
    # Load the exact existing fixture factory, not a reimplemented admission.
    path = agent / "tests/packs/h3_av/test_pack_testkit.py"
    spec = importlib.util.spec_from_file_location("_u4_control_fixture", path)
    require(spec is not None and spec.loader is not None, "missing fixture loader")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    snap = module.snapshot()
    doc = snap.as_dict()
    require(doc["selected"] == ["fixture.measurement"], "unexpected fixture selection")
    require(doc["footprints"]["fixture.measurement"]["writes"] == [], "nonempty fixture writes")
    return snap


def value_at(mapping, finding):
    # The kit emits owner.key. For an absent
    # class/module/key, presence is explicit, never inferred from a None value.
    full = finding.removeprefix("global patch: ")
    owner, _, key = full.rpartition(".")
    attrs = mapping.get(owner, {})
    if key in attrs:
        return {"present": True, "fingerprint": attrs[key]}
    return {"present": False}


def compare_names(raw_findings, prefix_names):
    actual = set(raw_findings)
    expected = set(prefix_names)
    return {"expected_count": len(expected), "matched": sorted(actual & expected),
            "missing": sorted(expected - actual), "other_findings": sorted(actual - expected)}


class Readback:
    """Read only, in memory, at original call/return boundaries."""
    def __init__(self, kit, adapter, symbol):
        self.kit = kit
        self.adapter = str(adapter)
        self.symbol = symbol
        self.observer = None
        self.stages = {}
        self.events = {}
        self.errors = []
        self.active = False
        self.capture_index = 0

    def snapshot(self, globals_map):
        model = sys.modules.get("comfy.ldm.minimax.model")
        cls = vars(model).get("PackedLayout") if model is not None else None
        attrs = vars(cls) if isinstance(cls, type) else {}
        slot = {"present": "__slotnames__" in attrs}
        if slot["present"]:
            value = attrs["__slotnames__"]
            slot["type"] = type(value).__name__
            slot["value"] = list(value) if type(value) is list and all(type(x) is str for x in value) \
                else self.kit._fingerprint(value)
        return {"globals": globals_map,
                "sys_modules": {name: name in sys.modules for name in MODULES},
                "packed_layout_slotnames": slot}

    def profile(self, frame, event, arg):
        code = frame.f_code
        if code is self.kit._engine.__code__ and event == "call":
            self.active = True
        try:
            if code is self.kit._Observer.start.__code__ and event == "return":
                self.observer = frame.f_locals["self"]
                # This is the original baseline after the kit's own guards.
                self.stages["before_adapter"] = self.snapshot(self.observer.globals)
            elif code is self.kit._Observer.capture.__code__ and event == "return":
                # 'current' is the kit's actual local, not a normalized/rebuilt
                # observer. Ignore early busy returns that lack a capture.
                current = frame.f_locals.get("current")
                if isinstance(current, dict):
                    obs = frame.f_locals["self"]
                    self.capture_index += 1
                    for finding in sorted(obs.findings):
                        if not finding.startswith("global patch: "):
                            continue
                        before, observed = value_at(obs.globals, finding), value_at(current, finding)
                        entry = {"before": before, "at_visible_capture": observed,
                                 "delta_visible": before != observed}
                        records = self.events.setdefault(finding, [])
                        if not records or records[-1]["values"] != entry:
                            records.append({"capture": self.capture_index, "values": entry})
            elif self.observer is not None and code.co_filename == self.adapter:
                if code.co_name == "_copy_layout" and event in ("call", "return"):
                    stage = "immediately_before_copy" if event == "call" else "immediately_after_copy"
                    self.stages[stage] = self.snapshot(self.observer._globals())
                elif code.co_name == self.symbol and event == "return":
                    self.stages["after_adapter"] = self.snapshot(self.observer._globals())
            elif code is self.kit._run.__code__ and event == "return":
                self.active = False
                if self.observer is not None:
                    self.stages["after_kit"] = self.snapshot(self.observer._globals())
        except Exception as exc:
            # Evidence collection must not modify the kit's result or findings.
            self.errors.append({"event": event, "function": code.co_name,
                                "type": type(exc).__name__, "message": str(exc)})

    def report(self, findings):
        globals_found = [x for x in findings if x.startswith("global patch: ")]
        names = sorted(set(HISTORICAL_VAE) | {SLOT} | set(globals_found))
        stages = {
            label: {"sys_modules": stage["sys_modules"],
                    "packed_layout_slotnames": stage["packed_layout_slotnames"],
                    "values": {name: value_at(stage["globals"], name) for name in names}}
            for label, stage in self.stages.items()
        }
        return {"stages": stages, "raw_capture_transitions": self.events,
                "visible_capture_count": self.capture_index,
                "raw_global_findings_without_capture_values": sorted(set(globals_found) - self.events.keys()),
                "raw_global_findings_without_visible_delta": sorted(
                    name for name in globals_found
                    if not any(row["values"]["delta_visible"] for row in self.events.get(name, []))),
                "limits": ["profile is suppressed inside trace callbacks; transient original values may be unavailable",
                           "raw fingerprints for opaque objects are process-local identities; compare names across processes",
                           "raw kit findings are authoritative for this diagnostic; no finding is removed or waived"],
                "profile_errors": self.errors,
                "historical_225_comparison": compare_names(findings, HISTORICAL_VAE),
                "historical_slot_comparison": compare_names(findings, [SLOT])}


def run_control(case, launcher):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", required=True, type=Path)
    parser.add_argument("--script-commit", required=True)
    parser.add_argument("--attempt", required=True)
    args = parser.parse_args()
    root = args.venue.resolve(strict=True)
    require(re.fullmatch(r"u4-control-[a-zA-Z0-9_-]+", args.attempt), "invalid attempt name")
    require(re.fullmatch(r"[a-f0-9]{40}", args.script_commit), "full reviewed commit required")
    require(Path.cwd().resolve() == root, "run from venue root")
    out = root / args.attempt
    out.mkdir()  # exclusive: never overwrite previous raw evidence
    agent, engine = root / "agent", root / "ComfyUI"
    controls = root / "controls"
    ledger = {"classification": "DIAGNOSTIC ONLY; not admission, waiver or footprint proof",
              "case": case, "pins": PINS, "script_commit": args.script_commit,
              "verified_checkouts": {}, "scripts": {}, "engine_packages": {},
              "errors": [], "audit_denials": [], "timed_out": False}
    readback = None
    status = 1
    try:
        require(os.environ.get("CUDA_VISIBLE_DEVICES") == ""
                and os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"
                and os.environ.get("HF_HUB_OFFLINE") == "1"
                and os.environ.get("TRANSFORMERS_OFFLINE") == "1",
                "CPU/no-bytecode/offline environment required")
        require(Path.home().resolve().is_relative_to(root), "HOME must be inside venue")
        require(du(root) <= 1_800_000_000, "pre-control scratch budget exceeded")
        require(Path(launcher).resolve().parent == controls, "wrong control directory")
        require({p.name for p in controls.iterdir()} == set(SCRIPTS), "control source set changed")
        clean(agent, AGENT)
        clean(engine, COMFY)
        ledger["verified_checkouts"] = {"agent": AGENT, "comfyui": COMFY}
        for filename in SCRIPTS:
            path = controls / filename
            require(path.is_file() and not path.is_symlink(), "invalid script file")
            require(git(agent, "show", f"{args.script_commit}:{FOLDER}/{filename}") == path.read_bytes(),
                    f"script differs from reviewed commit: {filename}")
            ledger["scripts"][filename] = identity(path)
        for path, expected in SOURCE.items():
            require(blob((agent / path).read_bytes()) == expected, f"wrong kit/fixture blob: {path}")
        require(blob((engine / "comfy/ldm/minimax/model.py").read_bytes()) ==
                "5441f4fff2f36b010e990158295b4a8be604ef76", "wrong PackedLayout source")
        engine_pins = json.loads((agent / "astrid/packs/h3_av/testkit/engine.json").read_text())
        require(engine_pins["comfyui"]["revision"] == COMFY, "wrong engine pin")
        for pkg, expected in {**engine_pins["packages"], "torchaudio": "2.10.0+cpu"}.items():
            actual = importlib.metadata.version(pkg)
            ledger["engine_packages"][pkg] = actual
            require(actual == expected, f"package mismatch: {pkg}")
        sys.path.insert(0, str(agent))
        from astrid.packs.h3_av.shared import pack_testkit as kit
        require(Path(kit.__file__).resolve() == agent / "astrid/packs/h3_av/shared/pack_testkit.py",
                "kit imported from wrong checkout")
        snap = checked_snapshot(agent)
        require(not any(n == "comfy" or n.startswith(("comfy.", "comfy_extras."))
                        or n in ("nodes", "comfy_extras") for n in sys.modules),
                "engine was imported before unchanged kit warmup")
        if case == "noop":
            adapter = agent / "tests/fixtures/h3_testkit/final_regressions.py"
            symbol = "no_op"
        else:
            require(case in ("import", "copy"), "unknown control")
            adapter = Path(launcher).resolve()
            symbol = "build"
        scratch = out / "kit-scratch"
        scratch.mkdir()
        request = {"snapshot": snap.as_dict(), "snapshot_digest": snap.digest,
                   "builders": {"fixture.measurement": f"{adapter}:{symbol}"},
                   "engine": str(engine), "scratch": str(scratch),
                   "scratch_lexical": str(scratch), "owners": ["fixture.measurement"]}
        request_path, raw_path = scratch / "testkit-request-0.json", scratch / "testkit-result-0.json"
        write(request_path, request)
        readback = Readback(kit, adapter, symbol)

        def audit(event, unused):
            if readback.active and event in {
                "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname",
                "socket.gethostbyaddr", "subprocess.Popen", "os.system", "os.posix_spawn",
                "os.fork", "os.forkpty",
            }:
                ledger["audit_denials"].append(event)
                raise PermissionError(f"external effect in diagnostic: {event}")

        def timeout(signum, frame):
            ledger["timed_out"] = True
            raise TimeoutError("90-second cold kit diagnostic deadline")

        # Each launcher is itself the cold child. Use the original kit CLI
        # entrypoint with its ordinary request/result protocol. Do not invoke
        # measure() (which would spawn an unobservable second interpreter),
        # patch its observer, change the adapter fixture, or emit a receipt.
        sys.addaudithook(audit)
        old_argv = sys.argv
        old_handler = signal.signal(signal.SIGALRM, timeout)
        try:
            sys.argv = [str(kit.__file__), str(request_path), str(raw_path)]
            sys.setprofile(readback.profile)
            signal.setitimer(signal.ITIMER_REAL, 90)
            kit.main()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            sys.setprofile(None)
            readback.active = False
            signal.signal(signal.SIGALRM, old_handler)
            sys.argv = old_argv
        raw = json.loads(raw_path.read_text())
        ledger["raw_kit_status"] = raw["status"]
        ledger["raw_findings"] = raw["findings"]
        ledger["readback"] = readback.report(raw["findings"])
        require(raw["status"] in {"verified compiles", "refused"}
                and raw["selected"] == ["fixture.measurement"]
                and raw["snapshot_digest"] == snap.digest
                and raw["kit_sha256"] == hashlib.sha256(Path(kit.__file__).read_bytes()).hexdigest(),
                "raw child result identity mismatch")
        expected_stages = {"before_adapter", "after_adapter", "after_kit"}
        if case == "copy":
            expected_stages |= {"immediately_before_copy", "immediately_after_copy"}
        require(expected_stages <= readback.stages.keys(), "missing observation boundary")
        require(not readback.errors, "read-only profile evidence incomplete")
        require(not ledger["readback"]["raw_global_findings_without_capture_values"],
                "global finding without raw capture values")
        require(not ledger["timed_out"] and not ledger["audit_denials"], "venue guard/deadline triggered")
        clean(agent, AGENT)
        clean(engine, COMFY)
        ledger["postflight_checkouts"] = {"agent": AGENT, "comfyui": COMFY}
        require(du(root) <= 2_000_000_000, "post-control scratch budget exceeded")
        status = 0  # complete diagnostic ledger ONLY, even if raw kit refused
    except BaseException as exc:
        ledger["errors"].append({"type": type(exc).__name__, "message": str(exc),
                                 "traceback": traceback.format_exc()})
        if readback is not None and "readback" not in ledger:
            ledger["readback"] = readback.report([])
    finally:
        # Keep raw files intact, including partial kit request/result on errors.
        ledger["artifacts"] = {}
        for path in sorted(out.rglob("*")):
            if path.is_file() and not path.is_symlink():
                ledger["artifacts"][str(path.relative_to(out))] = identity(path)
        ledger["scratch_bytes_before_ledger"] = du(root)
        ledger["exit"] = status
        encoded = (json.dumps(ledger, sort_keys=True, indent=2) + "\n").encode("utf-8")
        if ledger["scratch_bytes_before_ledger"] + len(encoded) + 4096 > 2_000_000_000:
            status = 1
            ledger["exit"] = status
            ledger["errors"].append({"type": "ScratchBudget", "message": "ledger may exceed scratch limit"})
        write(out / "diagnostic.json", ledger)
        if du(root) > 2_000_000_000:
            # A post-write race/size increase is a nonzero failure, explicitly
            # overriding the earlier ledger status without modifying raw files.
            (out / "scratch-budget-exceeded.txt").write_text("post-ledger scratch > 2000000000 bytes; exit 1\n")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(run_control("noop", __file__))
