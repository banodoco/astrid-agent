"""Red/green evidence for Plan 151 `OH3-2`: one scenario list, two revisions.

Run from a worktree holding the module under test. Each scenario declares the
outcome the card requires: ``want='refuse'`` (the contract must refuse, naming
what clashed and one remedy) or ``want='hold'`` (it must admit, and any
``assert`` inside the scenario is part of the contract).

On the card's base revision ``astrid/packs/h3_av/shared/references.py`` does not
exist, so the contract is absent and every row is unsatisfied; on the fixed
revision every row matches. The last ``E13`` row is a **legacy** row: it runs the
existing wire-format validator to record the rule this card replaces (an asset
bound to a non-``model`` lowering is refused today), so the difference is visible
rather than asserted.
"""
import sys

try:
    from astrid.packs.h3_av.shared import references as R
except ImportError:
    R = None

NODE = {'repository': 'https://example.org/fixture/comfy-nodes.git', 'commit': 'a' * 40,
        'class': 'FixtureConditioning'}
API = ('ReferenceOccurrenceRegistry', 'ReferenceOccurrence', 'Projection', 'Lowering',
       'MaskClaim', 'admit_source', 'admit_lowering', 'combine_holds', 'region')

CASES = []


def case(name, want):
    def register(fn):
        CASES.append((name, want, fn))
        return fn
    return register


def projection(mechanism, **overrides):
    fields = {'placement': f'{mechanism}.place', 'order': 0, 'token_cost': 0, 'domain': 'video',
              'coordinate_system': None}
    fields.update(overrides)
    return R.Projection(mechanism, fields['placement'], fields['order'], fields['token_cost'],
                        fields['domain'], fields['coordinate_system'])


def occurrence(asset, label, **overrides):
    fields = {'source': 'video', 'at_seconds': None, 'projections': (projection('conditioning'),)}
    fields.update(overrides)
    return R.ReferenceOccurrence(asset, label, fields['source'], tuple(fields['projections']),
                                 fields['at_seconds'])


# --- E08 three projections, one identity -------------------------------------

@case('E08 three projections share one identity', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence('refmod-asset', 'subject-a', projections=[
        projection('conditioning'), projection('tokenizer', token_cost=12),
        projection('host_continuation')]))
    placed = registry.projections()
    assert len(placed) == 3, placed
    assert {row.occurrence_id for row in placed} == {identity}
    assert registry.identities() == (identity,)


@case('E08 the tokenizer projection runs before encode', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    registry.declare(occurrence('asset-a', 'one', projections=[
        projection('host_continuation'), projection('tokenizer'), projection('conditioning')]))
    assert [row.mechanism for row in registry.projections()] == [
        'tokenizer', 'conditioning', 'host_continuation']


@case('E08 a projection cannot claim another mechanism coordinate system', 'refuse')
def _():
    projection('tokenizer', coordinate_system='frame')


# --- E09 same asset declared twice -------------------------------------------

@case('E09 the same asset declared twice is two identities', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    first = registry.declare(occurrence('shared-asset', 'subject-a'))
    second = registry.declare(occurrence('shared-asset', 'pose-b'))
    assert first != second
    assert registry.identities() == (first, second)


# --- E10 duplicate assets, removal and retry ---------------------------------

@case('E10 a duplicate declaration is a retained take, not a truncation', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence('dup-asset', 'shot-1'))
    assert registry.declare(occurrence('dup-asset', 'shot-1')) == identity
    assert [take.ordinal for take in registry.takes(identity)] == [1, 2]


@case('E10 removal and retry keep every take', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence('dup-asset', 'shot-1'))
    other = registry.declare(occurrence('other-asset', 'shot-2'))
    registry.remove(identity)
    assert registry.identities() == (other,)
    assert len(registry.takes(identity)) == 1
    assert registry.declare(occurrence('dup-asset', 'shot-1')) == identity
    assert [take.ordinal for take in registry.takes(identity)] == [1, 2]
    assert len(registry.history()) == 3


# --- E11 equal timestamps in unrelated domains -------------------------------

@case('E11 equal timestamps in unrelated domains are not collapsed', 'hold')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    video = registry.declare(occurrence('video-asset', 'a', at_seconds=3.2,
                                        projections=[projection('conditioning', domain='video')]))
    audio = registry.declare(occurrence('audio-asset', 'b', at_seconds=3.2,
                                        projections=[projection('conditioning', domain='audio')]))
    groups = registry.groups()
    assert video != audio
    assert [(domain, at) for domain, at, _ in groups] == [('audio', 3.2), ('video', 3.2)]


# --- E12 multi-output lowering ------------------------------------------------

@case('E12 a multi-output lowering is admitted all-or-nothing', 'hold')
def _():
    lowering = R.Lowering('mmh3.reference', 'conditioning', reads=('clip', 'vae'),
                          assets=('asset-a',), slots=('conditioning', 'latents', 'mask'))
    assert R.admit_lowering(lowering, 'pack').slots == ('conditioning', 'latents', 'mask')
    produced = {'conditioning': 'c', 'latents': 'l', 'mask': 'm'}
    assert tuple(R.lower(lowering, produced, 'pack')) == ('conditioning', 'latents', 'mask')


@case('E12 a missing declared slot refuses the whole lowering', 'refuse')
def _():
    lowering = R.Lowering('mmh3.reference', 'conditioning',
                          slots=('conditioning', 'latents', 'mask'))
    R.lower(lowering, {'conditioning': 'c', 'mask': 'm'}, 'pack')


@case('E12 an undeclared output is refused as arbitrary latents', 'refuse')
def _():
    lowering = R.Lowering('mmh3.reference', 'conditioning', slots=('conditioning',))
    R.lower(lowering, {'conditioning': 'c', 'latents': 'l'}, 'pack')


# --- E13 an asset bound to a non-`model` lowering -----------------------------

@case('E13 an asset on a non-model lowering is admitted', 'hold')
def _():
    admitted = R.admit_lowering(
        R.Lowering('pack.conditioning', 'conditioning', reads=('video',), assets=('asset-a',),
                   slots=('conditioning',)), 'pack')
    assert admitted.kind == 'conditioning'
    assert admitted.assets == ('asset-a',)


@case('E13 (legacy) the wire format refuses an asset on a non-model lowering', 'refuse')
def _():
    from astrid.packs.h3_av.shared.contributions import validate_lowering_records
    fields = {
        'sockets': ['conditioning'],
        'nodes': [{'repository': NODE['repository'], 'commit': NODE['commit'],
                   'classes': [NODE['class']]}],
        'ports': {'conditioning': 'CONDITIONING', 'asset_in': 'CONDITIONING',
                  'output': 'CONDITIONING'},
        'parameters_schema': {'type': 'object', 'properties': {'ref': {'type': 'string'}}},
        'clocks': {},
        'mask_claims': [],
        'lowerings': [{
            'id': 'fixture', 'socket': 'conditioning', 'node': dict(NODE),
            'inputs': {
                'conditioning': {'source': 'conditioning'},
                'asset_in': {'admitted_asset': 'ref', 'expected_type': 'CONDITIONING',
                             'loader': {**NODE, 'input': 'asset', 'output': 'IMAGE'}},
            },
            'outputs': ['output'], 'output': 'output', 'stage': 'per_branch'}],
    }
    validate_lowering_records('fixture.pack', fields)


# --- read-only sources --------------------------------------------------------

@case('CLIP, VAE and VIDEO are admitted as read-only sources', 'hold')
def _():
    assert R.READ_ONLY_SOURCES == ('clip', 'vae', 'video')
    for kind in R.READ_ONLY_SOURCES:
        assert R.admit_source(kind, 'pack') == kind


@case('a read-only source cannot be a declared output', 'refuse')
def _():
    R.admit_lowering(R.Lowering('pack.writeback', 'conditioning', slots=('clip',)), 'pack')


@case('a handle read before its stage is refused', 'refuse')
def _():
    R.admit_source('clip', 'collect')


# --- the `hold` rule ----------------------------------------------------------

@case('holds combine with an elementwise min', 'hold')
def _():
    combined = R.combine_holds([R.region('video', 8, [(2, 5, 0.4)]),
                                R.region('video', 8, [(4, 7, 0.9)])], 8)
    assert combined['video'] == (1.0, 1.0, 0.4, 0.4, 0.4, 0.9, 0.9, 1.0), combined['video']


@case('a hard zero stays zero', 'hold')
def _():
    combined = R.combine_holds([R.region('video', 6, [(2, 4, 0.0)]),
                                R.region('video', 6, [(3, 5, 1.0)])], 6)
    assert combined['video'] == (1.0, 1.0, 0.0, 0.0, 1.0, 1.0), combined['video']


@case('no claim can un-hold another region', 'hold')
def _():
    holder = R.region('video', 6, [(1, 3, 0.25)])
    permissive = R.region('video', 6)
    assert R.combine_holds([holder, permissive], 6)['video'] == (1.0, 0.25, 0.25, 1.0, 1.0, 1.0)
    assert R.combine_holds([permissive, holder], 6)['video'] == (
        R.combine_holds([holder, permissive], 6)['video'])


@case('video and audio are held separately', 'hold')
def _():
    combined = R.combine_holds([R.region('video', 4, [(0, 1, 0.0)]),
                                R.region('audio', 4, [(3, 4, 0.5)])], 4)
    assert combined['video'] == (0.0, 1.0, 1.0, 1.0), combined['video']
    assert combined['audio'] == (1.0, 1.0, 1.0, 0.5), combined['audio']


@case('a claim of the wrong length is refused', 'refuse')
def _():
    R.combine_holds([R.region('video', 6)], 4)


# --- pack once and freeze -----------------------------------------------------

@case('declaring after the pack is refused', 'refuse')
def _():
    registry = R.ReferenceOccurrenceRegistry()
    registry.declare(occurrence('asset-a', 'one'))
    registry.pack()
    registry.declare(occurrence('asset-b', 'two'))


@case('declaration order does not change the packed layout', 'hold')
def _():
    entries = [occurrence('asset-a', 'one', at_seconds=2.0, projections=[
        projection('conditioning', order=1), projection('tokenizer', token_cost=4)]),
        occurrence('asset-b', 'two', at_seconds=1.0)]
    forward, backward = R.ReferenceOccurrenceRegistry(), R.ReferenceOccurrenceRegistry()
    for entry in entries:
        forward.declare(entry)
    for entry in reversed(entries):
        backward.declare(entry)
    assert forward.pack().digest == backward.pack().digest


if R is None:
    print('module: absent — astrid/packs/h3_av/shared/references.py')
    print(f'absent public API: {list(API)}')
    print(f'\n0/{len(CASES)} scenarios behave as the card requires; the contract module is absent')
    sys.exit(1)

print(f'module: {R.__file__}')
missing = [name for name in API if not hasattr(R, name)]
if missing:
    print(f'absent public API: {missing}')
wrong = 0
for name, want, run in CASES:
    detail = ''
    try:
        run()
        got = 'hold'
    except Exception as exc:
        got = 'refuse'
        detail = f'{type(exc).__name__}: {exc}'
    if want == got:
        print(f'  ok      {name}' + (f'  [{detail}]' if got == 'refuse' else ''))
    else:
        wrong += 1
        print(f'  WRONG   {name}: wanted {want}, got {got}' + (f'  [{detail}]' if detail else ''))
print(f'\n{len(CASES) - wrong}/{len(CASES)} scenarios behave as the card requires'
      + (f'; {len(missing)} API symbols absent' if missing else ''))
sys.exit(1 if wrong or missing else 0)
