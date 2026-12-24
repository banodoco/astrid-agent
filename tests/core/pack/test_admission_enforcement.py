"""OH3-1 — the ``C7`` admission failure, reproduced in both declaration orders.

``C7`` is the Plan 151 probe finding that the host's bans are **self-attested**:
a provider that omits the footprint prohibition keys and declares ``writes: []``
is admitted, while a provider that truthfully declares the slot it writes is
refused, and no declaration order rescues a genuine collision. Each test below
states the behaviour admission must have; on the base revision they fail.

The tests drive the production admission path (the ``h3_av.provider`` point
adapter), so they keep their meaning while the implementation is consolidated
into the single admission module ``astrid.core.pack.provider_admission``.
"""
from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution,
    assemble_snapshot,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'

# The host's footprint prohibition keys. Omitting them asserts nothing, which is
# the self-attestation C7 names.
PROHIBITIONS = ('module_patches', 'class_patches', 'outside_scratch', 'http_dependency',
                'environment_reads', 'user_folder_reads', 'noise_mask')

OVERRIDE_NODE = [{'repository': 'https://example.org/fixture/comfy-nodes.git',
                  'commit': 'a' * 40, 'classes': ['MiniMaxH3AttentionOverride']}]


def _raw(capability: str | None = None):
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    # Capability keys are per-provider: a shared key would collide between
    # fixtures for reasons these cases are not about.
    rows = raw['capabilities']
    raw['capabilities'] = {} if capability is None else {capability: next(iter(rows.values()))}
    return raw


def _contribution(identifier, raw):
    pack = identifier.split('.', 1)[0]
    return ProviderContribution(identifier, 1,
        {'pack': pack, 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def _base():
    return {'prompt': {'status': 'compiles', 'node_requirements': [],
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}


def _admit(providers, **kwargs):
    return assemble_snapshot(_base(), providers, admitted_actions=['fixture.palette'],
        available_requirements=['fixture.palette'], used_kinds=['prompt'], **kwargs)


def _silent_empty_footprint():
    """Omits every prohibition key and declares ``writes: []`` while patching attention."""
    raw = _raw('fixture.silent')
    raw['footprint']['writes'] = []
    raw['footprint']['node_classes'] = ['MiniMaxH3AttentionOverride']
    assert not (set(PROHIBITIONS) & set(raw['footprint'])), 'the fixture must omit the keys, not deny them'
    return _contribution('fixture.silent', raw)


def _truthful_attention_write():
    """Declares the slot it really writes, under its real name."""
    raw = _raw('fixture.truthful')
    raw['footprint']['writes'] = [{'surface': 'optimized_attention_override', 'mode': 'exclusive'}]
    raw['footprint']['node_classes'] = ['MiniMaxH3AttentionOverride']
    return _contribution('fixture.truthful', raw)


def _write(name, surface, mode='exclusive'):
    raw = _raw()
    raw['footprint']['writes'] = [{'surface': surface, 'mode': mode}]
    return _contribution(name, raw)


ORDERS = pytest.mark.parametrize('reverse', [False, True], ids=['declared-first', 'declared-last'])


@ORDERS
def test_c7_empty_footprint_pack_that_patches_attention_is_refused(reverse):
    """The omission is not an assertion: an undeclared mutating capability is refused."""
    silent, truthful = _silent_empty_footprint(), _truthful_attention_write()
    providers = [truthful, silent] if reverse else [silent, truthful]
    with pytest.raises(ValueError) as error:
        _admit(providers, selected=['fixture.silent', 'fixture.truthful'])
    assert 'fixture.silent' in str(error.value)
    assert 'undeclared' in str(error.value)


@ORDERS
def test_c7_truthful_slot_declaration_is_admitted(reverse):
    """Honesty is admissible: the canonical attention resource carries the real slot."""
    silent, truthful = _silent_empty_footprint(), _truthful_attention_write()
    providers = [truthful, silent] if reverse else [silent, truthful]
    snapshot = _admit([truthful], selected=['fixture.truthful'])
    assert 'fixture.truthful' in snapshot.document['selected']
    # Declaring the same truth beside a silent pack still refuses the silent pack.
    with pytest.raises(ValueError) as error:
        _admit(providers, selected=['fixture.silent', 'fixture.truthful'])
    assert 'fixture.silent' in str(error.value)


@ORDERS
def test_c7_declaration_order_does_not_rescue_a_wildcard_collision(reverse):
    """``double_block/*`` collides with ``double_block/3``; order is not a remedy."""
    wildcard = _write('fixture.wildcard', 'patch_replace:dit/double_block/*')
    specific = _write('fixture.specific', 'patch_replace:dit/double_block/3')
    providers = [specific, wildcard] if reverse else [wildcard, specific]
    with pytest.raises(ValueError) as error:
        _admit(providers, selected=['fixture.wildcard', 'fixture.specific'])
    assert 'double_block' in str(error.value)


@ORDERS
def test_c7_declaration_order_does_not_rescue_a_nested_path_collision(reverse):
    """``blocks.3.attn`` encloses ``blocks.3.attn.forward``; order is not a remedy."""
    outer = _write('fixture.attn', 'forward_hook:dit/blocks.3.attn')
    inner = _write('fixture.attn-forward', 'forward_hook:dit/blocks.3.attn.forward')
    providers = [inner, outer] if reverse else [outer, inner]
    with pytest.raises(ValueError) as error:
        _admit(providers, selected=['fixture.attn', 'fixture.attn-forward'])
    assert 'blocks.3.attn' in str(error.value)


@ORDERS
def test_two_distinct_blocks_do_not_collide(reverse):
    """Structured overlap stays precise: sibling paths remain admissible."""
    third = _write('fixture.block-3', 'patch_replace:dit/double_block/3')
    fourth = _write('fixture.block-4', 'patch_replace:dit/double_block/4')
    providers = [fourth, third] if reverse else [third, fourth]
    snapshot = _admit(providers, selected=['fixture.block-3', 'fixture.block-4'])
    assert {'fixture.block-3', 'fixture.block-4'}.issubset(set(snapshot.document['selected']))


# --------------------------------------------------------------------- observed
# The bans are observed, not claimed: a transient patch is undone before the
# scope closes, so the value diff sees nothing, while the write journal records
# the write itself. These exercise the single admission module directly.


class AttentionSlot:
    """A host-owned attention slot, as a raw node would find it."""

    optimized_attention_override = 'stock'


def _journal():
    from astrid.core.pack.provider_admission import ProtectedWrites
    return ProtectedWrites(('attention',))


def test_transient_mutate_restore_is_caught_although_the_value_is_unchanged():
    """E14 half one: the patch is real even though the identity diff is blind."""
    journal = _journal()
    slot = AttentionSlot()
    isolated = journal.isolate(slot, 'attention')
    original = slot.optimized_attention_override
    isolated.optimized_attention_override = lambda: 'patch'
    isolated.optimized_attention_override = original
    assert slot.optimized_attention_override == 'stock'
    assert journal.observed == ('attention',)
    assert journal.restored == (('attention', 'optimized_attention_override'),)
    assert journal.write_count('attention') == 2
    assert journal.findings(()) == ('undeclared surface: attention',)


def test_persistent_mutation_is_caught():
    """E14 half two: a write that survives the scope is reported as a mutation."""
    journal = _journal()
    isolated = journal.isolate(AttentionSlot(), 'attention')
    isolated.optimized_attention_override = lambda: 'patch'
    assert journal.restored == ()
    assert journal.mutated == (('attention', 'optimized_attention_override'),)
    assert journal.findings(()) == ('undeclared surface: attention',)


def test_a_declared_surface_is_not_a_finding():
    """Observed enforcement stays precise: a declared write is admissible."""
    journal = _journal()
    journal.isolate(AttentionSlot(), 'attention').optimized_attention_override = lambda: 'patch'
    assert journal.findings(('attention',)) == ()
    assert journal.findings(('patch_replace:dit/blocks.3.attn',)) == ()


def test_patch_installed_but_never_ran_reports_a_zero_fire_count():
    """E20: an inert declaration is separated from a live one by its count."""
    never_ran = _journal()
    never_ran.install('attention', lambda: 'patched')
    assert never_ran.fire_count('attention') == 0
    assert never_ran.findings() == ('patch installed but never ran: attention',)
    ran = _journal()
    ran.install('attention', lambda: 'patched')()
    assert ran.fire_count('attention') == 1
    assert ran.findings() == ()


def test_wrapper_order_is_fixed_by_resource_type_not_by_pack_id():
    """E17: renaming a pack cannot move a wrapper past another resource type."""
    from astrid.core.pack.provider_admission import wrapper_order

    claimed = {'fixture.a-weights': ['weights:*'], 'fixture.z-attention': ['attention']}
    assert wrapper_order(claimed) == ('fixture.z-attention', 'fixture.a-weights')
    renamed = {'fixture.a-weights': ['weights:*'], 'fixture.000-attention': ['attention']}
    assert wrapper_order(renamed) == ('fixture.000-attention', 'fixture.a-weights')


def test_the_point_schema_carries_the_admission_grammar_exactly_once():
    """One grammar: the point's schema pattern and the module cannot diverge."""
    from astrid.core.pack.provider_admission import SURFACE, load_provider_schema
    from astrid.packs.h3_av.shared.contributions import POINT_DIR

    schema = load_provider_schema(POINT_DIR / 'provider.schema.json')
    declared = schema['properties']['footprint']['properties']['writes']['items']['properties']['surface']
    assert declared['pattern'] == SURFACE.pattern
    assert SURFACE.fullmatch('attention')
    assert SURFACE.fullmatch('optimized_attention_override')
    assert SURFACE.fullmatch('patch_replace:dit/double_block/3')
    assert not SURFACE.fullmatch('optimized_attention_overrides')
