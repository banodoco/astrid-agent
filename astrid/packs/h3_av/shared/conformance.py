"""The H3 conformance runner — Plan 151 ``OH3-5``, CPU contributor kit.

Two outside authors must be able to drop a pack beside ours, run one command and
either see it accepted or read a refusal that names what collided and what to do
about it. That is the whole of this module: it **runs the existing checks** and
turns each refusal into one :class:`Finding` — the failing surface and resource,
the two writers (or the single offending declaration), and one plain-language
remedy.

It owns no admission logic. ``astrid.core.pack.provider_admission`` decides, and
``astrid.packs.h3_av.shared.contributions`` binds it to the H3 provider point;
``astrid.packs.h3_av.shared.references`` decides reference declarations. This
module calls both and explains their answers, so a rule can never be spelled
twice and drift.

**The input is the frozen admitted-manifest form** — one provider manifest per
pack, the shape the single admission module already reads (``id`` plus
``sockets``/``footprint``/``parameters_schema``/…). The author-facing Tier 1
``contributes:`` vocabulary is the ``RS1`` candidate and is not frozen yet, so
this thin slice deliberately does not re-spell it; when ``RS1`` freezes that
vocabulary the desugaring gets one home and this runner reads it there.

On top of the refusal explanation this module now resolves each declared write
selector to the canonical resource admission keys a conflict on
(:class:`SelectorPreview`) — the resolution preview an author needs, produced
**without rendering** — so one command shows both what the host will do with a
file and, on a refusal, which two writers collided. The numeric per-step cost
each selector resolves to travels with the preview, so a conflict is legible
from numbers rather than a render.

The rest of the ``OH3-5`` kit lives beside this module and reads it back:
``shared.observer`` runs the stub *and* sampling diagnostic observer and reports
declared / observed / unexercised; ``shared.from_node`` drafts a manifest from an
external node's sample ``INPUT_TYPES``. ``pack from-node`` and the ``draft`` tier
belong to the generic lifecycle Plan 149 ``MOD-2b`` owns, which does not exist in
this tree yet; ``from_node`` names the exact seam it assumes and invents no
second lifecycle.

CPU only: no GPU, no renderer, no browser, nothing installed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml

from .contributions import (
    ContributionSnapshot,
    ProviderContribution,
    assemble_snapshot,
    resource_of,
    surfaces_overlap,
)
from .references import (
    Projection,
    ReferenceContractError,
    ReferenceOccurrence,
    ReferenceOccurrenceRegistry,
)

__all__ = [
    'DEFAULT_LIMITS',
    'Finding',
    'PackInput',
    'Report',
    'SelectorPreview',
    'admit',
    'as_contribution',
    'conform',
    'load_pack',
    'load_packs',
    'parse_refusal',
    'remedy_for',
]

#: The contract's own closing clause on every refusal it raises. Kept verbatim so
#: a reader recognises the wording the admission module already produced.
CONTRACT_REMEDY = 'remove one contribution or change the request.'

#: The host limits a pack-only conformance run needs. ``prompt`` and ``edit`` are
#: the native rows admission reads; a pack set that uses neither needs nothing
#: more, so an outside author never has to write a job to check a pack.
DEFAULT_LIMITS: Mapping[str, Any] = {
    'prompt': {'status': 'compiles', 'node_requirements': [],
               'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}},
    'edit': {'node_requirements': []},
}

#: Keys a pack *file* carries that are not part of the admitted manifest: the
#: runner's own bookkeeping plus the provenance header an example fixture keeps
#: beside its manifest (``api``/``version``/… are authoring metadata, not fields
#: admission reads). Everything else in the file is the manifest, verbatim.
_PACK_KEYS = frozenset({'id', 'provenance', 'references',
                        'api', 'summary', 'example', 'version', 'effects'})

#: The write grammar's surfaces, as the point schema spells them. Used only to
#: recover the surface a refusal names when the reason text carries it (the
#: ``share`` and ``wrap`` refusals name writers, not always the surface).
_SURFACE = re.compile(
    r'(?:wrapper:[^/]+/[^\s;]+|object_patch:[^\s;]+|patch_replace:[^\s;]+'
    r'|weights:[^\s;]+|forward_hook:[^\s;]+|denoise_mask_fn|optimized_attention_override)')

#: One plain-language remedy per refusal class, matched on the contract's own
#: reason text. First match wins; the contract's closing clause is the fallback,
#: so every finding always carries a remedy.
_REMEDIES: tuple[tuple[str, str], ...] = (
    ('both share the attention rows',
     'keep one `share` per row: move one pack to a disjoint block, or write it as a `pull`'),
    ('have incompatible writes to',
     'two writers reach the same rows with modes the host cannot order: keep one writer, '
     'or make both `pull` so they compose'),
    (' chain ', 'a `chain` needs an order: declare `dependencies` so the host knows which pack sits outside'),
    (' wrap ', 'two wrappers on one call need an order: declare `dependencies` naming the outer wrapper'),
    ('may_skip_inner',
     'a wrapper that may skip inner evaluations cannot sit beside another per-step writer: keep only one'),
    ('declares raw node code with no write footprint',
     'declare what the raw node writes in `footprint.writes`, or drop the node'),
    ('undeclared mutating capability observed at execution',
     'declare this surface in `footprint.writes`, or stop writing it'),
    ('two guider writers', 'at most one pack may own the `guider` socket in a pass'),
    ('two loop writers', 'at most one pack may own the `loop` socket in a pass'),
    ('declared footprint refusal', 'this pack refuses a feature the job uses: drop the pack or the feature'),
    ('requirement is missing',
     'the job does not offer this requirement: add it to the job, or drop it from the footprint'),
    ('provider is absent', 'select a pack this job actually has'),
    ('duplicate contribution id', 'two packs declare one id: give each pack a unique id'),
    ('invalid footprint write',
     'this surface is outside the frozen write grammar: use a surface the point schema admits'),
    ('invalid H3 contribution', 'the manifest does not match the point schema at the location named above'),
    ('mask claim requires a declared mask_time parameter',
     'declare a `mask_time` clock in frames for the held region'),
    ('requires the canonical attention resource',
     '`pull` and `share` compose only on the canonical `attention` resource'),
)


def remedy_for(reason: str) -> str:
    """One plain-language remedy for a refusal reason, never empty."""
    for needle, remedy in _REMEDIES:
        if needle in reason:
            return remedy
    return f'fix the declaration named above, then re-run the check ({CONTRACT_REMEDY})'


def parse_refusal(message: str) -> tuple[tuple[str, ...], str] | None:
    """``(writers, reason)`` from the contract's refusal text, or ``None``.

    The admission module and the reference registry both spell a refusal as
    ``<writer> and <writer>: <reason>; <remedy>`` or ``<subject>: <reason>;
    <remedy>``. Reading the writers back out is what lets the runner report *who*
    collided without re-deriving the rule that fired.
    """
    body, separator, _ = message.rpartition('; ')
    if not separator:
        body = message
    left, separator, reason = body.partition(': ')
    if not separator or not left.strip():
        return None
    writers = tuple(part.strip() for part in left.split(' and ')) if ' and ' in left else (left.strip(),)
    return writers, reason.strip()


def _surfaces_in(text: str) -> tuple[str, ...]:
    """Every surface the reason text names, deduplicated and sorted."""
    return tuple(sorted(set(_SURFACE.findall(text))))


def _resource_in(text: str, surfaces: Sequence[str]) -> str:
    """The canonical resource the refusal concerns, by name where possible."""
    if surfaces:
        resource = resource_of(surfaces[0])
        if all(resource_of(surface) == resource for surface in surfaces):
            return resource
    if 'attention rows' in text:
        return 'attention'
    return ''


@dataclass(frozen=True)
class Finding:
    """One conformance problem, in the order a reader needs it.

    ``writers`` is the two colliding writers, or the single offending declaration
    when the refusal names one subject. ``surfaces``/``resource`` name the failing
    surface and its canonical resource; ``detail`` is the contract's own reason
    verbatim; ``remedy`` is the one thing to change.
    """

    code: str
    writers: tuple[str, ...]
    surfaces: tuple[str, ...]
    resource: str
    detail: str
    remedy: str

    def line(self) -> str:
        """``<code> <surface or resource>: <reason> -> <remedy>``, on one line.

        The reason already names the two writers (or the offending declaration),
        so it is not repeated here.
        """
        where = ', '.join(self.surfaces) or self.resource or 'pack set'
        return f'[{self.code}] {where}: {self.detail} -> {self.remedy}'


@dataclass(frozen=True)
class SelectorPreview:
    """One declared selector resolved to the canonical resource it reaches.

    The author's own write row — the ``surface`` string and the ``mode`` — sits
    beside the canonical ``resource`` admission keys a conflict on, the write
    ``scope``, and the numeric per-step ``cost`` the admitted plan resolved.
    Every field is read back from the single admission module, so a preview is
    the resolution admission is about to run: nothing here renders, loads a
    model or re-decides a rule.
    """

    pack: str
    surface: str
    mode: str
    resource: str
    scope: str = 'global'
    cost: tuple[float, ...] = ()

    def line(self) -> str:
        """``<pack> <surface> (<mode>[ <scope>]) -> <resource>``, on one line."""
        scope = '' if self.scope == 'global' else f' in {self.scope}'
        return f'{self.pack} {self.surface} ({self.mode}{scope}) -> {self.resource}'


@dataclass(frozen=True)
class Report:
    """The outcome of one conformance run: accepted, or every finding.

    ``previews`` is the resolution each declared selector reaches, sorted, so an
    author reads *what the host will do with their file* before a renderer is
    ever involved.
    """

    accepted: bool
    findings: tuple[Finding, ...]
    selected: tuple[str, ...]
    digest: str | None
    references: tuple[str, ...] = ()
    projections: int = 0
    previews: tuple[SelectorPreview, ...] = ()

    def __bool__(self) -> bool:
        return self.accepted

    def render(self) -> str:
        """One printable explanation an outside author can act on unaided."""
        packs = ', '.join(self.selected) or 'no packs'
        if self.accepted:
            head = (f'accepted: {len(self.selected)} pack(s) [{packs}], '
                    f'{self.projections} reference projection(s), digest {self.digest}')
        else:
            head = f'refused: {len(self.findings)} problem(s) across {len(self.selected)} pack(s) [{packs}]'
        lines = [head]
        lines.extend(f'- {finding.line()}' for finding in self.findings)
        if self.previews:
            lines.append(f'previews: {len(self.previews)} selector(s) resolved, nothing rendered')
            lines.extend(f'- {preview.line()}' for preview in self.previews)
        return '\n'.join(lines)


#: A pack may be handed to :func:`conform` as an admitted manifest, a
#: ``ProviderContribution``, or a path to a YAML file holding either.
PackInput = Mapping[str, Any] | ProviderContribution | str | Path


def load_pack(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """Read one pack file (or pass a mapping through) into ``{id, references, manifest}``.

    The file is an admitted manifest with its ``id`` beside it; the runner's own
    keys (``id``, ``references``, provenance header) are lifted out and the rest
    is the manifest admission reads, untouched. Loading is idempotent, so a pack
    already read by :func:`load_packs` can be handed straight back in.
    """
    if isinstance(source, Mapping):
        raw = dict(source)
        if 'manifest' in raw and 'footprint' not in raw:
            return raw
    else:
        raw = yaml.safe_load(Path(source).read_text())
    if not isinstance(raw, Mapping) or not isinstance(raw.get('id'), str) or not raw['id'].strip():
        raise ValueError(f'{source}: a pack file is one mapping carrying a non-empty string id')
    manifest = {key: value for key, value in raw.items() if key not in _PACK_KEYS}
    references = raw.get('references', ())
    if not isinstance(references, (list, tuple)):
        raise ValueError(f'{source}: references must be a list')
    return {'id': raw['id'], 'provenance': raw.get('provenance'), 'manifest': manifest,
            'references': list(references)}


def load_packs(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    """Read a directory of ``*.yaml``/``*.yml`` packs, or an explicit list of files."""
    files: list[Path] = []
    for path in paths:
        candidate = Path(path)
        if candidate.is_dir():
            files.extend(sorted(p for p in candidate.iterdir()
                                if p.suffix in ('.yaml', '.yml') and p.is_file()))
        else:
            files.append(candidate)
    return [load_pack(path) for path in files]


def _provenance(identifier: str, given: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The provenance admission requires; a pack with no header gets a placeholder."""
    if given is not None:
        return given
    return {'pack': identifier.split('.', 1)[0], 'version': '1.0.0', 'digest': 'a' * 64}


def as_contribution(pack: Mapping[str, Any]) -> ProviderContribution:
    """One loaded pack as the admission module's own contribution record."""
    identifier = pack['id']
    return ProviderContribution(identifier, 1, _provenance(identifier, pack.get('provenance')),
                                pack['manifest'])


def _declared_surfaces(packs: Sequence[Mapping[str, Any]]) -> dict[str, tuple[str, ...]]:
    """Each pack's declared write surfaces, for naming a collision by name."""
    surfaces: dict[str, tuple[str, ...]] = {}
    for pack in packs:
        writes = (pack['manifest'].get('footprint') or {}).get('writes') or ()
        surfaces[pack['id']] = tuple(row['surface'] for row in writes
                                     if isinstance(row, Mapping) and 'surface' in row)
    return surfaces


def _previews(packs: Sequence[Mapping[str, Any]],
              snapshot: ContributionSnapshot | None) -> tuple[SelectorPreview, ...]:
    """Resolve each declared selector to its canonical resource, unrendered.

    ``resource_of`` is admission's own reading of a surface, so the resource a
    preview names is the resource admission will key a conflict on. The numeric
    ``cost`` comes from the admitted plan when it was admitted, and is empty on a
    refusal — the preview never guesses.
    """
    costs: dict[str, tuple[float, ...]] = {}
    if snapshot is not None:
        for owner, footprint in snapshot.document['footprints'].items():
            costs[owner] = tuple(footprint.get('cost', ()))
    previews = [
        SelectorPreview(pack['id'], row['surface'], row.get('mode', ''),
                        resource_of(row['surface']), row.get('scope', 'global'),
                        costs.get(pack['id'], ()))
        for pack in packs
        for row in ((pack['manifest'].get('footprint') or {}).get('writes') or ())
        if isinstance(row, Mapping) and isinstance(row.get('surface'), str)]
    return tuple(sorted(previews, key=lambda preview: (preview.pack, preview.surface, preview.mode)))


def _collision(declared: Mapping[str, tuple[str, ...]], writers: Sequence[str]) -> tuple[str, ...]:
    """The pair of declared surfaces that collided, if the two writers name packs."""
    if len(writers) != 2:
        return ()
    first, second = declared.get(writers[0], ()), declared.get(writers[1], ())
    for left in first:
        for right in second:
            if resource_of(left) == resource_of(right) or surfaces_overlap(left, right):
                return tuple(sorted({left, right}))
    return ()


def _finding(code: str, message: str, declared: Mapping[str, tuple[str, ...]]) -> Finding:
    """Turn one contract refusal into a finding, or fall back to the raw message."""
    parsed = parse_refusal(message)
    if parsed is None:
        return Finding(code, (), (), '', message, remedy_for(message))
    writers, reason = parsed
    surfaces = _collision(declared, writers) or _surfaces_in(reason)
    return Finding(code, tuple(sorted(writers)), surfaces, _resource_in(reason, surfaces),
                   reason, remedy_for(reason))


def _occurrence(raw: Mapping[str, Any]) -> ReferenceOccurrence:
    projections = tuple(
        Projection(row['mechanism'], row.get('placement') or f"{row['mechanism']}:place",
                   row.get('order', 0), row.get('token_cost', 0), row.get('domain', 'video'),
                   row.get('coordinate_system'))
        for row in raw.get('projections', ()))
    return ReferenceOccurrence(raw['pack'], raw['asset'], raw['occurrence'],
                               raw.get('source', 'video'),
                               projections or (Projection('conditioning', 'per_branch:latents',
                                                          0, 0, 'video'),),
                               raw.get('at_seconds'))


def admit(packs: Sequence[Mapping[str, Any]], *, limits: Mapping[str, Any] | None = None,
          selected: Sequence[str] | None = None, job_facts: Mapping[str, Any] | None = None,
          available_requirements: Sequence[str] | None = None,
          admitted_actions: Sequence[str] | None = None) -> ContributionSnapshot:
    """Admit one loaded pack set through the single admission module.

    The one call site for admission in this package, shared by :func:`conform`
    and the diagnostic observer so neither spells the rule twice. Defaults let an
    outside author check a pack with nothing but their files: the whole set is
    selected, its own requirements and actions are taken as available, and the
    job is a single step.
    """
    contributions = [as_contribution(pack) for pack in packs]
    wanted = list(selected) if selected is not None else [contribution.id for contribution in contributions]
    facts = dict(job_facts) if job_facts is not None else {'steps': 1}
    requirements = (list(available_requirements) if available_requirements is not None
                    else sorted({requirement for pack in packs
                                 for requirement in (pack['manifest'].get('footprint') or {}).get('requirements', ())}))
    actions = (list(admitted_actions) if admitted_actions is not None
               else sorted({action for pack in packs for action in pack['manifest'].get('actions', ())}))
    return assemble_snapshot(limits if limits is not None else DEFAULT_LIMITS, contributions,
                             selected=wanted, job_facts=facts,
                             available_requirements=requirements, admitted_actions=actions)


def conform(packs: Sequence[PackInput] = (), *, references: Sequence[Mapping[str, Any]] = (),
            limits: Mapping[str, Any] | None = None,
            selected: Sequence[str] | None = None,
            job_facts: Mapping[str, Any] | None = None,
            available_requirements: Sequence[str] | None = None,
            admitted_actions: Sequence[str] | None = None,
            stage: str = 'pack') -> Report:
    """Check one pack set against the frozen Plan 151 contract and explain any refusal.

    Packs are admitted through the single admission module (so a rule is never
    spelled here), and every reference declaration is declared on the occurrence
    registry. Each refusal becomes one :class:`Finding` naming the surface and
    resource, the two writers (or the offending declaration) and one remedy. The
    report also carries a :class:`SelectorPreview` for every declared write, so an
    author sees how each selector resolves before anything is rendered.

    Defaults are set so an outside author needs nothing but their pack files: the
    whole set is selected, its own requirements and actions are taken as
    available, and the job is a single step. Pass ``available_requirements`` or
    ``admitted_actions`` to check a pack whose requirements the job does not
    offer.
    """
    loaded = [load_pack(pack) for pack in packs]
    declared = _declared_surfaces(loaded)

    findings: list[Finding] = []
    snapshot: ContributionSnapshot | None = None
    try:
        snapshot = admit(loaded, limits=limits, selected=selected, job_facts=job_facts,
                         available_requirements=available_requirements,
                         admitted_actions=admitted_actions)
    except (ValueError, ReferenceContractError) as refusal:
        findings.append(_finding('conflict', str(refusal), declared))

    identities: list[str] = []
    projections = 0
    if snapshot is not None:
        registry = ReferenceOccurrenceRegistry(stage=stage)
        try:
            for raw in [reference for pack in loaded for reference in pack['references']] + list(references):
                identities.append(registry.declare(_occurrence(raw)))
            projections = len(registry.projections())
            registry.pack()
        except (ValueError, ReferenceContractError, KeyError, TypeError) as refusal:
            findings.append(_finding('reference', str(refusal), declared))

    chosen = (tuple(sorted(snapshot.document['selected'])) if snapshot is not None
              else tuple(sorted(selected if selected is not None else [pack['id'] for pack in loaded])))
    findings.sort(key=lambda finding: (finding.code, finding.writers, finding.surfaces, finding.detail))
    return Report(accepted=not findings, findings=tuple(findings), selected=chosen,
                  digest=None if snapshot is None else snapshot.digest,
                  references=tuple(sorted(set(identities))), projections=projections,
                  previews=_previews(loaded, snapshot))


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m astrid.packs.h3_av.shared.conformance <pack>…``: check and explain.

    Each argument is a pack file or a directory of them. The report goes to
    stdout and the exit status is ``0`` when the whole set is admitted, ``1``
    when it is refused — so the one command an outside author runs is also the
    one their CI can gate on.
    """
    import argparse

    parser = argparse.ArgumentParser(description='Check an H3 pack set against the Plan 151 contract.')
    parser.add_argument('packs', nargs='+', help='pack file(s) or director(ies) of *.yaml packs')
    args = parser.parse_args(argv)
    report = conform(load_packs(args.packs))
    print(report.render())
    return 0 if report.accepted else 1


if __name__ == '__main__':
    raise SystemExit(main())
