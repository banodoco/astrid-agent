"""Controller-only Dials preflight; no upstream imports, installation or worker I/O.

The current base supplies neither admitted data-point-to-worker bindings nor
an exact row-dependent footprint/cost projection. Never turn a source audit
into a success receipt. See data/source-contract.json for the pinned evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


def _finite(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def read_dial_info(blob: bytes, expected_sha256: str) -> dict[str, Any]:
    """Project intent from exact, caller-supplied asset bytes; never load tensors.

    Legacy files without dial_info give unknown strengths, not guessed defaults.
    This is metadata inspection, not proof that the model accepts the tensor.
    """
    if hashlib.sha256(blob).hexdigest() != expected_sha256:
        raise ValueError("dial asset SHA256 differs from its data point")
    if len(blob) < 8:
        raise ValueError("dial asset has no safetensors header")
    size = int.from_bytes(blob[:8], "little")
    if not 0 < size <= min(len(blob) - 8, 1024 * 1024):
        raise ValueError("dial asset header length is invalid")
    header = json.loads(blob[8:8 + size])
    if not isinstance(header, dict):
        raise ValueError("dial asset header must be an object")
    keys = set(header) - {"__metadata__"}
    if keys not in (
        {"diffusion_model.token_refiner.dials_shift"},
        {"diffusion_model.condition_proj.diff_b"},
    ):
        raise ValueError("dial asset is not an H3 pre/post dial")
    tensor = header[next(iter(keys))]
    if not isinstance(tensor, dict):
        raise ValueError("dial tensor header must be an object")
    if (tensor.get("dtype") != "BF16" or tensor.get("shape") != [5376]
            or tensor.get("data_offsets") != [0, 10752]
            or len(blob) != 8 + size + 10752):
        raise ValueError("dial asset does not have the pinned H3 dial shape")
    metadata = header.get("__metadata__", {})
    if not isinstance(metadata, dict) or any(not isinstance(value, str) for value in metadata.values()):
        raise ValueError("dial asset metadata must contain strings")
    if metadata.get("model_family", "MiniMax H3") != "MiniMax H3":
        raise ValueError("dial asset belongs to another model family")
    info = json.loads(metadata["dial_info"]) if "dial_info" in metadata else {"version": 2}
    if not isinstance(info, dict) or type(info.get("version")) is not int or info["version"] != 2:
        raise ValueError("dial_info version 2 required")
    result: dict[str, Any] = {"version": 2}
    for key, limit in (("description", 2000), ("negative", 60), ("positive", 60)):
        value = info.get(key, "")
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"invalid dial_info {key}")
        result[key] = value
    for side in ("neg", "pos"):
        source = info.get(side, {})
        if not isinstance(source, dict):
            raise ValueError(f"invalid dial_info {side}")
        values = {key: source.get(key) for key in ("useful", "overcook")}
        for value in values.values():
            if value is not None and (not _finite(value) or not 0 < value <= 20):
                raise ValueError(f"invalid dial_info {side} strength")
        useful, overcook = values["useful"], values["overcook"]
        if useful is not None and overcook is not None and overcook < useful:
            raise ValueError(f"dial_info {side} overcook is below useful")
        result[side] = values
    evidence = info.get("evidence")
    if evidence not in (None, "creator", "one-seed", "multi-seed", "multi-scene"):
        raise ValueError("invalid dial_info evidence")
    kind = info.get("kind")
    if kind not in (None, "look", "light", "weather", "motion", "camera", "voice", "other"):
        raise ValueError("invalid dial_info kind")
    result.update(evidence=evidence, kind=kind)
    return result


def class_collisions(
    declared: Sequence[str], other: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """Compare declared classes, not repository display names or folder names."""
    classes = set(declared)
    return {
        owner: sorted(overlap)
        for owner, nodes in sorted(other.items())
        if (overlap := classes.intersection(nodes))
    }


def rack_owner_refusal(
    rack_classes: Sequence[str],
    other: Mapping[str, Sequence[str]],
    verified_owners: Sequence[str],
) -> str | None:
    """Policy over host-supplied inventories; does not authenticate receipts.

    MAINodes owns colliding MAIDial nodes (ownership.py:27-69); standalone
    receipts cannot qualify that provider. Unknown duplicate owners refuse too.
    """
    collisions = class_collisions(rack_classes, other)
    for owner, nodes in collisions.items():
        if owner == "ComfyUI-MAINodes" and owner in verified_owners:
            continue
        return f"{owner} owns or collides on {', '.join(nodes)}; exact provider receipts required"
    return None


def rack_rule_refusal(
    rows: Sequence[Mapping[str, Any]],
    *,
    scope: str = "global",
    loop_owns_arrangement: bool = False,
    modes: Mapping[str, str] | None = None,
    block_count: int | None = None,
    audio_bound: bool = False,
) -> str | None:
    """Source checks on typed metadata, before any graph, file access or claim."""
    if scope != "global":
        return "Dial Rack patches the model globally; per-branch scope is unsupported (nodes.py:119-156)"
    active = [r for r in rows if r.get("on", True) and (r.get("hold") or r["strength"] != 0)]
    if any(r.get("solo") for r in active):
        active = [r for r in active if r.get("solo")]
    timed = [r for r in active if r.get("time")]
    holds = any(r.get("hold") for r in active)
    if timed and loop_owns_arrangement:
        return "Time curves use the sampler's latent shapes; self-arranging loops cannot rebase that clock (timecurve.py:189-207)"
    if holds and timed:
        return "Hold rows and time curves cannot share a rack (nodes.py:159-165)"
    if holds and any(r.get("envelope") is not None for r in active):
        return "Hold rows and step envelopes cannot share a rack (nodes.py:135-138)"
    for row in active:
        dial = row["dial"]
        clock_refusal = _clock_rule_refusal(row)
        if clock_refusal:
            return f"{dial}: {clock_refusal}"
        if row.get("time") and (row.get("envelope") is not None or row.get("blocks") is not None):
            return f"{dial}: a time curve cannot also use an envelope or block strengths (nodes.py:164-166)"
        if modes is not None and modes.get(dial) == "pre" and (
            row.get("hold") or any(row.get(k) is not None for k in ("time", "envelope", "blocks"))
        ):
            return f"{dial}: pre-refiner rows cannot use holds, envelopes, blocks or time (nodes.py:124-127; envelopes.py:185-187; blocks.py:94-103; timecurve.py:236-239)"
        blocks = row.get("blocks")
        if blocks is not None and block_count is not None and len(blocks) != block_count:
            return f"{dial}: block profile must match the model block count (blocks.py:103-105)"
        if row.get("time", {}).get("type") == "audio" and not audio_bound:
            return f"{dial}: audio-driven time curve needs a bound curve_audio input (timecurve.py:240-243)"
    return None


def admit_make(_facts: Mapping[str, Any]) -> str:
    return (
        "Make Dial is unavailable: named prompt/picture/video nodes write models/loras/dials; "
        "unnamed outputs are only in-memory DIAL values. No managed asset action yet "
        "(dials/nodes.py:234-250,316-337,369-381; dials/core.py:301-308)."
    )


def admit_rack(facts: Mapping[str, Any]) -> str:
    params = facts.get("parameters", {}).get("dials.rack", {})
    reason = rack_rule_refusal(params.get("rows", ()), scope=params.get("scope", "global"))
    if reason:
        return reason
    return (
        "Dial Rack unavailable: pinned MAIDialRack resolves filenames in the LoRA root "
        "(dials/nodes.py:50-58); no admitted data-point-to-worker binding, effective "
        "provider ownership receipt or row-dependent footprint/cost proof in this base."
    )


def dial_intent(blob: bytes, expected_sha256: str) -> dict[str, str]:
    """Author a content point's intent from its exact pinned header.

    The current H3 public intent index carries these three authored text fields,
    not structured data_points. This utility is for content-pack authoring;
    it is not a host admission, download, worker binding or inference receipt.
    """
    info = read_dial_info(blob, expected_sha256)

    def shown(value: Any) -> str:
        return "unknown" if value is None or value == "" else str(value)

    def side(label: str, key: str) -> str:
        values = info[key]
        return (
            f"{label} end: {shown(info[label])}; useful={shown(values['useful'])}; "
            f"overcook={shown(values['overcook'])}"
        )

    return {
        "line": "Browse pinned steering dials (beta).",
        "choose_when": (
            f"{shown(info['description'])}. {side('negative', 'neg')}. "
            f"{side('positive', 'pos')}. Kind: {shown(info['kind'])}."
        ),
        "gives_up": (
            f"Evidence: {shown(info['evidence'])}. "
            "Strengths are header metadata, not a guarantee of generated output."
        ),
    }


def _point_rule(points: Any, *, minimum: int, normalized: bool) -> bool:
    """Check finite, ordered clock keys before handing a row to the pinned node."""
    if not isinstance(points, (list, tuple)) or len(points) < minimum:
        return False
    last = None
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            return False
        time, value = point
        if not _finite(time) or not _finite(value):
            return False
        if normalized and not 0 <= time <= 1:
            return False
        if last is not None and time <= last:
            return False
        last = time
    return True


def _clock_rule_refusal(row: Mapping[str, Any]) -> str | None:
    """Reject the source's malformed envelope and time specs without execution."""
    envelope = row.get("envelope")
    if envelope is not None:
        kind = envelope.get("type") if isinstance(envelope, Mapping) else envelope
        if kind not in ("constant", "early", "late", "bell", "manual"):
            return "unknown step envelope (envelopes.py:31-45)"
        if kind == "manual" and (
            not isinstance(envelope, Mapping)
            or not _point_rule(envelope.get("points"), minimum=2, normalized=True)
        ):
            return "manual envelope requires two finite increasing progress keys in [0, 1] (envelopes.py:39-46)"
        if isinstance(envelope, Mapping):
            smooth = envelope.get("smooth", 0)
            if not _finite(smooth) or not 0 <= smooth <= 1:
                return "step envelope smoothing must be in [0, 1] (envelopes.py:80-85)"
    time = row.get("time")
    if time:
        if not isinstance(time, Mapping):
            return "time curve must be an object (timecurve.py:43-74)"
        steps = time.get("steps", 2)
        if type(steps) is not int or steps < 1:
            return "time curve steps must be a positive integer (timecurve.py:46-48)"
        if time.get("audio", "follow") not in ("follow", "protect"):
            return "time curve audio must be follow or protect (timecurve.py:49-50)"
        kind = time.get("type")
        if kind == "keys":
            if not _point_rule(time.get("points"), minimum=1, normalized=False):
                return "time curve requires finite strictly increasing keys (timecurve.py:51-55)"
            if time.get("unit", "normalized") not in ("seconds", "normalized"):
                return "time curve keys require seconds or normalized units (timecurve.py:56-60)"
            if time.get("interp", "linear") not in ("linear", "step"):
                return "time curve interpolation must be linear or step (timecurve.py:56-60)"
            smooth = time.get("smooth", 0)
            if not _finite(smooth) or not 0 <= smooth <= 1:
                return "time curve smoothing must be in [0, 1] (timecurve.py:61-62)"
        elif kind == "audio":
            if time.get("feature", "onset") not in ("rms", "onset", "low", "mid", "high"):
                return "unknown audio curve feature (timecurve.py:64-67)"
            for key, default in (("gain", 1), ("offset", 0), ("threshold", 0),
                                 ("attack", 0.01), ("release", 0.15)):
                value = time.get(key, default)
                if (not _finite(value) or key == "threshold" and not 0 <= value < 1
                        or key in ("attack", "release") and value < 0):
                    return f"invalid audio curve {key} (timecurve.py:68-71)"
        else:
            return "unknown time curve type (timecurve.py:72-73)"
    return None
