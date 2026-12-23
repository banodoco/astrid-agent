"""Drawn overrides: their own layer beside the analysed signal — Plan 149 MOD-3.

A drawn override is **never part of the analysed signal**. It carries a ``match``
predicate — the ``time_authority`` and ``source_digest`` it was drawn against —
so after a song swap and a re-analysis a still-matching override is **kept** and
the rest are **flagged for the creator**, never silently discarded
(``plans/149-composable-signals-and-modulation/inputs.md``, "Worked example";
``plan.md``, "Five identities, kept apart").

Retention is decided by the predicate alone: the layers are returned unchanged, so
an override that stops matching is reported rather than dropped or rewritten.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from astrid.sdk import signals as sig

__all__ = ["Match", "OverrideLayer", "Rematch", "rematch"]


@dataclass(frozen=True, slots=True)
class Match:
    """The predicate an override is bound to: the authority and source it was drawn against."""

    time_authority: str
    source_digest: str

    def matches(self, envelope: sig.SignalEnvelope) -> bool:
        """True when the envelope's signal still carries this authority and source."""
        return (
            self.time_authority == envelope.time_authority
            and self.source_digest == envelope.source.digest
        )

    def to_dict(self) -> dict[str, str]:
        return {"time_authority": self.time_authority, "source_digest": self.source_digest}

    @classmethod
    def drawn_against(cls, envelope: sig.SignalEnvelope) -> "Match":
        """The predicate for an override drawn against *envelope*'s signal."""
        return cls(time_authority=envelope.time_authority, source_digest=envelope.source.digest)


@dataclass(frozen=True, slots=True)
class OverrideLayer:
    """A drawn override layer: the signal it edits, its match predicate and its drawn keys."""

    signal: str
    match: Match
    keys: tuple[sig.CurveKey, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal": self.signal,
            "match": self.match.to_dict(),
            "keys": [key.to_dict() for key in self.keys],
        }


@dataclass(frozen=True, slots=True)
class Rematch:
    """The outcome of re-matching drawn overrides: what is kept, and what is flagged."""

    kept: tuple[OverrideLayer, ...] = ()
    flagged: tuple[OverrideLayer, ...] = ()


def rematch(layers: tuple[OverrideLayer, ...], envelope: sig.SignalEnvelope) -> Rematch:
    """Re-match drawn override layers against a (re-)analysed envelope.

    A layer whose ``match`` still holds is kept; every other layer is flagged for
    the creator. Nothing is discarded and the envelope is never modified.
    """
    kept = tuple(layer for layer in layers if layer.match.matches(envelope))
    flagged = tuple(layer for layer in layers if not layer.match.matches(envelope))
    return Rematch(kept=kept, flagged=flagged)
