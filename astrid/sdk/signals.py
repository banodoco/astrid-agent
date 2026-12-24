"""Authoring SDK for Plan 149 signals — the ``@signal`` envelope.

Plan 149 *Composable signals and modulation*, card **MOD-2** ("Specify the
smallest transferable result and the authoring surface", route S), ships the
authoring surface a pack uses to publish a **Signal** — the producer-authored
record of *what changes, and when*. The candidate revision is
``astrid.signal/candidate-1`` together with ``binding_version: 2``; it is
**not frozen** — ``149-RS1`` evaluates it, and a change bumps the version
and replays the consumers deliberately. No persisted format exists before
that review passes.

The module is deliberately tiny and pure: it imports no execution, pack or
loader machinery, performs no I/O, and holds no process state. It carries the
envelope and the refusals the contract attributes to the authoring surface,
and nothing else:

* :func:`signal` — the ``@signal(kind=..., quantity=..., time_authority=...)``
  decorator a producer applies to its action. It records a
  :class:`SignalDeclaration`; it never runs the producer.
* :class:`SignalEnvelope` — the full ``signal:`` block of the worked example,
  with the fields the **host** fills (source digest, rational timebase,
  provenance, settings and UI parameter controls) kept separate from the
  fields the **author** declares. ``timing_uncertainty`` is always
  ``unknown`` and is never inferred from resolution or time authority.
* :func:`operator` / :class:`OperatorDeclaration` — the agent-owned, pure
  ``operator`` extension point: a pack's **contribution** to it, whose entry is
  a pure action with named inputs, no I/O, no undeclared randomness and a
  **code** digest (host-filled from the pack-digest custody), recomputed under
  ``follow``.
* :class:`OperatorInput` / :class:`ProjectionKey` — the typed input references
  (``{signal, follow}`` or ``{pinned}``, never a bare name) and the projection
  key: the RS1.1 ``ProjectionIdentity`` plus the operator's code digest and its
  inputs, so one byte of changed operator code is a different key. ``resolve_operator_inputs``
  (T27) recomputes the inputs after a song swap; ``freeze_operator_output`` /
  ``retry_from_frozen`` / ``regenerate_operator_output`` keep a retry on the
  frozen output and refuse a regenerate by operator name (T28).
* :class:`TargetDescriptor` — the pack-owned sampling spec and lowering
  preset, including the target-owned ``reduction`` (``mean`` / ``peak`` /
  ``center``) that retargeting must not carry wrongly. The target id is a
  namespaced, versioned reference (``acme.dial@1``) and the grouping is host
  data (:class:`SamplingSpec` requires ``cells``), so the SDK's own defaults
  carry no resource or H3 term.

Every refusal is a :class:`SignalContractError` that names a stable ``code``,
the controls or fields involved, and one concrete remedy — never a silent
default and never a coercion. A value authored on a frozen scalar operation
outside its declared domain is refused rather than clamped
(``scalar_operation_out_of_range``); a dynamic binding sent to a scalar-only
operation is refused before submission (``dynamic_binding_on_scalar``).

Parsing is closed in the same way: ``from_dict`` refuses a value it would have
to coerce (``coercion_refused``), a non-finite number, a cue outside the
half-open timebase, and a field the contract does not name (``unknown_field``),
so a parse never drops data and the round trip stays lossless.

Authority: ``plans/149-composable-signals-and-modulation/plan.md``
("Developer extension surface", "One pipeline, three stages",
"Pre-RS1 host-neutral resource contract") and
``evidence/149-mod2-contract/contract.md`` in ``banodoco/astrid-agent``.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar, cast

from astrid.core.receipts.canonical import canonical_json, parse_json
from astrid.sdk.resource_contract import ProjectionIdentity, validate_input_ref

__all__ = [
    "BINDING_VERSION",
    "NAMED_TIME_AUTHORITIES",
    "LOWERING_PRESETS",
    "REDUCERS",
    "SIGNAL_KINDS",
    "SIGNAL_SCHEMA",
    "TIMING_UNCERTAINTY_UNKNOWN",
    "CurveKey",
    "FrozenOperatorOutput",
    "HostFill",
    "Lowering",
    "Normalization",
    "OperatorDeclaration",
    "OperatorInput",
    "ParameterControl",
    "ProjectionKey",
    "Provenance",
    "RationalRate",
    "SamplingSpec",
    "SignalContractError",
    "SignalDeclaration",
    "SignalEnvelope",
    "SignalEvent",
    "Source",
    "TargetDescriptor",
    "Timebase",
    "build_envelope",
    "freeze_operator_output",
    "operator",
    "regenerate_operator_output",
    "resolve_operator_inputs",
    "retry_from_frozen",
    "signal",
    "validate_curve",
    "validate_declaration",
    "validate_envelope",
    "validate_events",
    "validate_operator",
    "validate_operator_input",
    "validate_projection_key",
    "validate_scalar_operation",
    "validate_target_id",
    "validate_time_authority",
]

# ---------------------------------------------------------------------------
# Candidate revision constants
# ---------------------------------------------------------------------------

SIGNAL_SCHEMA = "astrid.signal/candidate-1"
"""The candidate schema id this module authors (``149-RS1`` approves or rejects it)."""

BINDING_VERSION = 2
"""The candidate ``binding_version``; approved together with :data:`SIGNAL_SCHEMA`."""

SIGNAL_KINDS: tuple[str, ...] = ("events", "curve")
"""v1 supports time-stamped ``events`` and scalar ``curve`` signals."""

NAMED_TIME_AUTHORITIES: tuple[str, ...] = ("decoded_audio", "cfr_video_frames")
"""Time authorities the plan names. The set is **open** — a producer MUST declare
its authority rather than let a consumer infer one — but these are the two values
in scope for v1 exact sync."""

REMOVED_TIME_AUTHORITIES: tuple[str, ...] = ("reference_media_time",)
"""Time authorities an earlier revision allowed and v1 removes. Declaring one is
refused **by name** at authoring time; both consumers refuse it too."""

TIMING_UNCERTAINTY_UNKNOWN = "unknown"
"""``timing_uncertainty`` is always ``unknown`` in the candidate: it MUST NOT be
inferred from the observation resolution or the time authority."""

REDUCERS: tuple[str, ...] = ("mean", "peak", "center")
"""Permitted target-owned reducers. The reducer belongs to the target, never to
the creator, so retargeting cannot carry the wrong reduction."""

LOWERING_PRESETS: tuple[str, ...] = (
    "scalar_per_frame",
    "scalar_per_group",
    "constant_only",
    "events_per_frame",
    "custom",
)
"""Permitted lowering presets plus the custom-lowering escape hatch.

``scalar_per_group`` names the *shape* of the result — one scalar per cell. The
grouping itself is host data, named by :class:`SamplingSpec`'s ``cells``, so no
preset carries a resource or pack identity. ``custom`` defers to a pack
lowering, which :class:`Lowering` requires by versioned reference.
"""

# ---------------------------------------------------------------------------
# Refusal codes
# ---------------------------------------------------------------------------

UNKNOWN_KIND = "unknown_kind"
MISSING_TIME_AUTHORITY = "missing_time_authority"
UNKNOWN_TIME_AUTHORITY = "unknown_time_authority"
NON_RATIONAL_TIMEBASE = "non_rational_timebase"
DUPLICATE_EVENT_ID = "duplicate_event_ids"
EMPTY_EVENT_ID = "empty_event_id"
INCOMPATIBLE_UNITS = "incompatible_units"
SCALAR_OPERATION_OUT_OF_RANGE = "scalar_operation_out_of_range"
DYNAMIC_BINDING_ON_SCALAR = "dynamic_binding_on_scalar"
OPERATOR_IO_DECLARED = "operator_io_declared"
OPERATOR_UNDECLARED_RANDOMNESS = "operator_undeclared_randomness"
OPERATOR_INPUT_AMBIGUOUS = "operator_input_ambiguous"
OPERATOR_INPUT_MALFORMED_DIGEST = "operator_input_malformed_digest"
OPERATOR_CODE_DIGEST_MALFORMED = "operator_code_digest_malformed"
OPERATOR_CODE_DIGEST_MISSING = "operator_code_digest_missing"
OPERATOR_NOT_INSTALLED = "operator_not_installed"
UNRESOLVED_OPERATOR_INPUT = "unresolved_operator_input"
UNKNOWN_LOWERING_PRESET = "unknown_lowering_preset"
UNKNOWN_REDUCER = "unknown_reducer"
EMPTY_CELLS = "empty_cells"
UNQUALIFIED_TARGET_ID = "unqualified_target_id"
MISSING_CUSTOM_LOWERING = "missing_custom_lowering"
UNQUALIFIED_CUSTOM_LOWERING = "unqualified_custom_lowering"
UNEXPECTED_CUSTOM_LOWERING = "unexpected_custom_lowering"
COERCION_REFUSED = "coercion_refused"
NON_FINITE_NUMBER = "non_finite_number"
MALFORMED_FIELD = "malformed_field"
UNKNOWN_FIELD = "unknown_field"
MISSING_FIELD = "missing_field"
MISSING_NORMALIZATION_RANGE = "missing_normalization_range"
EVENT_OUT_OF_TIMEBASE = "event_out_of_timebase"
DUPLICATE_CURVE_TICK = "duplicate_curve_tick"
REMOVED_TIME_AUTHORITY = "removed_time_authority"


class SignalContractError(ValueError):
    """A refusal from the signal authoring contract.

    ``code`` is a stable identifier; ``controls`` names the controls or fields
    involved (both sides of a conflict where there is one); ``fix`` is one
    concrete remedy. The message renders all three so a caller never has to
    re-derive them.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        controls: Iterable[str] = (),
        fix: str | None = None,
    ) -> None:
        self.code = code
        self.controls = tuple(controls)
        self.fix = fix
        detail = message
        if self.controls:
            detail += f" (controls: {', '.join(self.controls)})"
        if fix:
            detail += f" — {fix}"
        super().__init__(f"{code}: {detail}")


def _refuse(
    code: str,
    message: str,
    *,
    controls: Iterable[str] = (),
    fix: str | None = None,
) -> "SignalContractError":
    return SignalContractError(code, message, controls=controls, fix=fix)

# ---------------------------------------------------------------------------
# Strict parsing — the authoring surface never coerces and never drops a field
# ---------------------------------------------------------------------------


def _require_exact_fields(
    data: Mapping[str, Any],
    allowed: Iterable[str],
    *,
    where: str,
    required: Iterable[str] = (),
) -> None:
    """Refuse an unknown field **by name**, and any missing required field.

    The parsed shape is closed: a field the contract does not name is refused
    rather than dropped, so a parse can never discard data silently and the
    round trip is lossless.
    """
    allowed_set = set(allowed)
    key_set = set(data)
    unknown = sorted(key_set - allowed_set)
    if unknown:
        raise _refuse(
            UNKNOWN_FIELD,
            f"{where} has unknown field(s) {unknown}",
            controls=tuple(unknown),
            fix=f"use only the declared fields {sorted(allowed_set)}",
        )
    missing = sorted(set(required) - key_set)
    if missing:
        raise _refuse(
            MISSING_FIELD,
            f"{where} is missing required field(s) {missing}",
            controls=tuple(missing),
            fix=f"supply every required field: {sorted(set(required))}",
        )


def _require_int(value: Any, *, field: str) -> int:
    """An exact ``int``. A float, bool, string or non-finite number is refused, never coerced."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _refuse(
            COERCION_REFUSED,
            f"{field} must be an int, got {type(value).__name__} ({value!r})",
            controls=(field,),
            fix="declare an exact integer; the parser never truncates a float or parses one from text",
        )
    return value


def _require_str(value: Any, *, field: str) -> str:
    """An exact ``str``. Any other type is refused, never rendered."""
    if not isinstance(value, str):
        raise _refuse(
            COERCION_REFUSED,
            f"{field} must be a string, got {type(value).__name__} ({value!r})",
            controls=(field,),
            fix="declare a string",
        )
    return value


def _require_finite_number(value: Any, *, field: str) -> float:
    """An exact finite ``int``/``float``. bool, string, NaN and infinity are refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _refuse(
            COERCION_REFUSED,
            f"{field} must be a number, got {type(value).__name__} ({value!r})",
            controls=(field,),
            fix="declare a number; the parser never parses one from text",
        )
    number = float(value)
    if not math.isfinite(number):
        raise _refuse(
            NON_FINITE_NUMBER,
            f"{field} must be finite, got {value!r}",
            controls=(field,),
            fix="declare a finite number",
        )
    return number


def _require_int_pair(value: Any, *, field: str) -> tuple[int, int]:
    """An exact two-integer pair, such as a rate or a closed range."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or len(value) != 2:
        raise _refuse(
            MALFORMED_FIELD,
            f"{field} must be a two-element pair, got {value!r}",
            controls=(field,),
            fix="declare exactly two integers",
        )
    return (
        _require_int(value[0], field=f"{field}[0]"),
        _require_int(value[1], field=f"{field}[1]"),
    )


# ---------------------------------------------------------------------------
# Rational time primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RationalRate:
    """An exact rational rate, ``numerator / denominator`` samples per second.

    Rational ticks do not repair timestamps already rounded to milliseconds, so
    the rate is declared, never reconstructed by rounding.
    """

    numerator: int
    denominator: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.numerator, int) or isinstance(self.numerator, bool):
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate numerator {self.numerator!r} is not an int",
                fix="declare the rate as integer numerator/denominator",
            )
        if not isinstance(self.denominator, int) or isinstance(self.denominator, bool):
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate denominator {self.denominator!r} is not an int",
                fix="declare the rate as integer numerator/denominator",
            )
        if self.denominator <= 0:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate denominator {self.denominator} is not positive",
                fix="use a positive integer denominator",
            )
        if self.numerator <= 0:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate numerator {self.numerator} is not positive",
                fix="use a positive integer numerator",
            )

    def as_pair(self) -> tuple[int, int]:
        return (self.numerator, self.denominator)

    @classmethod
    def from_pair(cls, pair: Sequence[int]) -> "RationalRate":
        if isinstance(pair, (str, bytes)) or not isinstance(pair, Sequence) or len(pair) != 2:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate {pair!r} is not a [numerator, denominator] pair",
                fix="declare the rate as [numerator, denominator]",
            )
        return cls(
            _require_int(pair[0], field="rate[0]"),
            _require_int(pair[1], field="rate[1]"),
        )


@dataclass(frozen=True, slots=True)
class Timebase:
    """A rational rate plus a half-open tick range ``[start, end)``."""

    rate: RationalRate
    range: tuple[int, int]

    def __post_init__(self) -> None:
        start, end = self.range
        if (
            isinstance(start, bool)
            or not isinstance(start, int)
            or isinstance(end, bool)
            or not isinstance(end, int)
        ):
            raise _refuse(
                MALFORMED_FIELD,
                f"timebase range {self.range!r} must be two integers",
                controls=("timebase.range",),
                fix="declare the range as [start, end] integers",
            )
        if start >= end:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"half-open range [{start}, {end}) is empty",
                fix="give the timebase a non-empty half-open range",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rate": list(self.rate.as_pair()),
            "range": [int(self.range[0]), int(self.range[1])],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Timebase":
        _require_exact_fields(
            data, ("rate", "range"), where="timebase", required=("rate", "range")
        )
        return cls(
            RationalRate.from_pair(data["rate"]),
            _require_int_pair(data["range"], field="timebase.range"),
        )


# ---------------------------------------------------------------------------
# Host-filled value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """The ``source`` of a signal: digest + stream + decode policy.

    ``source`` + ``stream`` + range + ``decode_policy`` + implementation +
    settings together form the **analysis key** that decides cache reuse.
    """

    digest: str
    stream: str | None = None
    decode_policy: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"digest": self.digest}
        if self.stream is not None:
            out["stream"] = self.stream
        if self.decode_policy is not None:
            out["decode_policy"] = self.decode_policy
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Source":
        _require_exact_fields(
            data, ("digest", "stream", "decode_policy"), where="source", required=("digest",)
        )
        stream = data.get("stream")
        decode_policy = data.get("decode_policy")
        return cls(
            _require_str(data["digest"], field="source.digest"),
            None if stream is None else _require_str(stream, field="source.stream"),
            None
            if decode_policy is None
            else _require_str(decode_policy, field="source.decode_policy"),
        )


@dataclass(frozen=True, slots=True)
class Provenance:
    """``made_by`` provenance: the action, its digest and its settings."""

    action: str
    digest: str | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "digest": self.digest, "settings": dict(self.settings)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Provenance":
        _require_exact_fields(
            data, ("action", "digest", "settings"), where="made_by", required=("action",)
        )
        settings = data.get("settings")
        if settings is not None and not isinstance(settings, Mapping):
            raise _refuse(
                MALFORMED_FIELD,
                f"made_by.settings must be an object, got {type(settings).__name__}",
                controls=("made_by.settings",),
                fix="declare settings as a JSON object",
            )
        digest = data.get("digest")
        return cls(
            _require_str(data["action"], field="made_by.action"),
            None if digest is None else _require_str(digest, field="made_by.digest"),
            dict(settings or {}),
        )


@dataclass(frozen=True, slots=True)
class Normalization:
    """``normalization``: the ``range`` and the ``rule`` (``min_max`` in v1)."""

    range: tuple[int, int]
    rule: str = "min_max"

    def to_dict(self) -> dict[str, Any]:
        return {"range": [int(self.range[0]), int(self.range[1])], "rule": self.rule}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Normalization":
        _require_exact_fields(data, ("range", "rule"), where="normalization")
        if "range" not in data:
            raise _refuse(
                MISSING_NORMALIZATION_RANGE,
                "normalization.range is required; it is never silently defaulted to [0, 0]",
                controls=("normalization.range",),
                fix="declare the normalization range the producer measured",
            )
        return cls(
            _require_int_pair(data["range"], field="normalization.range"),
            _require_str(data.get("rule", "min_max"), field="normalization.rule"),
        )


@dataclass(frozen=True, slots=True)
class ParameterControl:
    """A UI parameter control the host fills in for a signal's declared settings."""

    name: str
    kind: str
    label: str | None = None
    default: Any = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind}
        if self.label is not None:
            out["label"] = self.label
        out["default"] = self.default
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParameterControl":
        _require_exact_fields(
            data,
            ("name", "kind", "label", "default"),
            where="parameter",
            required=("name", "kind"),
        )
        return cls(
            _require_str(data["name"], field="parameter.name"),
            _require_str(data["kind"], field="parameter.kind"),
            data.get("label"),
            data.get("default"),
        )


@dataclass(frozen=True, slots=True)
class HostFill:
    """The fields the **host** supplies for a signal.

    The author declares *what changes and when*; the host owns the source
    digest, the rational timebase, provenance, resolved settings and the UI
    parameter controls. Keeping them in one value object is what lets the
    authoring surface be pure and testable with no live host.
    """

    source: Source
    timebase: Timebase
    made_by: Provenance
    settings: Mapping[str, Any] = field(default_factory=dict)
    parameters: tuple[ParameterControl, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.to_dict(),
            "timebase": self.timebase.to_dict(),
            "made_by": self.made_by.to_dict(),
            "settings": dict(self.settings),
            "parameters": [p.to_dict() for p in self.parameters],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HostFill":
        _require_exact_fields(
            data,
            ("source", "timebase", "made_by", "settings", "parameters"),
            where="host fill",
            required=("source", "timebase", "made_by"),
        )
        settings = data.get("settings")
        if settings is not None and not isinstance(settings, Mapping):
            raise _refuse(
                MALFORMED_FIELD,
                f"host fill settings must be an object, got {type(settings).__name__}",
                controls=("settings",),
                fix="declare settings as a JSON object",
            )
        return cls(
            source=Source.from_dict(data["source"]),
            timebase=Timebase.from_dict(data["timebase"]),
            made_by=Provenance.from_dict(data["made_by"]),
            settings=dict(settings or {}),
            parameters=tuple(ParameterControl.from_dict(p) for p in data.get("parameters") or ()),
        )


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalEvent:
    """A time-stamped event. ``id`` is durable: identity survives holds, padding
    and overlapping windows, and is never a positional index."""

    id: str
    at: int
    value: float

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "at": int(self.at), "value": self.value}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignalEvent":
        _require_exact_fields(
            data, ("id", "at", "value"), where="event", required=("id", "at", "value")
        )
        return cls(
            _require_str(data["id"], field="event.id"),
            _require_int(data["at"], field="event.at"),
            _require_finite_number(data["value"], field="event.value"),
        )


@dataclass(frozen=True, slots=True)
class CurveKey:
    """A scalar curve key, mirroring the override layer's ``{at, value}`` shape."""

    at: int
    value: float

    def to_dict(self) -> dict[str, Any]:
        return {"at": int(self.at), "value": self.value}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CurveKey":
        _require_exact_fields(data, ("at", "value"), where="curve key", required=("at", "value"))
        return cls(
            _require_int(data["at"], field="curve_key.at"),
            _require_finite_number(data["value"], field="curve_key.value"),
        )


# ---------------------------------------------------------------------------
# Declaration + decorator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalDeclaration:
    """What a producer declares with ``@signal(...)``, before the host fills it.

    ``resolution``, ``timing_uncertainty``, ``quantity`` and ``normalization``
    stay distinct facts; none may be inferred from another.
    """

    id: str
    kind: str
    quantity: str
    time_authority: str
    unit: str = "normalized"
    normalization_rule: str = "min_max"
    normalization_range: tuple[int, int] | None = None
    observation_resolution: int | None = None

    def __post_init__(self) -> None:
        validate_declaration(self)

    @property
    def timing_uncertainty(self) -> str:
        return TIMING_UNCERTAINTY_UNKNOWN

    def signature(self) -> str:
        """The ``kind/quantity/time_authority`` triple the decorator declares."""
        return f"{self.kind}/{self.quantity}/{self.time_authority}"


_F = TypeVar("_F", bound=Callable[..., Any])


def signal(
    *,
    kind: str,
    quantity: str,
    time_authority: str,
    id: str | None = None,
    unit: str = "normalized",
    normalization: Normalization | None = None,
    observation_resolution: int | None = None,
) -> Callable[[_F], _F]:
    """Declare a producer action as a **Signal**.

    Attaches a :class:`SignalDeclaration` as ``fn.astrid_signal_declaration``
    and returns ``fn`` unchanged — the decorator records the declaration and
    never runs the producer. ``kind`` and ``time_authority`` are validated at
    decoration time so a mis-declared producer fails at import, not at use.
    """

    def decorate(fn: _F) -> _F:
        declaration = SignalDeclaration(
            id=str(id or getattr(fn, "__name__", "signal")),
            kind=kind,
            quantity=quantity,
            time_authority=time_authority,
            unit=unit,
            normalization_rule=normalization.rule if normalization else "min_max",
            normalization_range=normalization.range if normalization else None,
            observation_resolution=observation_resolution,
        )
        setattr(fn, "astrid_signal_declaration", declaration)
        return fn

    return decorate


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalEnvelope:
    """The full ``signal:`` block — declaration joined with the host's fill.

    Serializes losslessly through :meth:`to_json` / :meth:`from_json` using the
    kernel bounded canonical encoder, so an envelope round-trips byte-for-byte
    in canonical (key-sorted, compact) form.
    """

    id: str
    kind: str
    source: Source
    time_authority: str
    timebase: Timebase
    quantity: str
    unit: str
    normalization: Normalization
    observation_resolution: int | None
    timing_uncertainty: str
    payload: tuple[SignalEvent, ...] | tuple[CurveKey, ...]
    made_by: Provenance
    settings: Mapping[str, Any] = field(default_factory=dict)
    parameters: tuple[ParameterControl, ...] = ()
    schema: str = SIGNAL_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "kind": self.kind,
            "source": self.source.to_dict(),
            "time_authority": self.time_authority,
            "timebase": self.timebase.to_dict(),
            "quantity": self.quantity,
            "unit": self.unit,
            "normalization": self.normalization.to_dict(),
            "observation_resolution": self.observation_resolution,
            "timing_uncertainty": self.timing_uncertainty,
            "made_by": self.made_by.to_dict(),
            "settings": dict(self.settings),
        }
        if self.kind == "events":
            out["events"] = [e.to_dict() for e in self.payload]
        else:
            out["keys"] = [k.to_dict() for k in self.payload]
        if self.parameters:
            out["parameters"] = [p.to_dict() for p in self.parameters]
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignalEnvelope":
        _require_exact_fields(
            data,
            (
                "schema",
                "id",
                "kind",
                "source",
                "time_authority",
                "timebase",
                "quantity",
                "unit",
                "normalization",
                "observation_resolution",
                "timing_uncertainty",
                "made_by",
                "settings",
                "parameters",
                "events",
                "keys",
            ),
            where="envelope",
            required=(
                "id",
                "kind",
                "source",
                "time_authority",
                "timebase",
                "quantity",
                "unit",
                "normalization",
                "made_by",
            ),
        )
        kind = _require_str(data["kind"], field="kind")
        if kind == "events":
            if "keys" in data:
                raise _refuse(
                    MALFORMED_FIELD,
                    "an events envelope carries 'events', never 'keys'",
                    controls=("events", "keys"),
                    fix="drop 'keys', or use kind: curve",
                )
            if "events" not in data:
                raise _refuse(
                    MISSING_FIELD,
                    "an events envelope must carry 'events'",
                    controls=("events",),
                    fix="supply the events list (use [] for none)",
                )
            payload: tuple[Any, ...] = tuple(
                SignalEvent.from_dict(e) for e in data.get("events") or ()
            )
        elif kind == "curve":
            if "events" in data:
                raise _refuse(
                    MALFORMED_FIELD,
                    "a curve envelope carries 'keys', never 'events'",
                    controls=("keys", "events"),
                    fix="drop 'events', or use kind: events",
                )
            if "keys" not in data:
                raise _refuse(
                    MISSING_FIELD,
                    "a curve envelope must carry 'keys'",
                    controls=("keys",),
                    fix="supply the keys list (use [] for none)",
                )
            payload = tuple(CurveKey.from_dict(k) for k in data.get("keys") or ())
        else:
            raise _refuse(
                UNKNOWN_KIND,
                f"signal kind {kind!r} is not one of {list(SIGNAL_KINDS)}",
                fix="use kind: events or kind: curve",
            )
        observation_resolution = data.get("observation_resolution")
        if observation_resolution is not None:
            observation_resolution = _require_int(
                observation_resolution, field="observation_resolution"
            )
        settings = data.get("settings")
        if settings is not None and not isinstance(settings, Mapping):
            raise _refuse(
                MALFORMED_FIELD,
                f"envelope.settings must be an object, got {type(settings).__name__}",
                controls=("settings",),
                fix="declare settings as a JSON object",
            )
        envelope = cls(
            id=_require_str(data["id"], field="id"),
            kind=kind,
            source=Source.from_dict(data["source"]),
            time_authority=_require_str(data["time_authority"], field="time_authority"),
            timebase=Timebase.from_dict(data["timebase"]),
            quantity=_require_str(data["quantity"], field="quantity"),
            unit=_require_str(data["unit"], field="unit"),
            normalization=Normalization.from_dict(data["normalization"]),
            observation_resolution=observation_resolution,
            timing_uncertainty=_require_str(
                data.get("timing_uncertainty", TIMING_UNCERTAINTY_UNKNOWN),
                field="timing_uncertainty",
            ),
            payload=payload,
            made_by=Provenance.from_dict(data["made_by"]),
            settings=dict(settings or {}),
            parameters=tuple(ParameterControl.from_dict(p) for p in data.get("parameters") or ()),
            schema=_require_str(data.get("schema", SIGNAL_SCHEMA), field="schema"),
        )
        validate_envelope(envelope)
        return envelope

    def to_json(self) -> str:
        return canonical_json(self.to_dict())

    @classmethod
    def from_json(cls, text: str | bytes) -> "SignalEnvelope":
        return cls.from_dict(parse_json(text))


def build_envelope(
    declaration: SignalDeclaration,
    payload: Sequence[SignalEvent] | Sequence[CurveKey],
    *,
    host: HostFill,
) -> SignalEnvelope:
    """Join an author's :class:`SignalDeclaration` and payload with the host's fill.

    ``timing_uncertainty`` is fixed to ``unknown``; the caller cannot set it.
    """
    if declaration.kind == "events":
        events = cast("tuple[SignalEvent, ...]", tuple(payload))
        validate_events(events)
        normalized_payload: tuple[Any, ...] = events
    else:
        normalized_payload = tuple(payload)
    normalization = Normalization(
        range=declaration.normalization_range or (0, 0),
        rule=declaration.normalization_rule,
    )
    envelope = SignalEnvelope(
        id=declaration.id,
        kind=declaration.kind,
        source=host.source,
        time_authority=declaration.time_authority,
        timebase=host.timebase,
        quantity=declaration.quantity,
        unit=declaration.unit,
        normalization=normalization,
        observation_resolution=declaration.observation_resolution,
        timing_uncertainty=TIMING_UNCERTAINTY_UNKNOWN,
        payload=normalized_payload,
        made_by=host.made_by,
        settings=dict(host.settings),
        parameters=host.parameters,
    )
    validate_envelope(envelope)
    return envelope


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_declaration(declaration: SignalDeclaration) -> None:
    """A declaration must name a supported kind and declare a time authority."""
    if declaration.kind not in SIGNAL_KINDS:
        raise _refuse(
            UNKNOWN_KIND,
            f"signal kind {declaration.kind!r} is not one of {list(SIGNAL_KINDS)}",
            controls=(f"kind={declaration.kind}",),
            fix="use kind: events or kind: curve",
        )
    if not declaration.time_authority or not str(declaration.time_authority).strip():
        raise _refuse(
            MISSING_TIME_AUTHORITY,
            "every @signal must declare time_authority; it is never inferred",
            controls=("time_authority",),
            fix="pass time_authority=decoded_audio|cfr_video_frames|...",
        )

    if declaration.time_authority in REMOVED_TIME_AUTHORITIES:
        raise _refuse(
            REMOVED_TIME_AUTHORITY,
            f"time authority {declaration.time_authority!r} was removed in v1",
            controls=(declaration.time_authority,),
            fix="declare decoded_audio or cfr_video_frames",
        )


def validate_time_authority(authority: str, *, supported: Iterable[str] | None = None) -> None:
    """Refuse an authority the consumer does not support, **by name**.

    ``supported`` is the set the consumer advertises; an authority outside it is
    refused rather than approximated, and the refusal names the missing
    authority and the remedy.
    """
    if not authority or not str(authority).strip():
        raise _refuse(
            MISSING_TIME_AUTHORITY,
            "no time authority declared",
            controls=("time_authority",),
            fix="declare the time authority the producer measured against",
        )
    if supported is not None and authority not in set(supported):
        raise _refuse(
            UNKNOWN_TIME_AUTHORITY,
            f"time authority {authority!r} is not supported by this consumer",
            controls=(authority, *sorted(set(supported))),
            fix="bind from a supported authority, or bring its own authority in a new adapter",
        )


def validate_events(events: Sequence[SignalEvent]) -> None:
    """Event ids are durable and unique; a positional index is not an identity."""
    seen: dict[str, int] = {}
    for index, event in enumerate(events):
        if not event.id or not str(event.id).strip():
            raise _refuse(
                EMPTY_EVENT_ID,
                f"event at index {index} has no durable id",
                controls=(f"events[{index}]",),
                fix="give every event a stable id that survives reorder and hold",
            )
        if event.id in seen:
            raise SignalContractError(
                DUPLICATE_EVENT_ID,
                f"two events share id {event.id!r}",
                controls=(f"events[{seen[event.id]}]", f"events[{index}]"),
                fix="give each event its own durable id; ids are never reused across occurrences",
            )
        seen[event.id] = index


def validate_envelope(envelope: SignalEnvelope) -> None:
    """A built envelope must match the candidate revision in every fixed field."""
    if envelope.schema != SIGNAL_SCHEMA:
        raise _refuse(
            UNKNOWN_KIND,
            f"schema {envelope.schema!r} is not the candidate {SIGNAL_SCHEMA!r}",
            controls=(envelope.schema,),
            fix=f"author schema: {SIGNAL_SCHEMA}",
        )
    validate_declaration(
        SignalDeclaration(
            id=envelope.id,
            kind=envelope.kind,
            quantity=envelope.quantity,
            time_authority=envelope.time_authority,
            unit=envelope.unit,
            normalization_rule=envelope.normalization.rule,
            normalization_range=envelope.normalization.range,
            observation_resolution=envelope.observation_resolution,
        )
    )
    if envelope.timing_uncertainty != TIMING_UNCERTAINTY_UNKNOWN:
        raise _refuse(
            INCOMPATIBLE_UNITS,
            f"timing_uncertainty {envelope.timing_uncertainty!r} must be {TIMING_UNCERTAINTY_UNKNOWN!r}",
            controls=("timing_uncertainty",),
            fix="never infer uncertainty from resolution or time authority; leave it unknown",
        )
    start, end = envelope.timebase.range
    if envelope.kind == "events":
        validate_events(envelope.payload)  # type: ignore[arg-type]
        _validate_spans(envelope.payload, start, end, where="events")
    else:
        validate_curve(envelope.payload, envelope.timebase)  # type: ignore[arg-type]


def _validate_spans(
    payload: Sequence[Any], start: int, end: int, *, where: str
) -> None:
    """Every payload tick is finite and inside the half-open timebase range ``[start, end)``."""
    for index, item in enumerate(payload):
        at = _require_int(item.at, field=f"{where}[{index}].at")
        _require_finite_number(item.value, field=f"{where}[{index}].value")
        if not start <= at < end:
            raise _refuse(
                EVENT_OUT_OF_TIMEBASE,
                f"{where}[{index}] at tick {at} is outside the timebase [{start}, {end})",
                controls=(f"{where}[{index}]", "timebase.range"),
                fix="place the cue inside the declared timebase range, or widen the timebase",
            )


def validate_curve(keys: Sequence[CurveKey], timebase: Timebase) -> None:
    """Curve keys are finite, unique and inside the timebase range.

    Two keys at one tick are refused rather than merged, so a curve can never
    silently drop or overwrite an authored value.
    """
    _validate_spans(keys, timebase.range[0], timebase.range[1], where="keys")
    seen: dict[int, int] = {}
    for index, key in enumerate(keys):
        if key.at in seen:
            raise _refuse(
                DUPLICATE_CURVE_TICK,
                f"two curve keys share tick {key.at}",
                controls=(f"keys[{seen[key.at]}]", f"keys[{index}]"),
                fix="give each curve key its own tick; keys are never merged silently",
            )
        seen[key.at] = index


def validate_scalar_operation(
    value: Any,
    *,
    operation: str,
    low: float = 0.0,
    high: float = 1.0,
) -> float:
    """Admit exactly one number inside ``[low, high]`` for a frozen scalar op.

    Never defaults and never coerces an object, a numeric string, a boolean or
    an out-of-range number. Returns the admitted float.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _refuse(
            SCALAR_OPERATION_OUT_OF_RANGE,
            f"{operation} requires a number, got {type(value).__name__}",
            controls=(operation,),
            fix=f"author {operation} as a number in [{low}, {high}]",
        )
    number = float(value)
    if not (low <= number <= high):
        raise _refuse(
            SCALAR_OPERATION_OUT_OF_RANGE,
            f"{operation} received {number} outside [{low}, {high}]",
            controls=(operation,),
            fix=f"clamp the authored value into [{low}, {high}] or pick another operation",
        )
    return number


def require_static_binding(operation: str, *, is_dynamic: bool) -> None:
    """A dynamic binding sent to a scalar-only operation is refused before submission (T14)."""
    if is_dynamic:
        raise _refuse(
            DYNAMIC_BINDING_ON_SCALAR,
            f"dynamic binding sent to the scalar-only operation {operation}",
            controls=(operation,),
            fix="bind the dynamic signal to a target that declares a sampling spec, not a frozen scalar op",
        )


_CODE_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
"""A sha256 hex digest: what an operator's code digest and a pinned input are."""


@dataclass(frozen=True, slots=True)
class OperatorInput:
    """One typed signal reference an operator binds — **never** a bare name.

    Exactly one of the two spellings is used:

    * ``{signal, follow}`` — recompute the input against the *current* source
      of the named occurrence, so a song swap resolves the current source
      rather than a stale grid (T27);
    * ``{pinned}`` — freeze the input at the digest it was measured against.

    A bare name is refused by name (``bare_name_input``): a name carries no
    resolution, so it would make the projection key both too broad and too
    narrow.
    """

    signal: str | None = None
    follow: str | None = None
    pinned: str | None = None

    def __post_init__(self) -> None:
        validate_operator_input(self)

    @classmethod
    def following(cls, signal: str, occurrence: str) -> "OperatorInput":
        """An input recomputed under ``follow`` after a song swap (T27)."""
        return cls(signal=signal, follow=occurrence)

    @classmethod
    def pinned_to(cls, digest: str) -> "OperatorInput":
        """An input frozen at ``digest``, resolved without the source."""
        return cls(pinned=digest)

    def to_dict(self) -> dict[str, Any]:
        if self.pinned is not None:
            return {"pinned": self.pinned}
        return {"signal": self.signal, "follow": self.follow}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OperatorInput":
        _require_exact_fields(data, ("signal", "follow", "pinned"), where="operator input")

        def optional(field: str) -> str | None:
            if field not in data:
                return None
            return _require_str(data[field], field=f"operator input.{field}")

        return cls(signal=optional("signal"), follow=optional("follow"), pinned=optional("pinned"))


def validate_operator_input(ref: OperatorInput) -> None:
    """An operator input is a full typed reference: ``{signal, follow}`` or ``{pinned}``."""
    if ref.pinned is not None:
        if ref.signal is not None or ref.follow is not None:
            raise _refuse(
                OPERATOR_INPUT_AMBIGUOUS,
                f"operator input pins {ref.pinned!r} and also names signal {ref.signal!r}",
                controls=("pinned", "signal"),
                fix="bind it as {signal, follow} (recomputed) or as {pinned} (frozen), not both",
            )
        if _CODE_DIGEST_RE.fullmatch(ref.pinned) is None:
            raise _refuse(
                OPERATOR_INPUT_MALFORMED_DIGEST,
                f"operator input is pinned to {ref.pinned!r}, which is not a sha256 hex digest",
                controls=("pinned",),
                fix="pin the input to the sha256 hex digest it was measured against",
            )
        return
    if ref.signal is None or ref.follow is None:
        raise _refuse(
            OPERATOR_INPUT_AMBIGUOUS,
            "operator input names neither {signal, follow} nor {pinned}",
            controls=("signal", "follow", "pinned"),
            fix="bind it as {signal: <id>, follow: <occurrence>} or as {pinned: <digest>}",
        )
    verdict = validate_input_ref(ref.signal)
    if verdict["status"] == "refused":
        # One vocabulary for a bare name: the resource contract's own refusal.
        raise _refuse(
            verdict["code"], verdict["detail"], controls=(ref.signal,), fix=verdict["remedy"]
        )
    if not ref.follow.strip():
        raise _refuse(
            OPERATOR_INPUT_AMBIGUOUS,
            f"operator input follows {ref.follow!r}, which names no occurrence",
            controls=("follow",),
            fix="name the occurrence to follow, e.g. follow='occ:clip-3#layer-2'",
        )


@dataclass(frozen=True, slots=True)
class OperatorDeclaration:
    """The ``operator`` extension point: a pack's *pure contribution* to it.

    The plan's table calls a modulation operator "a pure action" and MOD-2 calls
    it an extension point; the contract settles both here — an operator **is** a
    contribution to the agent-owned, host-neutral ``operator`` point, discovered
    from a manifest like any other contribution, whose ``entry`` is a **pure
    action** over Signals.

    Authored inside ``shape`` as ``{use: <pack>.<op>@<version>, with: {...},
    inputs: {...}}``. An operator declares named inputs, no I/O and no
    undeclared randomness, and is recomputed under ``follow``. One that needs
    I/O, models or hidden state is not an operator — it becomes an action with
    the same recompute rule.

    ``digest`` is the digest of the operator's **code**, not just its manifest:
    the host fills it from the pack-digest custody of the pack that supplies the
    operator, and carries it into the projection key, so an edited operator can
    never reuse a stale result.
    """

    name: str
    version: str
    inputs: tuple[str, ...] = ()
    io: bool = False
    randomness: str | None = None
    digest: str | None = None

    def __post_init__(self) -> None:
        validate_operator(self)

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.inputs:
            out["inputs"] = list(self.inputs)
        if self.io:
            out["io"] = self.io
        if self.randomness is not None:
            out["randomness"] = self.randomness
        if self.digest is not None:
            out["digest"] = self.digest
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OperatorDeclaration":
        """Parse an operator declaration, refusing unknown fields by name.

        Purity is enforced by :func:`validate_operator` through
        ``__post_init__``, so a manifest that declares I/O or undeclared
        randomness is refused here rather than at first use.
        """
        _require_exact_fields(
            data, ("name", "version", "inputs", "io", "randomness", "digest"),
            where="operator", required=("name",),
        )
        inputs = data.get("inputs", ())
        if isinstance(inputs, (str, bytes)) or not isinstance(inputs, Sequence):
            raise _refuse(
                MALFORMED_FIELD,
                f"operator.inputs must be an array of names, got {type(inputs).__name__}",
                controls=("inputs",),
                fix="declare the operator's named inputs as a list",
            )
        io = data.get("io", False)
        if not isinstance(io, bool):
            raise _refuse(
                COERCION_REFUSED,
                f"operator.io must be a boolean, got {type(io).__name__} ({io!r})",
                controls=("io",),
                fix="declare io as true or false",
            )
        randomness = data.get("randomness")
        return cls(
            name=_require_str(data["name"], field="operator.name"),
            version=_require_str(data.get("version", "1"), field="operator.version"),
            inputs=tuple(_require_str(item, field=f"operator.inputs[{index}]")
                         for index, item in enumerate(inputs)),
            io=io,
            randomness=(_require_str(randomness, field="operator.randomness")
                        if randomness is not None else None),
            digest=(_require_str(data["digest"], field="operator.digest")
                    if data.get("digest") is not None else None),
        )


def operator(
    *,
    name: str,
    version: str = "1",
    inputs: Sequence[str] = (),
    io: bool = False,
    randomness: str | None = None,
    digest: str | None = None,
) -> Callable[[_F], _F]:
    """Declare a pure ``operator`` extension point, validated at decoration time."""

    def decorate(fn: _F) -> _F:
        setattr(
            fn,
            "astrid_operator_declaration",
            OperatorDeclaration(
                name=name,
                version=version,
                inputs=tuple(inputs),
                io=io,
                randomness=randomness,
                digest=digest,
            ),
        )
        return fn

    return decorate


def validate_operator(declaration: OperatorDeclaration) -> None:
    """An operator is pure: no I/O, no undeclared randomness, and a real code digest."""
    if declaration.io:
        raise _refuse(
            OPERATOR_IO_DECLARED,
            f"operator {declaration.ref} declares I/O",
            controls=(declaration.ref,),
            fix="make it an action with the same recompute rule instead of an operator",
        )
    if declaration.randomness not in (None, "", "declared"):
        raise _refuse(
            OPERATOR_UNDECLARED_RANDOMNESS,
            f"operator {declaration.ref} uses undeclared randomness ({declaration.randomness!r})",
            controls=(declaration.ref,),
            fix="remove the randomness, or declare it as an input so it enters the projection key",
        )
    if declaration.digest is not None and _CODE_DIGEST_RE.fullmatch(declaration.digest) is None:
        raise _refuse(
            OPERATOR_CODE_DIGEST_MALFORMED,
            f"operator {declaration.ref} carries {declaration.digest!r} as its code digest",
            controls=(declaration.ref,),
            fix="carry the sha256 hex digest of the operator's code, from the pack-digest custody",
        )


@dataclass(frozen=True, slots=True)
class ProjectionKey:
    """The **projection key**: the projection identity *plus* the operator's code.

    The plan keeps five identities apart because "one projection digest is both
    too broad and too narrow". This is the projection key: it names *what is
    projected* (the RS1.1 :class:`~astrid.sdk.resource_contract.ProjectionIdentity`
    — occurrence, axis, origin, frame map, target-owned reducer) and *which code
    and which inputs produced it* (the operator contribution's code digest and
    every typed input). One changed byte of operator code, or one re-bound input,
    is therefore a different key, so an edited operator can never reuse a stale
    result.
    """

    identity: ProjectionIdentity
    operator: str | None = None
    operator_digest: str | None = None
    inputs: tuple[OperatorInput, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "inputs", tuple(self.inputs))
        validate_projection_key(self)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"identity": self.identity.to_mapping()}
        if self.operator is not None:
            out["operator"] = self.operator
        if self.operator_digest is not None:
            out["operator_digest"] = self.operator_digest
        if self.inputs:
            out["inputs"] = [ref.to_dict() for ref in self.inputs]
        return out

    def digest(self) -> str:
        """The key's content digest: code, inputs or identity changing all change it."""
        return hashlib.sha256(canonical_json(self.to_dict()).encode("utf-8")).hexdigest()


def validate_projection_key(key: ProjectionKey) -> None:
    """An operator-backed key names the code digest it was built from, and vice versa."""
    if key.operator_digest is None:
        if key.operator is not None:
            raise _refuse(
                OPERATOR_CODE_DIGEST_MISSING,
                f"projection key names operator {key.operator} but carries no code digest",
                controls=(key.operator,),
                fix="carry the operator contribution's pack-digest code digest into the key",
            )
        return
    if key.operator is None:
        raise _refuse(
            OPERATOR_CODE_DIGEST_MISSING,
            "projection key carries a code digest but names no operator",
            controls=("operator_digest",),
            fix="name the operator the code digest belongs to",
        )
    if _CODE_DIGEST_RE.fullmatch(key.operator_digest) is None:
        raise _refuse(
            OPERATOR_CODE_DIGEST_MALFORMED,
            f"operator code digest {key.operator_digest!r} is not a sha256 hex digest",
            controls=(key.operator,),
            fix="carry the sha256 hex digest of the operator's code, from the pack-digest custody",
        )


def resolve_operator_inputs(
    inputs: Mapping[str, OperatorInput], *, sources: Mapping[str, str]
) -> dict[str, str]:
    """Resolve every bound input against the *current* sources (T27).

    A ``{signal, follow}`` input resolves to the digest the **current** source
    carries, so after a song swap the auxiliary input is the new source, never
    the stale grid. A ``{pinned}`` input resolves to its pin. A followed signal
    the current source set does not carry is refused by name rather than
    silently dropped.
    """
    resolved: dict[str, str] = {}
    for name, ref in inputs.items():
        if ref.pinned is not None:
            resolved[name] = ref.pinned
            continue
        assert ref.signal is not None
        digest = sources.get(ref.signal)
        if digest is None:
            raise _refuse(
                UNRESOLVED_OPERATOR_INPUT,
                f"operator input {name!r} follows {ref.signal!r}, which the current sources do not carry",
                controls=(name, ref.signal),
                fix="bind the input to a signal the current source set carries, or pin it",
            )
        resolved[name] = digest
    return resolved


@dataclass(frozen=True, slots=True)
class FrozenOperatorOutput:
    """An operator's evaluated output, frozen with the take.

    It carries the :class:`ProjectionKey` it was produced under, so a retry
    replays the frozen resolution without resolving the operator again: the pack
    may be uninstalled and the retry still succeeds (T28).
    """

    key: ProjectionKey
    values: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", tuple(float(value) for value in self.values))


def freeze_operator_output(key: ProjectionKey, values: Iterable[float]) -> FrozenOperatorOutput:
    """Freeze an operator's evaluated output with the key it was produced under."""
    return FrozenOperatorOutput(key=key, values=tuple(values))


def retry_from_frozen(frozen: FrozenOperatorOutput) -> tuple[float, ...]:
    """Replay a frozen output. The operator is never resolved, so removing it cannot break a retry."""
    return frozen.values


def regenerate_operator_output(key: ProjectionKey, *, installed: Iterable[str]) -> str:
    """Resolve the current project for a regenerate, and name the operator that is gone.

    A regenerate resolves the project *now*, so it needs the operator installed
    and needs fresh approval; when the pack that supplied it is uninstalled the
    operator is refused **by name**. A retry never comes here — it replays
    :func:`retry_from_frozen` instead (T28).
    """
    if key.operator is None:
        raise _refuse(
            OPERATOR_CODE_DIGEST_MISSING,
            "cannot regenerate a projection key that names no operator",
            controls=("operator_digest",),
            fix="name the operator the projection was built from",
        )
    if key.operator not in set(installed):
        raise _refuse(
            OPERATOR_NOT_INSTALLED,
            f"operator {key.operator} is not installed, so it cannot be regenerated",
            controls=(key.operator,),
            fix=f"install the pack that supplies {key.operator}, or retry the frozen output",
        )
    return key.operator


# ---------------------------------------------------------------------------
# Target descriptor (pack-owned)
# ---------------------------------------------------------------------------


_QUALIFIED_REF = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+@[0-9]+")
"""A namespaced, versioned reference: ``<namespace>.<name>@<version>``.

The namespace is what lets a resource vocabulary be versioned independently of
the core schema (``acme.dial@1``, ``my_pack.lowerings@1``), so a reference
never resolves against a term the core itself carries. Match it with
``fullmatch``; a bare name such as ``foo`` is not one.
"""


def validate_target_id(target_id: str) -> None:
    """A target id is a **namespaced, versioned** reference (``acme.dial@1``).

    A bare name (``foo``) is refused **by name**: it would put one host's
    resource vocabulary into a core format that carries none, and it could not
    be versioned apart from the schema.
    """
    if not isinstance(target_id, str) or _QUALIFIED_REF.fullmatch(target_id) is None:
        raise _refuse(
            UNQUALIFIED_TARGET_ID,
            f"target id {target_id!r} is not a namespaced, versioned reference",
            controls=(str(target_id),),
            fix="name the target as <namespace>.<name>@<version>, e.g. acme.dial@1",
        )


@dataclass(frozen=True, slots=True)
class SamplingSpec:
    """The consumer's sampling spec, applied by ``Project``.

    The pack owns this; the creator never chooses a reduction or a precision.
    Grouping is **host data**: ``cells`` is required and names the grouping the
    host supplies (``group``, a pack's own temporal grouping, …), so the SDK
    ships no grouping default at all and a non-media resource groups through the
    same open field rather than through a core term.
    """

    stage: str = "project"
    axis: str = "frame"
    origin: str = "clip_start"
    cells: str = field(kw_only=True)
    reduction: str = "mean"
    interpolation: str = "hold"
    event_assignment: str = "floor"
    precision: str = "f32"
    held: str = "repeat_value_no_refire"
    kept: str = "keep_event_ids"
    padded: str = "pad_with_last_value"
    outside: str = "clamp"

    def __post_init__(self) -> None:
        if not isinstance(self.cells, str) or not self.cells.strip():
            raise _refuse(
                EMPTY_CELLS,
                f"sampling cells is empty ({self.cells!r})",
                controls=("cells",),
                fix='name the grouping the host supplies, e.g. cells="group"',
            )

        if self.reduction not in REDUCERS:
            raise _refuse(
                UNKNOWN_REDUCER,
                f"reduction {self.reduction!r} is not one of {list(REDUCERS)}",
                controls=(self.reduction,),
                fix="declare one of the permitted target-owned reducers",
            )
        if self.event_assignment != "floor":
            raise _refuse(
                UNKNOWN_REDUCER,
                f"event_assignment {self.event_assignment!r} is not floor (v1)",
                controls=(self.event_assignment,),
                fix="v1 assigns an event to the cell containing its start time: event_assignment: floor",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "axis": self.axis,
            "origin": self.origin,
            "cells": self.cells,
            "reduction": self.reduction,
            "interpolation": self.interpolation,
            "event_assignment": self.event_assignment,
            "precision": self.precision,
            "held": self.held,
            "kept": self.kept,
            "padded": self.padded,
            "outside": self.outside,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SamplingSpec":
        """Parse a sampling spec, refusing unknown fields and never coercing.

        ``cells`` is required: the grouping is host data, so a parse never
        invents one. Every other field keeps its declared default when absent.
        """
        fields = (
            "stage", "axis", "origin", "cells", "reduction", "interpolation",
            "event_assignment", "precision", "held", "kept", "padded", "outside",
        )
        _require_exact_fields(data, fields, where="sampling", required=("cells",))
        return cls(
            **{name: _require_str(data[name], field=f"sampling.{name}")
               for name in fields if name in data}
        )


@dataclass(frozen=True, slots=True)
class Lowering:
    """``Lower`` turns projected coefficients into the consumer's representation.

    ``preset`` names the *shape* of the result, never the resource: the grouping
    stays host data on :class:`SamplingSpec`. ``custom`` defers to a pack
    lowering, which MUST be named by a **versioned pack reference**
    (``my_pack.lowerings@1``), so the wire never carries an unversioned name and
    the core gains no pack vocabulary.
    """

    preset: str = "scalar_per_group"
    custom_ref: str | None = None

    def __post_init__(self) -> None:
        if self.preset not in LOWERING_PRESETS:
            raise _refuse(
                UNKNOWN_LOWERING_PRESET,
                f"lowering preset {self.preset!r} is not one of {list(LOWERING_PRESETS)}",
                controls=(self.preset,),
                fix="use a declared preset, or 'custom' with an explicit lowering",
            )
        if self.preset == "custom":
            ref = self.custom_ref
            if not ref:
                raise _refuse(
                    MISSING_CUSTOM_LOWERING,
                    "the custom lowering preset names no lowering",
                    controls=("custom",),
                    fix=(
                        "name the pack lowering it defers to, as a versioned "
                        "reference: custom_ref='my_pack.lowerings@1'"
                    ),
                )
            if not isinstance(ref, str) or _QUALIFIED_REF.fullmatch(ref) is None:
                raise _refuse(
                    UNQUALIFIED_CUSTOM_LOWERING,
                    f"custom lowering {ref!r} is not a namespaced, versioned reference",
                    controls=(str(ref),),
                    fix="qualify it as <pack>.<name>@<version>, e.g. my_pack.lowerings@1",
                )
        elif self.custom_ref is not None:
            raise _refuse(
                UNEXPECTED_CUSTOM_LOWERING,
                f"lowering preset {self.preset!r} carries a custom lowering ({self.custom_ref!r})",
                controls=(self.preset, str(self.custom_ref)),
                fix="drop custom_ref, or declare preset='custom'",
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"preset": self.preset}
        if self.custom_ref is not None:
            out["custom_ref"] = self.custom_ref
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Lowering":
        """Parse a lowering, refusing unknown fields and never coercing."""
        _require_exact_fields(data, ("preset", "custom_ref"), where="lowering", required=("preset",))
        return cls(
            preset=_require_str(data["preset"], field="lowering.preset"),
            custom_ref=(
                _require_str(data["custom_ref"], field="lowering.custom_ref")
                if data.get("custom_ref") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class TargetDescriptor:
    """The pack's ``target_descriptor``: what can be controlled and how it samples.

    ``target`` is a namespaced, versioned reference (``acme.dial@1``) and
    ``sampling`` is required: the grouping is host data, so there is no sampling
    the SDK can invent on the host's behalf.
    """

    target: str
    sampling: SamplingSpec
    lowering: Lowering = field(default_factory=Lowering)

    def __post_init__(self) -> None:
        validate_target_id(self.target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "sampling": self.sampling.to_dict(),
            "lowering": self.lowering.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TargetDescriptor":
        """Parse a pack target descriptor; unknown fields refuse **by name**.

        ``target`` and ``sampling`` are both required — a target is a namespaced,
        versioned reference and its grouping is host data — so a manifest cannot
        declare a target the SDK would have to complete on the host's behalf.
        """
        _require_exact_fields(
            data, ("target", "sampling", "lowering"),
            where="target_descriptor", required=("target", "sampling"),
        )
        sampling = data["sampling"]
        if not isinstance(sampling, Mapping):
            raise _refuse(
                MALFORMED_FIELD,
                f"target_descriptor.sampling must be an object, got {type(sampling).__name__}",
                controls=("sampling",),
                fix="declare the sampling spec as an object",
            )
        lowering = data.get("lowering")
        if lowering is not None and not isinstance(lowering, Mapping):
            raise _refuse(
                MALFORMED_FIELD,
                f"target_descriptor.lowering must be an object, got {type(lowering).__name__}",
                controls=("lowering",),
                fix="declare the lowering as an object",
            )
        return cls(
            target=_require_str(data["target"], field="target_descriptor.target"),
            sampling=SamplingSpec.from_dict(sampling),
            lowering=Lowering.from_dict(lowering) if lowering is not None else Lowering(),
        )
