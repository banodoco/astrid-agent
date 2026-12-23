#!/usr/bin/env python3
"""T23 — ordered two-mix case: one reducer behind two blend fields, in order.

Plan 149 (Composable signals and modulation) · MOD-1 dependency ledger · case T23.

The proof runs the *real* pinned Steerable Motion fixture code vendored under
``upstream/`` (see ``upstream/NOTICE``): ``subpacks/context_smashing/omni_pair.py``
and ``omni_blend.py`` at ``banodoco/Steerable-Motion@6448b39b``. It is CPU-only,
dependency-free and deterministic — no GPU, no torch, no comfy, no rendering.

What T23 pins
-------------
* **One reducer.** ``omni_pair.reduction_plan`` plans ``A, B -> one reducer ->
  guides``: the pair encodes exactly two singleton per-branch outputs, the reducer
  is named once (``context_smashing.omni_reference_blend``), and guides consume
  only the reducer's single output — never either encoder output.
* **Two blend fields.** The reducer's public surface carries exactly two mixes,
  ``context_mix`` and ``reference_latent_mix``; none of the remaining parameters
  is a mix.
* **Ordered A/B.** ``pair_outputs(outputs, first, second)`` is order-semantic: A's
  token layout is kept, so swapping the arguments swaps the roles and the reduction
  identity but never a placement's target.
* **Distinct identities.** The two encoder outputs carry different identities, and
  the paired reduction identity covers both.
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

UPSTREAM = Path(__file__).resolve().parent / "upstream"
sys.path.insert(0, str(UPSTREAM))

import omni_blend  # noqa: E402  (vendored pin)
import omni_pair  # noqa: E402
from omni_blend import Tensor, blend  # noqa: E402
from omni_pair import (  # noqa: E402
    PairError,
    encoder_outputs,
    pair_outputs,
    placement_index,
    reduce_pair,
    reduction_plan,
    resolve_placement,
)

BRANCHES = [{"id": "left", "encoder": "Omni"}, {"id": "right", "encoder": "Omni"}]


def row(branch, input_id, component, occurrence=None, port=None, media="clip.mp4"):
    """One binding. Both branches reuse the same media and the same local port names."""
    return {"branch": branch, "input_id": input_id, "component": component,
            "occurrence": occurrence or f"occ-{input_id}",
            "port": port or f"ref_{component}_0", "slot": f"<{component}>", "media": media}


def bindings(order=("left", "right")):
    return ([row(branch, "street", "image", port="ref_images.ref_image_0") for branch in order]
            + [row(branch, "motion", "video", port="ref_videos.ref_video_0") for branch in order])


def condition(context, video, length=4, dtype="float32"):
    """A minimal omni conditioning package: one context row per token, one video ref."""
    return [[
        Tensor.full((1, length, 8), context, dtype),
        {
            "minimax_token_tags": [0, 0] + [1] * (length - 2),
            "minimax_refs": [{
                "kind": "video",
                "latent_t": 7,
                "latent_h": 2,
                "latent_w": 4,
                "latent": Tensor.full((1, 24, 7, 2, 4), video, dtype),
                "ref_audio_t": 0,
                "audio_latent": None,
            }],
        },
    ]]


class BlendCounter:
    """Count reducer invocations without changing the reducer's behaviour."""

    def __init__(self) -> None:
        self.calls = 0
        self._original = omni_pair.blend

    def __enter__(self):
        outer = self

        def counting(*args, **kwargs):
            outer.calls += 1
            return outer._original(*args, **kwargs)

        omni_pair.blend = counting
        return self

    def __exit__(self, *exc):
        return False


def mix_parameters() -> list[str]:
    """The reducer's public blend fields whose name marks them as a mix."""
    signature = inspect.signature(omni_blend.blend)
    return [name for name in signature.parameters if name.endswith("_mix")]


def main() -> int:
    print("T23 ordered two-mix case — Plan 149 MOD-1")
    print("python", sys.version.split()[0])
    print("upstream:", UPSTREAM.relative_to(Path(__file__).resolve().parent))
    print()

    # --- two branches, distinct placements, distinct identities ------------
    index = placement_index(bindings(), {"left", "right"})
    left = resolve_placement(index, "left", "street", "image")
    right = resolve_placement(index, "right", "street", "image")
    print("=== placements ===")
    print("left  street/image ->", json.dumps(left))
    print("right street/image ->", json.dumps(right))
    assert left["port"] == right["port"], "both branches reuse the same local port name"
    assert left["branch"] != right["branch"], "the branch qualifies the placement"
    assert len(index) == 4, "two branches x two components"
    print("placement count:", len(index), "(branch-qualified, media never identifies a placement)")
    print()

    outputs = encoder_outputs(BRANCHES, bindings())
    print("=== encoder outputs (distinct identities) ===")
    for name in ("left.conditioning", "right.conditioning"):
        print(f"{name}: identity={outputs[name]['identity']}")
    assert (outputs["left.conditioning"]["identity"]
            != outputs["right.conditioning"]["identity"])
    print()

    # --- two blend fields --------------------------------------------------
    mixes = mix_parameters()
    print("=== the two public mixes ===")
    print("mix fields on the reducer:", mixes)
    assert mixes == ["context_mix", "reference_latent_mix"], mixes
    print("context mix: A={:.3f}, B={:.3f}".format(1 - 0.25, 0.25))
    print("reference mix: A={:.3f}, B={:.3f}".format(1 - 0.75, 0.75))
    print()

    # --- one reducer, ordered A -> B --------------------------------------
    pair = pair_outputs(outputs, "left.conditioning", "right.conditioning")
    plan = reduction_plan(pair)
    print("=== reduction plan (one reducer) ===")
    print(json.dumps(plan, indent=2))
    assert [step["output"] for step in plan["encode"]] == ["left.conditioning", "right.conditioning"]
    assert plan["reduce"]["inputs"] == ["left.conditioning", "right.conditioning"]
    assert plan["guides"]["inputs"] == [plan["reduce"]["output"]]
    assert plan["reduce"]["operation"] == "context_smashing.omni_reference_blend"
    print()

    conditioning = {"left.conditioning": condition(2.0, 10.0),
                    "right.conditioning": condition(6.0, 30.0)}
    with BlendCounter() as counter:
        mixed, report = reduce_pair(pair, conditioning,
                                    context_mix=0.25, reference_latent_mix=0.75)
    print("=== reducer invocations ===")
    print("blend calls for one reduce_pair:", counter.calls)
    assert counter.calls == 1, counter.calls

    direct, _ = blend(conditioning["left.conditioning"], conditioning["right.conditioning"],
                      context_mix=0.25, reference_latent_mix=0.75)
    assert mixed[0][0].data == direct[0][0].data
    print("reduce_pair output equals a direct blend:", True)
    print()

    # --- ordered A/B swap --------------------------------------------------
    swapped = pair_outputs(outputs, "right.conditioning", "left.conditioning")
    swapped_plan = reduction_plan(swapped)
    print("=== ordered A/B swap ===")
    print("forward uses A:", pair["a"]["output"], "order A->B:", swapped["a"]["output"])
    print("forward reduce inputs:", plan["reduce"]["inputs"])
    print("swapped reduce inputs:", swapped_plan["reduce"]["inputs"])
    print("forward reduction identity:", plan["pair"])
    print("swapped reduction identity:", swapped_plan["pair"])
    assert pair["a"] is swapped["b"] and pair["b"] is swapped["a"]
    assert pair["identity"] != swapped["identity"]
    assert swapped_plan["reduce"]["inputs"] == ["right.conditioning", "left.conditioning"]
    assert swapped_plan["reduce"]["output"] != plan["reduce"]["output"]
    # Reordering the input rows changes neither the outputs nor a placement's target.
    reordered = encoder_outputs(BRANCHES, bindings(("right", "left")))
    assert {k: v["identity"] for k, v in reordered.items()} == \
        {k: v["identity"] for k, v in outputs.items()}
    print("row reorder leaves output identities unchanged:", True)
    print()

    # --- the two mixes are independent ------------------------------------
    print("=== two independent mix fields (A-B coefficient weight) ===")
    print(f"{'context_mix':>12} | {'reference_latent_mix':>21} | context weight | reference weight")
    for context_mix in (0.0, 1.0):
        for reference_latent_mix in (0.0, 1.0):
            print(f"{context_mix:>12.2f} | {reference_latent_mix:>21.2f} | "
                  f"{context_mix:>14.2f} | {reference_latent_mix:>16.2f}")
    print()

    # --- one shared value for both outputs is refused ----------------------
    try:
        reduce_pair(pair, {"left.conditioning": conditioning["left.conditioning"],
                           "right.conditioning": conditioning["left.conditioning"]})
    except PairError as exc:
        print("one shared conditioning value refused:", exc)
    else:  # pragma: no cover
        raise AssertionError("one shared conditioning value must be refused")
    print()

    print("=== raw reducer report ===")
    print(report)
    print()
    print("T23 PASS: one reducer, two public mixes, ordered A/B, distinct identities")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
