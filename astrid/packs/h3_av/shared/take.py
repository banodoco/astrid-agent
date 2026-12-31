"""A continuation take: which part of its stored file is the new performance.

The H3 continuation file always starts with the source frames it continued
from (the lead-in), then the generated performance. The file is stored whole so
the lead-in can be verified against the source. ``output.lead_in`` says what the
take *uses*:

- ``"drop"`` (default): the take's range is the generated span only, taken from
  the composition manifest's ``changed_permissions.video`` (seconds into the file).
- ``"keep"``: the take's range is the whole file.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .request import DEFAULT_LEAD_IN, LEAD_IN_MODES, H3RequestError


class TakeError(ValueError):
    """The take's evidence cannot give a single, honest range."""


def is_continuation(request_value: Mapping[str, Any]) -> bool:
    """A v1 continue operation or a v2 preserved prefix with a generated suffix."""
    if request_value.get("version") == 2:
        from .request_v2 import has_preserved_video_prefix

        return has_preserved_video_prefix(request_value.get("media", []), request_value.get("duration"))
    return request_value.get("operation") == "continue"


def lead_in_of(request_value: Mapping[str, Any]) -> str:
    """The take's lead-in mode from a normalized request (default ``drop``)."""
    mode = (request_value.get("output") or {}).get("lead_in", DEFAULT_LEAD_IN)
    if mode not in LEAD_IN_MODES:
        raise H3RequestError(f"output.lead_in must be one of {list(LEAD_IN_MODES)}")
    return mode


def video_duration(probe: Any) -> float | None:
    """Seconds of the video stream (frames / fps) when known, else the container duration.

    Audio can run past the last video frame, which would put ``keep``'s end off
    the frame grid; the video stream's own length is the honest end.
    """
    frames, rate = getattr(probe, "frames", None), getattr(probe, "fps_rational", None)
    if frames and rate and rate[0] and rate[1]:
        return frames * rate[1] / rate[0]
    return getattr(probe, "duration_seconds", None)


def take_range(composition: Mapping[str, Any], *, lead_in: str, media_duration: float | None) -> list[float]:
    """``[start, end]`` seconds into the take's media.

    ``drop`` uses the one generated video span from the composition manifest;
    ``keep`` uses ``[0, duration]`` of the media actually stored.
    """
    if composition.get("kind") != "h3_av_composition":
        raise TakeError("composition evidence is not an H3 composition manifest")
    if lead_in == "keep":
        if media_duration is None or media_duration <= 0:
            raise TakeError("keep needs the stored media's duration")
        return [0.0, round(float(media_duration), 6)]
    if lead_in != "drop":
        raise TakeError(f"unknown lead_in {lead_in!r}")
    spans = (composition.get("changed_permissions") or {}).get("video") or []
    if len(spans) != 1:
        raise TakeError(f"drop needs exactly one generated video span, found {len(spans)}")
    start, end = float(spans[0][0]), float(spans[0][1])
    if not 0 <= start < end:
        raise TakeError(f"generated span {start}..{end} is not a forward range")
    return [start, end]


def selected_range(request_value: Mapping[str, Any], composition: Mapping[str, Any], *,
                   media_duration: float | None) -> list[float]:
    """``[start, end]`` seconds a verified take selects from its stored media.

    A continuation selects what its lead-in names. Any other request selects
    its one generated video span, or the whole stored media when it generated
    none or several.
    """
    if is_continuation(request_value):
        return take_range(composition, lead_in=lead_in_of(request_value), media_duration=media_duration)
    spans = (composition.get("changed_permissions") or {}).get("video") or []
    return take_range(composition, lead_in="drop" if len(spans) == 1 else "keep", media_duration=media_duration)


def write_take_report(out_dir: Path, report: Mapping[str, Any]) -> Path:
    path = Path(out_dir) / "take.json"
    path.write_text(json.dumps(dict(report), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


_RECEIPT_KIND = "h3_av_receipt"


def _receipt_digest(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps({k: v for k, v in body.items() if k != "digest"}, sort_keys=True,
                                     separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def build_receipt(*, verification: Mapping[str, Any], composition: Mapping[str, Any], selected_range: list[float]) -> dict[str, Any]:
    """The self-contained receipt of one verified take.

    It carries what a reader needs without the compiled graph: the verified
    media id and digest, the dimensions, timing and audio policy that
    verification measured on the candidate, the selected range and one row per
    pass. Nothing here is taken from the request or the plan.
    """
    if verification.get("status") != "verified":
        raise TakeError("only a verified candidate has a receipt")
    candidate = verification.get("candidate_sha256")
    declared = (composition.get("candidate") or {}).get("sha256")
    if not isinstance(candidate, str) or candidate != declared:
        raise TakeError("verification and composition name different candidates")
    pass_receipt = verification.get("pass_receipt")
    if not isinstance(pass_receipt, Mapping) or not pass_receipt.get("passes"):
        raise TakeError("verification carries no pass receipt")
    video = (verification.get("coverage") or {}).get("video") or {}
    measured = {key: video.get(key) for key in ("width", "height", "fps", "frames", "duration")}
    if any(value is None for value in measured.values()):
        raise TakeError("verification did not measure the candidate's dimensions and timing")
    exact = (verification.get("preservation") or {}).get("exact_delivery") or {}
    audio = exact.get("audio")
    if isinstance(audio, Mapping) and "rate" in audio and "channels" in audio:
        measured_audio = {"rate": audio["rate"], "channels": audio["channels"],
                          "policy": audio.get("policy", "job-sample-rate"), "samples": audio.get("samples")}
    else:
        stream = (verification.get("coverage") or {}).get("audio") or {}
        if stream.get("sample_rate") is None:
            raise TakeError("verification did not measure the candidate's audio")
        measured_audio = {"rate": stream["sample_rate"], "channels": stream.get("channels"),
                          "policy": "measured-container", "samples": None}
    start, end = selected_range
    body = {"kind": _RECEIPT_KIND, "schema_version": 1,
            "media": {"id": f"sha256:{candidate}", "sha256": candidate},
            "delivery": measured,
            "audio": measured_audio,
            "range": [float(start), float(end)],
            "passes": [dict(row) for row in pass_receipt["passes"]],
            "ownership": dict(pass_receipt.get("ownership") or {})}
    return {**body, "digest": _receipt_digest(body)}


def write_receipt(out_dir: Path, receipt: Mapping[str, Any]) -> Path:
    path = Path(out_dir) / "receipt.json"
    path.write_text(json.dumps(dict(receipt), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def read_receipt(source: Path | str | Mapping[str, Any], *, project: Any = None,
                 media_rows: Any = None) -> dict[str, Any]:
    """Read a receipt in a fresh process with no preparation, compilation or graph.

    The receipt's own digest and every pass row are re-checked. The media id
    resolves through the SDK's one media-id contract: against ``media_rows``
    when given (a unique prefix, bare digest or canonical id all work),
    otherwise it is normalised from the receipt's digest.
    """
    from astrid.sdk.media_ids import MediaIdError, canonical_digest, resolve_project_media

    from .compose import CompositionError, check_pass_rows

    value = source if isinstance(source, Mapping) else json.loads(Path(source).read_text(encoding="utf-8"))
    if not isinstance(value, Mapping) or value.get("kind") != _RECEIPT_KIND or value.get("schema_version") != 1:
        raise TakeError("not an H3 receipt")
    if value.get("digest") != _receipt_digest(value):
        raise TakeError("receipt digest does not match its content")
    media = value.get("media") or {}
    digest = canonical_digest(media.get("sha256"))
    if digest is None or media.get("id") != digest:
        raise TakeError("receipt media id is not its verified digest")
    if media_rows is not None:
        try:
            row = resolve_project_media(media_rows, project, digest)
        except MediaIdError as exc:
            raise TakeError(f"receipt media is not in the project: {exc.message}") from exc
        digest = canonical_digest(row.get("digest")) or canonical_digest(row.get("object_id")) or digest
    try:
        passes = check_pass_rows(value.get("passes"))
    except CompositionError as exc:
        raise TakeError(str(exc)) from exc
    delivery, audio = value.get("delivery") or {}, value.get("audio") or {}
    return {"media_id": digest, "digest": digest.removeprefix("sha256:"),
            "width": delivery.get("width"), "height": delivery.get("height"),
            "timing": {key: delivery.get(key) for key in ("fps", "frames", "duration")},
            "audio_policy": {key: audio.get(key) for key in ("rate", "channels", "policy")},
            "range": list(value["range"]), "passes": [dict(row) for row in passes],
            "ownership": dict(value.get("ownership") or {})}


__all__ = ["TakeError", "build_receipt", "is_continuation", "lead_in_of", "read_receipt", "selected_range", "take_range",
           "video_duration", "write_receipt", "write_take_report"]
