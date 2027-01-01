"""The host step seam that carries a pack's attention declaration into a step.

Plan 151 ``OH3-3`` — the wiring half. :mod:`astrid.packs.h3_av.shared.attention_broker`
is the algebra that composes declared writes on the canonical ``attention``
resource; this module is the one place the H3 pack execution path *publishes*
that algebra on a step's ``transformer_options`` and *consumes* whatever a pack
declared there.

The seam is one object wide, in one direction:

    the path publishes an :class:`AttentionBroker` on
    ``transformer_options['attention_broker']``
    -> a pack builds its terms from ``broker.AttentionTerm`` — the host's own
       class — and leaves them on the step's options;
    -> immediately before the step runs, the path reads the declaration back,
       resolves every declared row against the packed layout it built for this
       step, and composes through ``plan_attention`` and ``compose``, once.

One step of the path reads, in order::

    step = AttentionStep(layout)          # the packed layout this step exposes
    options = step.options(options)       # publish the broker before the pack runs
    row = pack.wrapper(lambda opts: step.compose(step_logits, opts, mask=mask, excluded=held),
                       options)

That ``step.compose`` is the whole host-side composition — read the declaration,
resolve it against the layout, run the broker's order — so replacing a pack's raw
``optimized_attention_override`` write is this one call, in whichever seam owns
the step.

Nothing here re-implements the broker. The fixed order, the refusals and the
guard all stay in ``attention_broker``; this module only hands a pack the host's
own term class, resolves a declared row against this step's layout — naming the
control that asked for it — and lets the broker refuse. A pack never imports a
host module: it is handed the object.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .attention_broker import (
    REMEDY,
    AttentionGuard,
    AttentionPlan,
    PackedLayout,
    plan_attention,
    resolve,
    sample_under_guard,
)
from .attention_broker import (
    AttentionTerm as _AttentionTerm,
)
from .attention_broker import (
    compose as compose_attention,
)
from .errors import PreparationError

__all__ = [
    'BROKER_KEY',
    'DECLARATION_FIELD',
    'DECLARATION_SLOT',
    'DEFAULT_PEAK_VRAM_BYTES',
    'DEFAULT_TOKEN_LENGTH',
    'AttentionBroker',
    'AttentionStep',
    'default_guard',
]

#: The slot the host publishes the broker on and the pack reads it from. The
#: pack is handed the object, so it never has to name a host module.
BROKER_KEY = 'attention_broker'

#: Where a declaring pack leaves its terms, as the host reads them back. The host
#: is the side that knows the slot names its admitted packs use; a pack publishes
#: into the key it already owns and clears it again when its call returns.
DECLARATION_SLOT = 'was_ramp'
DECLARATION_FIELD = 'declaration'

#: The peak-VRAM ceiling, in bytes, this path runs a step under when the caller
#: supplies no guard. A deliberate placeholder rather than a measured number: the
#: owner's finally agreed ceiling arrives as ``AttentionStep(guard=...)`` with no
#: rework here, and nothing in this module derives a ceiling from the sequence or
#: from a probe.
DEFAULT_PEAK_VRAM_BYTES = 64 * (1 << 30)

#: The token-length ceiling, under the same rule.
DEFAULT_TOKEN_LENGTH = 1 << 17


def default_guard() -> AttentionGuard:
    """The placeholder guard: the two documented ceilings above, neither a probe."""
    return AttentionGuard(peak_vram_bytes=DEFAULT_PEAK_VRAM_BYTES,
                          token_length=DEFAULT_TOKEN_LENGTH)


@dataclass(frozen=True)
class AttentionBroker:
    """The host's single object, published on a step's ``transformer_options``.

    A pack builds its declaration from :attr:`AttentionTerm` — the host's own
    class, not a copy and not a protocol — so the pack never learns a host module
    name and the host never has to admit a foreign term. The same object is the
    host's reader: :meth:`declared` returns the terms a pack left on the step's
    options, in the order it declared them.
    """

    #: The canonical term class of ``attention_broker``, by identity.
    AttentionTerm = _AttentionTerm

    def declared(self, transformer_options: Mapping[str, Any] | None = None) -> tuple[_AttentionTerm, ...]:
        """The terms a pack declared on this step, in the order it declared them.

        An absent slot (every pack that declares nothing), an explicit ``None``
        and an empty declaration all mean the same thing here: there is nothing
        to compose, which is not an error.
        """
        slot = (transformer_options or {}).get(DECLARATION_SLOT)
        if not isinstance(slot, Mapping):
            return ()
        return tuple(slot.get(DECLARATION_FIELD) or ())


@dataclass(frozen=True)
class AttentionStep:
    """One step of the H3 pack execution path, and the host's attention seam on it.

    ``layout`` is the packed layout the path built for this step, frozen before
    anything is loaded. ``guard`` is the ceiling the step is refused under: it is
    a value, never a probe, and :func:`default_guard` documents the placeholder
    the finally agreed numbers replace. ``broker`` is the host's single object.
    """

    layout: PackedLayout
    guard: AttentionGuard = field(default_factory=default_guard)
    broker: AttentionBroker = field(default_factory=AttentionBroker)

    def options(self, transformer_options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Publish the host broker on this step's ``transformer_options``, in place.

        The path calls this before the pack wrappers run, so a pack finds the
        host's own term class on the slot. The broker is published once: a slot
        that already carries one keeps it.
        """
        options = {} if transformer_options is None else transformer_options
        options.setdefault(BROKER_KEY, self.broker)
        return options

    def declaration(self, transformer_options: Mapping[str, Any] | None = None) -> tuple[_AttentionTerm, ...]:
        """This step's declared terms, every row resolved against the step's layout.

        The broker is required on the slot: without the host object that carries
        the term class a declaration can be neither read nor checked, so a step
        whose options lost it refuses by name rather than running undeclared. A
        row outside this step's packed layout refuses naming the control that
        asked for it, with the contract's one remedy.
        """
        if transformer_options is None:
            transformer_options = self.options()
        broker = transformer_options.get(BROKER_KEY)
        if not isinstance(broker, AttentionBroker):
            raise PreparationError(
                f'{BROKER_KEY}: this step published no host attention broker, so a declared '
                f'{DECLARATION_SLOT} write can be neither read nor checked; {REMEDY}')
        terms = broker.declared(transformer_options)
        for term in terms:
            try:
                resolve(self.layout, term.rows)
            except PreparationError as exc:
                raise PreparationError(f'{term.control}: {exc}; {REMEDY}') from exc
        return terms

    def plan(self, transformer_options: Mapping[str, Any] | None = None) -> AttentionPlan:
        """The redistribution this step declares, resolved before a row is loaded."""
        return plan_attention(self.layout, self.declaration(transformer_options))

    def compose(self, logits, transformer_options: Mapping[str, Any] | None = None, *,
                mask=(), excluded=()) -> tuple[float, ...]:
        """This step's logits under the host-fixed order, from its declared terms.

        The declaration is read immediately before the composition: resolve the
        declared rows, apply the hard exclusions on top of the existing mask, sum
        the pulls, apply the one share, then normalize once. A hard zero stays
        zero, and a step that declared nothing composes to its own softmax.
        """
        return compose_attention(self.layout, self.declaration(transformer_options),
                                 logits=logits, mask=mask, excluded=excluded)

    def run(self, sample: Callable[[], Any], *, peak_vram_bytes: int, token_length: int,
            transformer_options: dict[str, Any] | None = None) -> Any:
        """Run one step inside the guard's ceilings, refused before ``sample`` is entered.

        The ceilings are this step's own, and the measurements are the caller's:
        an over-ceiling request never reaches ``sample`` at all.
        """
        self.options(transformer_options)
        return sample_under_guard(self.guard, sample,
                                  peak_vram_bytes=peak_vram_bytes, token_length=token_length)
