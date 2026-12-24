"""The H3 diagnostic observer — Plan 151 ``OH3-5``, CPU contributor kit.

A Tier 2 author brings a node; before anyone trusts it the host has to show what
it actually did. This module runs the admitted pack set through the host's own
instrumentation across a **stub** step and a **sampling** step and reports three
sets, plainly:

* **declared** — every ``(owner, surface)`` the admitted plan protects;
* **observed** — the ones that actually executed;
* **unexercised** — the ones that installed and never ran.

It owns no rule. The admitted plan is the single admission module's
(``enforcement_plan`` through ``execution_counters``), so a surface this module
reports is one admission already named; nothing here re-decides a write.

**A clean run never raises trust by itself.** :class:`Observation` reports
``trust == 'unverified'`` and ``status == 'draft'`` always, and
:meth:`Observation.promote` refuses: a pack that ran cleanly is still an
unverified draft until a human reads the footprint, so the observer can never
turn one into a trusted, stackable pack on its own. Promotion belongs to the
generic ``draft`` lifecycle Plan 149 ``MOD-2b`` owns.

CPU only: the two steps are a walk over the frozen snapshot driven by a
fixture-supplied schedule of ``(owner, surface)`` executions. It loads no model,
renders nothing and reaches no GPU, so a full report costs nothing to produce.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .conformance import DEFAULT_LIMITS, PackInput, admit, load_pack
from .contributions import ContributionSnapshot, enforcement_plan, execution_counters

#: The two steps the card names, run in this order.
STEPS: tuple[str, ...] = ('stub', 'sample')

#: The trust a report can carry. It is never raised by the observer.
UNVERIFIED = 'unverified'

#: The lifecycle state of anything the drafter produces; the observer preserves it.
DRAFT = 'draft'


class DraftPromotionError(RuntimeError):
    """The observer will not promote a draft; the generic lifecycle owns that."""


@dataclass(frozen=True)
class Observation:
    """One observer run: declared, observed and unexercised, over its steps.

    ``isolated`` names the owners admission marked raw-exclusive — raw node code
    that declared no write footprint, so it may only run alone. ``trust`` and
    ``status`` are constants: a clean run reports them unchanged.
    """

    declared: tuple[tuple[str, str], ...]
    observed: tuple[tuple[str, str], ...]
    unexercised: tuple[tuple[str, str], ...]
    steps: tuple[str, ...]
    isolated: tuple[str, ...] = ()
    trust: str = UNVERIFIED
    status: str = DRAFT

    @property
    def clean(self) -> bool:
        """Every declared write ran: nothing was installed and left inert."""
        return not self.unexercised

    @property
    def raises_trust(self) -> bool:
        """A clean run never raises trust; this is always ``False``."""
        return False

    def promote(self) -> None:
        """Refuse: only the generic ``draft`` lifecycle (Plan 149 ``MOD-2b``) promotes."""
        raise DraftPromotionError(
            'the diagnostic observer never promotes a draft: a clean run proves nothing, '
            'so promotion belongs to the generic draft lifecycle (Plan 149 MOD-2b)')

    def render(self) -> str:
        """The three sets, in plain words, on one screen."""
        lines = [f'observed: {len(self.observed)}/{len(self.declared)} declared write(s) ran '
                 f'across {len(self.steps)} step(s) [{", ".join(self.steps)}]',
                 f'trust: {self.trust} (a clean run proves nothing; status stays {self.status})']
        lines.extend(f'- declared   {owner} {surface}' for owner, surface in self.declared)
        lines.extend(f'- observed   {owner} {surface}' for owner, surface in self.observed)
        lines.extend(f'- unexercised {owner} {surface}' for owner, surface in self.unexercised)
        lines.extend(f'- isolated   {owner}' for owner in self.isolated)
        return '\n'.join(lines)


class _Stub:
    """A CPU stand-in for one protected write: calling it records one execution."""

    def __init__(self, counters: Any, owner: str, surface: str):
        self._counters = counters
        self._owner = owner
        self._surface = surface

    def __call__(self) -> None:
        self._counters.record(self._owner, self._surface)


def observe_snapshot(snapshot: ContributionSnapshot, *,
                     fires: Mapping[str, Sequence[tuple[str, str]]] | None = None,
                     steps: Sequence[str] = STEPS) -> Observation:
    """Run one admitted snapshot's declared writes through a stub and sampling step.

    ``fires`` maps a step name to the ``(owner, surface)`` writes that executed in
    it. A named write admission did not instrument is refused rather than
    silently dropped, so a fixture cannot claim an execution the plan does not
    protect. Anything left unrun is reported as **unexercised**.
    """
    counters = execution_counters(snapshot)
    stubs = {(owner, surface): _Stub(counters, owner, surface) for owner, surface in counters.installed}
    schedule = dict(fires or {})
    for step in steps:
        for row in schedule.get(step, ()):
            entry = (row[0], row[1])
            if entry not in stubs:
                raise ValueError(f'{entry[0]} {entry[1]}: admission did not instrument this surface '
                                 f'(step {step!r})')
            stubs[entry]()
    report = counters.report()
    plan = enforcement_plan(snapshot)
    return Observation(
        declared=tuple(sorted((row['owner'], row['surface']) for row in report['installed'])),
        observed=tuple(sorted((row['owner'], row['surface']) for row in report['fired'])),
        unexercised=tuple(sorted((row['owner'], row['surface']) for row in report['never_ran'])),
        steps=tuple(steps), isolated=tuple(plan['isolated']))


def observe(packs: Sequence[PackInput], *,
            fires: Mapping[str, Sequence[tuple[str, str]]] | None = None,
            steps: Sequence[str] = STEPS,
            limits: Mapping[str, Any] | None = None) -> Observation:
    """Admit a pack set on CPU and diagnose it; loads no model and renders nothing."""
    loaded = [load_pack(pack) for pack in packs]
    snapshot = admit(loaded, limits=limits if limits is not None else DEFAULT_LIMITS)
    return observe_snapshot(snapshot, fires=fires, steps=steps)


__all__ = ['DRAFT', 'UNVERIFIED', 'DraftPromotionError', 'Observation', 'STEPS',
           'observe', 'observe_snapshot']
