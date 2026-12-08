"""Validation and deterministic normalization for the public H3 request."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from .spec import H3Spec


class H3RequestError(ValueError):
    """A fail-closed request error with a user-facing path.

    Carries ``code``, ``field`` and ``fix``; the host turns it into a structured
    Astrid error through ``astrid_error_fields`` (core never imports this class).
    """

    def __init__(
        self, message: str, *, code: str = "h3.request.invalid",
        field: str = "request", fix: str = "Correct the request using its v2 schema",
    ) -> None:
        super().__init__(message)
        self.code, self.field, self.fix = code, field, fix

    @property
    def cause(self) -> str:
        return str(self)

    message = cause

    def astrid_error_fields(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field, "fix": self.fix}

    def to_envelope(self) -> dict[str, Any]:
        """The canonical Astrid error envelope, built by the host's error type."""
        from .engine_facts import facts
        return facts().astrid_error(self).to_envelope()


@dataclass(frozen=True)
class H3Request:
    value: dict[str, Any]
    digest: str

    @property
    def canonical(self) -> H3Spec:
        """Return the typed intent view without changing value or identity."""
        from .spec import canonical_spec

        return canonical_spec(self)


#: What a continuation's take uses of its file. The file is always stored whole
#: (the lead-in is the source frames it continued from); see take.py.
LEAD_IN_MODES = ("drop", "keep")
DEFAULT_LEAD_IN = "drop"


def lead_in_mode(value: Any, path: str) -> str:
    """Validate ``output.lead_in``: ``"drop"`` or ``"keep"``."""
    if not isinstance(value, str) or value not in LEAD_IN_MODES:
        raise H3RequestError(f"{path} must be one of {list(LEAD_IN_MODES)}")
    return value


def _asset_ids(request: H3Request) -> list[str]:
    value = request.value
    result = [str(item["asset"]) for item in value["media"]]
    for item in value["media"]:
        for edit in item.get("edit", []):
            mask = edit.get("mask", {})
            if isinstance(mask, Mapping) and "asset" in mask:
                result.append(str(mask["asset"]))
    return list(dict.fromkeys(result))


def _object(value: Any, path: str, *, nullable: bool = False) -> dict[str, Any] | None:
    if value is None and nullable:
        return None
    if not isinstance(value, Mapping):
        raise H3RequestError(f"{path} must be an object")
    return dict(value)


def _unknown(value: Mapping[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        hint = ""
        if path == "output" and "clip_lead_in" in unknown:
            hint = ". Use astrid media trim <take> --range START,END with the range from h3/take.json"
        raise H3RequestError(f"{path} contains unsupported field(s): {', '.join(unknown)}{hint}")


def _nonblank(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise H3RequestError(f"{path} must be a non-empty string")
    return value.strip()


def _number(value: Any, path: str, *, minimum: float | None = None, exclusive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise H3RequestError(f"{path} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise H3RequestError(f"{path} must be finite")
    if minimum is not None and (result <= minimum if exclusive else result < minimum):
        operator = ">" if exclusive else ">="
        raise H3RequestError(f"{path} must be {operator} {minimum}")
    return result


def _refuse_retired_version(raw: Mapping[str, Any]) -> None:
    if raw.get("version") == 1:
        raise H3RequestError(
            "Request version 1 is no longer supported; rewrite it as request v2.",
            field="version", fix="Rewrite the request as request v2 (schemas/request.v2.json)",
        )


def normalize_request(
    raw: Mapping[str, Any], *, asset_modalities: Mapping[str, str] | None = None
) -> H3Request:
    """Admit a request v2 document; every other version is refused."""
    if not isinstance(raw, Mapping):
        raise H3RequestError("request must be an object")
    _refuse_retired_version(raw)
    if raw.get("version") == 2:
        from .request_v2 import normalize_v2

        return normalize_v2(raw, asset_modalities=asset_modalities)
    raise H3RequestError("version must be 2", field="version")


def load_request_document(path: str | Path) -> dict[str, Any]:
    """Read the caller's JSON/YAML mapping without applying normalization.

    Orchestrators that pass a request to a child must preserve the caller's
    document. The normalized v2 form contains derived fields that are not
    valid in a fresh public request.
    """
    source = Path(path).expanduser().resolve(strict=True)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise H3RequestError(f"cannot read request {source}: {exc}") from exc
    try:
        if source.suffix.lower() in {".yaml", ".yml"}:
            try:
                import yaml  # type: ignore
            except ImportError as exc:
                raise H3RequestError("YAML requests require PyYAML; use JSON or install PyYAML") from exc
            raw = yaml.safe_load(text)
        else:
            raw = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise H3RequestError(f"request is not valid JSON/YAML: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise H3RequestError("request must be an object")
    _refuse_retired_version(raw)
    return dict(raw)


def load_request(
    path: str | Path, *, asset_modalities: Mapping[str, str] | None = None
) -> H3Request:
    return normalize_request(
        load_request_document(path), asset_modalities=asset_modalities
    )


#: The scalar settings one request field can be replaced with (``prompt`` aside).
_V2_SCALAR_SETTINGS = frozenset({"model", "steps", "seed", "sampler", "scheduler", "guidance_scale",
                                 "guidance", "cfg", "video_shift", "audio_shift"})


def with_request_field(document: Mapping[str, Any], field: str, value: Any) -> dict[str, Any]:
    """A copy of a public request document with exactly one field replaced.

    ``prompt`` is the generation prompt; any other name is a scalar setting
    (``settings`` in v2, ``overrides`` in v1). Validation stays with
    :func:`normalize_request`, which every admission runs.
    """
    raw = json.loads(json.dumps(dict(document)))
    v2 = raw.get("version") == 2
    if field == "prompt":
        if v2:
            raw["prompt"] = value
        else:
            raw["content"] = _object(raw.get("content", {}), "content") or {}
            raw["content"]["prompt"] = value
        return raw
    allowed = _V2_SCALAR_SETTINGS if v2 else _OVERRIDES
    key = "settings" if v2 else "overrides"
    if field not in allowed:
        raise H3RequestError(f"cannot vary {field!r}; vary prompt or one of {key}: {', '.join(sorted(allowed))}",
                             field=field)
    raw[key] = _object(raw.get(key, {}), key) or {}
    raw[key][field] = value
    return raw
