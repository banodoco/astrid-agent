"""One admission module and observed enforcement — Plan 151 `OH3-1`.

Evidence class: **before the wire freeze** — Plan 151 `tasks.md` -> RS1 evidence
bar, cases `E14`-`E20` and `E25`. Every case runs the shared admission authority
on a synthetic manifest: CPU only, no GPU, no browser, no ComfyUI, no install.

`OH3-1` retires the second admission copy and makes the bans **observed, not
claimed**. The `C7` failure is reproduced in both declaration orders and then
caught: a pack that omits the bans and declares ``writes: []`` is admitted while
the truthful ``optimized_attention_override`` slot name fails validation, two
surfaces that genuinely overlap are admitted as non-overlapping, and the admitted
order follows pack id. Each of those is a refusal here, and every refusal names
the control and one remedy.

Consolidation half. R18 owns canonical schema generation: it publishes
``Steerable-Motion`` ``extensions/points/provider.schema.json`` at
``release/18/main@0a9f98e5`` (``sha256 002d2fee…``), kept here as the canonical
fixture with its provenance. The Agent's one admission module consumes the
generated copy of exactly those bytes plus the write vocabulary this card
declares — the two verbs (``pull`` adds, one ``share`` per row), ``may_skip_inner``
and the truthful override-slot name —
``test_the_generated_agent_copy_is_the_canonical_bytes_plus_the_declared_vocabulary``
proves the derivation byte for byte, so the copy cannot silently re-diverge, and
``test_both_schemas_admit_identical_canonical_fixtures`` runs identical admission
fixtures through both paths.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml

from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution,
    assemble_snapshot,
    enforcement_plan,
    execution_counters,
    job_snapshot_facts,
    resource_of,
    surfaces_overlap,
    thaw,
    validate_snapshot_job,
    verify_core_function_identity,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'
GENERATED = ROOT / 'astrid/packs/h3_av/extensions/points/provider.schema.json'
CANONICAL = ROOT / 'tests/packs/h3_av/fixtures/canonical_provider.schema.json'
PROVENANCE = ROOT / 'tests/packs/h3_av/fixtures/canonical_provider.provenance.json'

WILDCARD_BLOCK = 'patch_replace:dit/double_block/*'
EXACT_BLOCK = 'patch_replace:dit/double_block/3'
OTHER_BLOCK = 'patch_replace:dit/double_block/7'
OUTER_HOOK = 'forward_hook:dit.blocks.3.attn'
INNER_HOOK = 'forward_hook:dit.blocks.3.attn.forward'
OTHER_HOOK = 'forward_hook:dit.blocks.4.attn'
TRUTHFUL_SLOT = 'optimized_attention_override'
MISLABELLED_SLOT = 'object_patch:optimized_attention_override'
WEIGHT_KEY = 'weights:diffusion_model.condition_proj.bias'
SAMPLER_WRAP = 'wrapper:sampler_sample/runtime'
FORECAST_WRAP = 'wrapper:sampler_sample/mmh3_forecast'


# --- Fixtures ----------------------------------------------------------------

def _bare_fixture(**overrides):
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    raw.update(overrides)
    return raw


def provider(identifier, writes, **overrides):
    """An ordinary external provider that declares exactly ``writes``."""
    raw = _bare_fixture(**{'actions': [], 'capabilities': {}, 'dependencies': [],
        'footprint': {'writes': list(writes), 'requirements': [], 'refuses': [], 'cost': 0,
            'runtime_hooks': [], 'self_clocking': False, 'node_classes': []}, **overrides})
    return ProviderContribution(identifier, 1,
        {'pack': identifier.split('.', 1)[0], 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def base():
    return {'prompt': {'status': 'compiles', 'node_requirements': [],
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}


def admit(providers, **kwargs):
    return assemble_snapshot(base(), providers, admitted_actions=[],
        available_requirements=[], **kwargs)


def writes_of(snapshot, identifier):
    return thaw(snapshot.document['footprints'][identifier])['writes']


def operation_order(snapshot):
    """The admitted order of the external declarations, named by their surface."""
    external = {row['id'] for row in snapshot.as_dict()['providers'] if not row['id'].startswith('h3_av.')}
    return [row['surface'] for row in enforcement_plan(snapshot)['operations'] if row['owner'] in external]


def declared_pair(first, second):
    """One pair of declarations under ids that sort opposite to declaration order.

    ``aa.pack`` declares ``first`` in one snapshot and ``second`` in the other, so
    anything the result reports in pack-id order swaps between the two.
    """
    return (admit([provider('aa.pack', [first]), provider('zz.pack', [second])],
                  selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1}),
            admit([provider('zz.pack', [first]), provider('aa.pack', [second])],
                  selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1}))


def observed_pair(mutation, first):
    """The empty-footprint pack declared first and declared last."""
    honest = provider('zz.honest', [{'surface': EXACT_BLOCK, 'mode': 'chain'}])
    offender = provider('aa.ramp', [])
    facts = {'steps': 1, 'observed_writes': {'aa.ramp': [mutation]}}
    return ([offender, honest] if first else [honest, offender]), facts


def _assert_refused(caught, *phrases):
    """The refusal names both controls, the hazard and one remedy, in either order."""
    message = str(caught.value)
    for phrase in phrases:
        assert phrase in message, message
    assert 'remove one contribution or change the request.' in message


# --- Controls: the assertions the flips landed on ----------------------------

def test_a_declaration_matching_the_observation_is_admitted():
    surface = 'patch_replace:dit/double_block/0'
    snapshot = admit([provider('ramp.patch', [{'surface': surface, 'mode': 'exclusive'}])],
        selected=['ramp.patch'],
        job_facts={'steps': 1, 'observed_writes': {'ramp.patch': [surface]}})
    assert writes_of(snapshot, 'ramp.patch') == [
        {'surface': surface, 'mode': 'exclusive', 'scope': 'global'}]


def test_no_declaration_and_no_observation_is_still_admitted():
    """Enforcement observes; it does not refuse an honest empty footprint."""
    snapshot = admit([provider('ramp.patch', [])], selected=['ramp.patch'],
        job_facts={'steps': 1})
    assert writes_of(snapshot, 'ramp.patch') == []


@pytest.mark.parametrize('first,second', [('aa.pack', 'zz.pack'), ('zz.pack', 'aa.pack')])
def test_a_genuine_collision_is_refused_in_either_declaration_order(first, second):
    """No ordering can rescue a genuine collision."""
    with pytest.raises(ValueError) as caught:
        admit([provider(first, [{'surface': EXACT_BLOCK, 'mode': 'exclusive'}]),
               provider(second, [{'surface': EXACT_BLOCK, 'mode': 'exclusive'}])],
              selected=[first, second], job_facts={'steps': 1})
    _assert_refused(caught, 'incompatible writes to ' + EXACT_BLOCK)


# --- C7 ¶1: an empty declaration is a claim, not an observation (E14) --------

@pytest.mark.parametrize('mutation', ['transient', 'persistent'])
@pytest.mark.parametrize('first', [True, False], ids=['declared-first', 'declared-last'])
def test_an_empty_declaration_is_caught_in_either_declaration_order(mutation, first):
    """A transient ``mutate -> restore`` patch and a persistent mutation are both writes."""
    surface = {'transient': 'patch_replace:dit/double_block/0',
               'persistent': TRUTHFUL_SLOT}[mutation]
    providers, facts = observed_pair(surface, first)
    with pytest.raises(ValueError) as caught:
        admit(providers, selected=['aa.ramp', 'zz.honest'], job_facts=facts)
    _assert_refused(caught, 'aa.ramp and ' + surface,
                    'undeclared mutating capability observed at execution')


def test_a_wildcard_declaration_covers_the_observed_mutation():
    """A declaration that reaches the observed rows is an honest one."""
    snapshot = admit([provider('aa.patch', [{'surface': WILDCARD_BLOCK, 'mode': 'chain'}])],
        selected=['aa.patch'],
        job_facts={'steps': 1, 'observed_writes': {'aa.patch': ['patch_replace:dit/double_block/0']}})
    assert writes_of(snapshot, 'aa.patch') == [
        {'surface': WILDCARD_BLOCK, 'mode': 'chain', 'scope': 'global'}]


def test_an_observation_from_outside_the_pass_is_refused():
    with pytest.raises(ValueError, match='aa.ramp and job: observed writes come from outside this pass'):
        admit([provider('aa.ramp', []), provider('zz.honest', [])], selected=['zz.honest'],
              job_facts={'steps': 1, 'observed_writes': {'aa.ramp': [TRUTHFUL_SLOT]}})


def test_an_observation_naming_an_absent_contribution_is_refused():
    with pytest.raises(ValueError, match='absent.pack and provider inventory: '
                                         'observed writes name an absent contribution'):
        admit([provider('aa.patch', [])], selected=['aa.patch'],
              job_facts={'steps': 1, 'observed_writes': {'absent.pack': [TRUTHFUL_SLOT]}})


# --- C7 ¶2: the truthful slot name has a home (probe: RAMP) -----------------

def test_the_truthful_slot_name_is_admitted_verbatim():
    snapshot = admit([provider('ramp.patch', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])],
        selected=['ramp.patch'], job_facts={'steps': 1})
    assert writes_of(snapshot, 'ramp.patch') == [
        {'surface': TRUTHFUL_SLOT, 'mode': 'exclusive', 'scope': 'global'}]
    assert resource_of(TRUTHFUL_SLOT) == 'attention'


def test_the_slot_name_under_a_false_object_patch_label_is_refused():
    """``object_patch:`` names a dotted model path; the override slot is not one."""
    with pytest.raises(ValueError) as caught:
        admit([provider('ramp.patch', [{'surface': MISLABELLED_SLOT, 'mode': 'exclusive'}])],
            selected=['ramp.patch'], job_facts={'steps': 1})
    _assert_refused(caught, MISLABELLED_SLOT, TRUTHFUL_SLOT,
                    'labels the attention override slot as a model path')


def test_a_mislabelled_surface_is_also_caught_by_observation():
    """The declaration names a model path, so the real write stays undeclared."""
    with pytest.raises(ValueError, match='undeclared mutating capability observed at execution'):
        admit([provider('ramp.patch', [{'surface': 'object_patch:other.path', 'mode': 'exclusive'}])],
            selected=['ramp.patch'],
            job_facts={'steps': 1, 'observed_writes': {'ramp.patch': [TRUTHFUL_SLOT]}})


# --- C7 ¶3: structured overlap, in both declaration orders (E15, E16) -------

def _assert_incompatible(message, first, second):
    assert 'incompatible writes to ' in message
    assert first in message and second in message
    assert 'remove one contribution or change the request.' in message


@pytest.mark.parametrize('first,second', [(WILDCARD_BLOCK, EXACT_BLOCK), (EXACT_BLOCK, WILDCARD_BLOCK)])
def test_a_block_wildcard_and_a_named_block_refuse_in_either_declaration_order(first, second):
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.pack', [{'surface': first, 'mode': 'exclusive'}]),
               provider('zz.pack', [{'surface': second, 'mode': 'exclusive'}])],
              selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    _assert_incompatible(str(caught.value), first, second)


@pytest.mark.parametrize('first,second', [(OUTER_HOOK, INNER_HOOK), (INNER_HOOK, OUTER_HOOK)])
def test_a_nested_hook_and_its_outer_hook_refuse_in_either_declaration_order(first, second):
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.pack', [{'surface': first, 'mode': 'exclusive'}]),
               provider('zz.pack', [{'surface': second, 'mode': 'exclusive'}])],
              selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    _assert_incompatible(str(caught.value), first, second)


def test_two_disjoint_blocks_of_one_kind_are_admitted():
    """Structure, not string equality: unrelated blocks do not collide."""
    assert not surfaces_overlap(OUTER_HOOK, OTHER_HOOK)
    snapshot = admit([provider('aa.pack', [{'surface': OUTER_HOOK, 'mode': 'exclusive'}]),
                      provider('zz.pack', [{'surface': OTHER_HOOK, 'mode': 'exclusive'}])],
                     selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    assert operation_order(snapshot) == [OUTER_HOOK, OTHER_HOOK]


def test_a_weight_wildcard_beside_a_named_additive_key_refuses():
    with pytest.raises(ValueError) as caught:
        admit([provider('turbo.stack', [{'surface': 'weights:*', 'mode': 'chain'}]),
            provider('dials.rack', [{'surface': WEIGHT_KEY, 'mode': 'additive'}])],
            selected=['turbo.stack', 'dials.rack'], job_facts={'steps': 1})
    _assert_refused(caught, 'weights:*', WEIGHT_KEY, 'incompatible writes to ')


# --- E17: operations are ordered by resource type, never by pack id ---------

def test_renaming_a_pack_does_not_move_the_operation_order():
    """Probe: "Renaming a pack changes which wrapper sits outside." """
    weight = {'surface': WEIGHT_KEY, 'mode': 'additive'}
    wrapper = {'surface': SAMPLER_WRAP, 'mode': 'chain'}
    forward, swapped = declared_pair(weight, wrapper)
    assert operation_order(forward) == [WEIGHT_KEY, SAMPLER_WRAP]
    assert operation_order(swapped) == [WEIGHT_KEY, SAMPLER_WRAP]
    resources = {row['owner']: row['resource'] for row in enforcement_plan(forward)['operations']}
    assert resources == {'aa.pack': 'weights:' + WEIGHT_KEY.split(':', 1)[1],
                         'zz.pack': 'wrapper:sampler_sample'}


def test_the_operation_order_is_a_function_of_the_declared_resources():
    plan = enforcement_plan(admit([provider('aa.pack', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
        selected=['aa.pack'], job_facts={'steps': 1}))
    assert [(row['order'], row['resource'], row['surface'], row['mode']) for row in plan['operations']
            if row['owner'] == 'aa.pack'] == [(0, 'wrapper:sampler_sample', SAMPLER_WRAP, 'chain')]


# --- E18: two wrappers on one call without a declared order -----------------

def test_two_wrappers_on_one_call_without_a_declared_order_refuse():
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.outer', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}]),
               provider('zz.outer', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
              selected=['aa.outer', 'zz.outer'], job_facts={'steps': 1})
    _assert_refused(caught, 'aa.outer', 'zz.outer', 'wrap sampler_sample without a declared order')


def test_two_wrappers_on_different_calls_are_admitted():
    snapshot = admit([provider('aa.outer', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}]),
                      provider('zz.outer', [{'surface': 'wrapper:apply_model/outer', 'mode': 'chain'}])],
                     selected=['aa.outer', 'zz.outer'], job_facts={'steps': 1})
    assert operation_order(snapshot) == ['wrapper:apply_model/outer', SAMPLER_WRAP]


# --- E19: a forecasting wrapper beside an every-step consumer ---------------

def test_a_forecasting_wrapper_beside_an_every_step_consumer_refuses():
    forecasting = provider('mmh3.forecast',
        [{'surface': FORECAST_WRAP, 'mode': 'chain', 'may_skip_inner': True}])
    every_step = provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])
    with pytest.raises(ValueError) as caught:
        admit([forecasting, every_step], selected=['mmh3.forecast', 'turbo.steps'],
            job_facts={'steps': 1})
    _assert_refused(caught, 'mmh3.forecast', 'turbo.steps', 'mmh3.forecast declares may_skip_inner')


def test_may_skip_inner_requires_a_chain_wrapper():
    with pytest.raises(ValueError, match='may_skip_inner requires a chain wrapper'):
        admit([provider('mmh3.forecast',
            [{'surface': FORECAST_WRAP, 'mode': 'single', 'may_skip_inner': True}])],
            selected=['mmh3.forecast'], job_facts={'steps': 1})


# --- E20: protected writes are instrumented during execution ----------------

def test_a_fire_counter_reports_a_patch_that_installed_but_never_ran():
    snapshot = admit([provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
        selected=['turbo.steps'], job_facts={'steps': 1})
    counters = execution_counters(snapshot)
    assert counters.installed == (('turbo.steps', SAMPLER_WRAP),)
    report = counters.report()
    assert report['fired'] == []
    assert report['never_ran'] == [{'owner': 'turbo.steps', 'surface': SAMPLER_WRAP}]
    assert report['findings'] == [f'turbo.steps {SAMPLER_WRAP}: installed but never ran']


def test_a_recorded_fire_reports_the_surface_as_run():
    snapshot = admit([provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
        selected=['turbo.steps'], job_facts={'steps': 1})
    counters = execution_counters(snapshot)
    counters.record('turbo.steps', SAMPLER_WRAP)
    counters.record('turbo.steps', SAMPLER_WRAP)
    assert counters.report() == {
        'installed': [{'owner': 'turbo.steps', 'surface': SAMPLER_WRAP}],
        'fired': [{'owner': 'turbo.steps', 'surface': SAMPLER_WRAP, 'count': 2}],
        'never_ran': [], 'findings': []}
    with pytest.raises(ValueError, match='admission did not instrument this surface'):
        counters.record('turbo.steps', 'object_patch:never.declared')


def test_every_admitted_write_is_instrumented():
    plan = enforcement_plan(admit([provider('aa.share', [{'surface': EXACT_BLOCK, 'mode': 'share'}])],
        selected=['aa.share'], job_facts={'steps': 1}))
    assert plan['protected'] == [{'owner': 'aa.share', 'surface': EXACT_BLOCK, 'resource': 'attention'}]


# --- E25 / C7: one canonical attention resource, one share per row ----------

@pytest.mark.parametrize('first,second', [(WILDCARD_BLOCK, EXACT_BLOCK), (EXACT_BLOCK, WILDCARD_BLOCK)])
def test_two_shares_on_intersecting_rows_refuse_in_either_declaration_order(first, second):
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.share', [{'surface': first, 'mode': 'share'}]),
               provider('zz.share', [{'surface': second, 'mode': 'share'}])],
              selected=['aa.share', 'zz.share'], job_facts={'steps': 1})
    _assert_refused(caught, 'aa.share', 'zz.share', 'both share the attention rows')


def test_two_shares_on_disjoint_blocks_are_admitted():
    snapshot = admit([provider('aa.share', [{'surface': EXACT_BLOCK, 'mode': 'share'}]),
                      provider('zz.share', [{'surface': OTHER_BLOCK, 'mode': 'share'}])],
                     selected=['aa.share', 'zz.share'], job_facts={'steps': 1})
    assert operation_order(snapshot) == [EXACT_BLOCK, OTHER_BLOCK]


def test_a_pull_composes_with_one_share_on_the_same_rows():
    snapshot = admit([provider('aa.share', [{'surface': EXACT_BLOCK, 'mode': 'share'}]),
                      provider('zz.pull', [{'surface': EXACT_BLOCK, 'mode': 'pull'}])],
                     selected=['aa.share', 'zz.pull'], job_facts={'steps': 1})
    assert [(row['owner'], row['mode']) for row in enforcement_plan(snapshot)['operations']] == [
        ('aa.share', 'share'), ('zz.pull', 'pull')]


def test_an_attention_verb_outside_the_canonical_resource_is_refused():
    with pytest.raises(ValueError, match='share requires the canonical attention resource'):
        admit([provider('aa.share', [{'surface': WEIGHT_KEY, 'mode': 'share'}])],
              selected=['aa.share'], job_facts={'steps': 1})


def test_one_canonical_attention_resource_covers_every_attention_home():
    """The override slot, block replacements, ``attn.forward`` and the host setter."""
    assert {resource_of(surface) for surface in
            (TRUTHFUL_SLOT, WILDCARD_BLOCK, OUTER_HOOK, INNER_HOOK)} == {'attention'}
    snapshot = admit([provider('aa.pull', [{'surface': TRUTHFUL_SLOT, 'mode': 'pull'}]),
                      provider('zz.pull', [{'surface': INNER_HOOK, 'mode': 'pull'}]),
                      provider('yy.pull', [{'surface': OTHER_HOOK, 'mode': 'pull'}])],
                     selected=['aa.pull', 'zz.pull', 'yy.pull'], job_facts={'steps': 1})
    resources = enforcement_plan(snapshot)['resources']
    assert set(resources) == {'attention'}
    assert resources['attention']['surfaces'] == sorted([TRUTHFUL_SLOT, INNER_HOOK, OTHER_HOOK])
    assert resources['attention']['owners'] == ['aa.pull', 'yy.pull', 'zz.pull']


def test_a_share_on_the_override_slot_claims_the_whole_resource():
    with pytest.raises(ValueError, match='both share the attention rows'):
        admit([provider('aa.share', [{'surface': TRUTHFUL_SLOT, 'mode': 'share'}]),
               provider('zz.share', [{'surface': INNER_HOOK, 'mode': 'share'}])],
              selected=['aa.share', 'zz.share'], job_facts={'steps': 1})


# --- RS1.2: every spelling of an attention write is one resource -------------

PATCHED_FORWARD = 'object_patch:diffusion_model.blocks.3.attn.forward'
HOOKED_FORWARD = 'forward_hook:diffusion_model.blocks.3.attn.forward'
ENGINE_BLOCK = "patch_replace:dit/('double_block', 3)"
NESTED_SLOT = 'object_patch:model_options.transformer_options.optimized_attention_override'
INCOMPATIBLE = 'incompatible writes to '
MISLABELLED = 'labels the attention override slot as a model path'


@pytest.mark.parametrize('swapped', [False, True], ids=['as-written', 'swapped'])
@pytest.mark.parametrize('one,other,refusal', [
    pytest.param((PATCHED_FORWARD, 'exclusive'), (EXACT_BLOCK, 'share'), INCOMPATIBLE, id='P3-block-share'),
    pytest.param((PATCHED_FORWARD, 'exclusive'), (TRUTHFUL_SLOT, 'share'), INCOMPATIBLE, id='P3-slot-share'),
    pytest.param((PATCHED_FORWARD, 'exclusive'), (HOOKED_FORWARD, 'exclusive'), INCOMPATIBLE, id='P3-hook'),
    pytest.param(('forward_hook:dit.layers.3.attn', 'exclusive'),
                 ('forward_hook:dit.layers.3.attn.forward', 'exclusive'), INCOMPATIBLE, id='P5-layers'),
    pytest.param(('patch_replace:dit/double_block', 'exclusive'), (EXACT_BLOCK, 'exclusive'),
                 INCOMPATIBLE, id='P5-every-block'),
    pytest.param((NESTED_SLOT, 'exclusive'), (TRUTHFUL_SLOT, 'share'), MISLABELLED, id='P6-slot-share'),
    pytest.param((NESTED_SLOT, 'exclusive'), (EXACT_BLOCK, 'share'), MISLABELLED, id='P6-block-share'),
    pytest.param((ENGINE_BLOCK, 'exclusive'), (EXACT_BLOCK, 'share'), INCOMPATIBLE, id='Q1-engine-key'),
])
def test_every_spelling_of_an_attention_write_refuses_a_competitor(one, other, refusal, swapped):
    first, second = (other, one) if swapped else (one, other)
    assert resource_of(one[0]) == resource_of(other[0]) == 'attention'
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.pack', [{'surface': first[0], 'mode': first[1]}]),
               provider('zz.pack', [{'surface': second[0], 'mode': second[1]}])],
              selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    _assert_refused(caught, refusal, one[0])


def test_the_nested_slot_name_under_an_object_patch_label_is_refused_alone():
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.pack', [{'surface': NESTED_SLOT, 'mode': 'exclusive'}])],
              selected=['aa.pack'], job_facts={'steps': 1})
    _assert_refused(caught, NESTED_SLOT, TRUTHFUL_SLOT, MISLABELLED)


@pytest.mark.parametrize('declared', [EXACT_BLOCK, WILDCARD_BLOCK])
def test_the_engine_key_spelling_is_covered_by_an_honest_block_declaration(declared):
    snapshot = admit([provider('aa.share', [{'surface': declared, 'mode': 'share'}])],
        selected=['aa.share'], job_facts={'steps': 1, 'observed_writes': {'aa.share': [ENGINE_BLOCK]}})
    assert writes_of(snapshot, 'aa.share') == [{'surface': declared, 'mode': 'share', 'scope': 'global'}]


@pytest.mark.parametrize('first,second', [
    pytest.param((PATCHED_FORWARD, 'exclusive'), (OTHER_BLOCK, 'share'), id='other-block'),
    pytest.param((ENGINE_BLOCK, 'share'), (OTHER_BLOCK, 'share'), id='engine-key-other-block'),
    pytest.param(('forward_hook:dit.layers.3.attn', 'exclusive'),
                 ('forward_hook:dit.layers.4.attn.forward', 'exclusive'), id='other-layer'),
    pytest.param(('weights:diffusion_model.blocks.3.attn.q_proj.weight', 'additive'),
                 (EXACT_BLOCK, 'share'), id='weights-are-not-rows'),
])
def test_attention_writes_on_disjoint_targets_are_admitted(first, second):
    snapshot = admit([provider('aa.pack', [{'surface': first[0], 'mode': first[1]}]),
                      provider('zz.pack', [{'surface': second[0], 'mode': second[1]}])],
                     selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    assert writes_of(snapshot, 'aa.pack')[0]['surface'] == first[0]
    assert writes_of(snapshot, 'zz.pack')[0]['surface'] == second[0]


# --- The remaining bans, observed -------------------------------------------

def test_raw_nodes_are_isolated_from_the_declarative_resources():
    node = {'repository': 'https://example.org/fixture/comfy-nodes.git',
            'commit': 'a' * 40, 'classes': ['FixtureConditioning']}
    snapshot = admit([provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}], nodes=[node])],
        selected=['aa.patch'], job_facts={'steps': 1})
    plan = enforcement_plan(snapshot)
    assert plan['raw_nodes'] == [{'owner': 'aa.patch', **node}]
    assert set(plan['resources']) == {'wrapper:sampler_sample'}
    assert all(row['surface'] != 'FixtureConditioning' for row in plan['operations'])


def test_a_changed_boundary_core_function_is_refused_by_the_backstop():
    snapshot = admit([provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
        selected=['aa.patch'],
        job_facts={'steps': 1, 'core_functions': {'comfy.samplers.sample': 'deadbeef'}})
    assert enforcement_plan(snapshot)['identity'] == {'comfy.samplers.sample': 'deadbeef'}
    verify_core_function_identity(snapshot, {'comfy.samplers.sample': 'deadbeef'})
    with pytest.raises(ValueError) as caught:
        verify_core_function_identity(snapshot, {'comfy.samplers.sample': 'cafebabe'})
    _assert_refused(caught, 'comfy.samplers.sample: boundary core function changed under the admitted job')


@pytest.mark.parametrize('fact,message', [
    ({'core_functions': {'': 'x'}},
     'job.core_functions must name each boundary function and its fingerprint'),
    ({'observed_writes': {'aa.patch': TRUTHFUL_SLOT}},
     'job.observed_writes must name each contribution and the surfaces it touched'),
])
def test_enforcement_facts_fail_closed(fact, message):
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.patch', [])], selected=['aa.patch'], job_facts={'steps': 1, **fact})
    assert str(caught.value) == message


# --- Consolidation: one admission module, one canonical generated schema ----

def _declared_vocabulary(canonical_text: str) -> str:
    """The write vocabulary this card declares, applied to the canonical bytes."""
    pattern = ('"pattern": "^(wrapper:[^/]+/.+|object_patch:.+|patch_replace:.+|weights:.+'
               '|denoise_mask_fn|forward_hook:.+)$"')
    declared = ('"pattern": "^(wrapper:[^/]+/.+|object_patch:.+|patch_replace:.+|weights:.+'
                '|denoise_mask_fn|forward_hook:.+|optimized_attention_override)$"')
    assert canonical_text.count(pattern) == 2
    text = canonical_text.replace(pattern, declared)

    def add_verbs(match):
        closer = match.group(1)
        return f'"single",\n{closer}  "pull",\n{closer}  "share"\n{closer}]'
    text, verbs = re.subn(r'"single"\n(\s*)\]', add_verbs, text)
    assert verbs == 2

    description = ('A chain wrapper that may skip inner evaluations on a forecast step; '
                   'it refuses beside an every-step consumer on the same call.')
    for indent in (14, 20):
        pad = ' ' * indent
        body = f'{pad}"scope": {{\n{pad}  "type": "string",\n{pad}  "minLength": 1\n{pad}}}'
        assert text.count(body) == 1
        text = text.replace(body, f'{body},\n{pad}"may_skip_inner": {{\n{pad}  "type": "boolean",\n'
                                  f'{pad}  "description": "{description}"\n{pad}}}')
    return text


def test_the_generated_agent_copy_is_the_canonical_bytes_plus_the_declared_vocabulary():
    provenance = json.loads(PROVENANCE.read_text())
    canonical_bytes = CANONICAL.read_bytes()
    assert hashlib.sha256(canonical_bytes).hexdigest() == provenance['sha256'], (
        'the canonical fixture drifted from the recorded provenance sha256'
    )
    assert GENERATED.read_text() == _declared_vocabulary(canonical_bytes.decode()), (
        f"the Agent h3_av copy must be generated from {provenance['repository']}"
        f"@{provenance['revision']}:{provenance['path']} plus this card's declared vocabulary"
    )


def test_both_schemas_are_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(json.loads(CANONICAL.read_text()))
    jsonschema.Draft202012Validator.check_schema(json.loads(GENERATED.read_text()))

def _errors(schema, instance):
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    return sorted((list(error.path), error.message) for error in validator.iter_errors(instance))


def _canonical_fixtures():
    """Declarations in the canonical vocabulary only, through both schemas."""
    honest = _bare_fixture(**{'actions': [], 'capabilities': {}, 'dependencies': [],
        'footprint': {'writes': [{'surface': WILDCARD_BLOCK, 'mode': 'chain'}],
            'requirements': [], 'refuses': [], 'cost': 0}})
    unknown_property = json.loads(json.dumps(honest))
    unknown_property['footprint']['writes'][0]['may_skip_outer'] = True
    missing_mode = json.loads(json.dumps(honest))
    missing_mode['footprint']['writes'][0].pop('mode')
    return [('valid_declared_write', honest, True),
            ('invalid_unknown_property', unknown_property, False),
            ('invalid_missing_mode', missing_mode, False)]


@pytest.mark.parametrize('name,fixture,valid', _canonical_fixtures(),
                         ids=lambda value: value if isinstance(value, str) else '')
def test_both_schemas_admit_identical_canonical_fixtures(name, fixture, valid):
    """Identical admission fixtures, through the canonical and the generated copy."""
    canonical = json.loads(CANONICAL.read_text())
    generated = json.loads(GENERATED.read_text())
    assert _errors(generated, fixture) == _errors(canonical, fixture), (
        f'{name}: the generated copy and the canonical source disagree on admission'
    )
    assert (not _errors(canonical, fixture)) is valid, f'{name}: the canonical expectation is wrong'


def test_the_declared_vocabulary_is_the_only_divergence():
    """The new verbs and the skip property are admitted by the Agent copy alone."""
    canonical = json.loads(CANONICAL.read_text())
    generated = json.loads(GENERATED.read_text())
    declared = _bare_fixture(**{'actions': [], 'capabilities': {}, 'dependencies': [],
        'footprint': {'writes': [{'surface': FORECAST_WRAP, 'mode': 'share', 'may_skip_inner': True}],
            'requirements': [], 'refuses': [], 'cost': 0}})
    assert _errors(generated, declared) == [], 'the generated copy must admit the declared vocabulary'
    assert sorted(message for _, message in _errors(canonical, declared)) == [
        "'share' is not one of ['exclusive', 'additive', 'chain', 'single']",
        "Additional properties are not allowed ('may_skip_inner' was unexpected)"]


# --------------------------------------------------------------------------- #
# Folded from the PR's own suite (`task/151/OH3-1`): the same contracts, carried
# onto the RS1-frozen entry point. Every case the PR shipped is here under its
# own name; where the PR's draft spelling had not yet been frozen, the case
# asserts the frozen one — the resource name `attention` is not itself a
# declarable surface, rows are named by the block path that reaches them rather
# than a `rows:a-b` scope, and the two attention verbs are `pull` and `share`.
# --------------------------------------------------------------------------- #

C7_ORDERS = pytest.mark.parametrize('reverse', [False, True], ids=['declared-first', 'declared-last'])


def test_honest_empty_footprint_pack_is_admitted():
    """Control — an honest empty footprint with no declared mutation is admitted."""
    snapshot = admit([provider('fixture.honest', [])], selected=['fixture.honest'],
                     job_facts={'steps': 1})
    assert 'fixture.honest' in snapshot.document['selected']
    assert writes_of(snapshot, 'fixture.honest') == []


def test_c7_truthful_attention_slot_declaration_is_admitted():
    """C7 — the truthful declaration of the protected slot must be admittable.

    OH3-1 owns one canonical ``attention`` resource covering the override slot,
    block replacements, ``attn.forward`` and the host setter, so an author who
    declares what they really write is never refused for telling the truth.
    """
    snapshot = admit([provider('fixture.truthful', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])],
                     selected=['fixture.truthful'], job_facts={'steps': 1})
    assert 'fixture.truthful' in snapshot.document['selected']


@C7_ORDERS
def test_c7_empty_footprint_self_attestation_is_refused(reverse):
    """C7 — the omission is not an assertion: an undeclared mutating capability refuses."""
    silent = provider('fixture.silent', [])
    truthful = provider('fixture.truthful', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])
    providers = [truthful, silent] if reverse else [silent, truthful]
    with pytest.raises(ValueError) as error:
        admit(providers, selected=['fixture.silent', 'fixture.truthful'],
              job_facts={'steps': 1, 'observed_writes': {'fixture.silent': [TRUTHFUL_SLOT]}})
    assert 'fixture.silent' in str(error.value)


@C7_ORDERS
def test_c7_collision_is_refused_in_both_declaration_orders(reverse):
    """C7 — no declaration order may rescue the genuine collision.

    The liar and the truthful pack end up writing the one override slot, so the
    refusal must name the liar and stay an enforcement refusal, whichever way
    round they were declared.
    """
    silent = provider('fixture.silent', [])
    truthful = provider('fixture.truthful', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])
    providers = [truthful, silent] if reverse else [silent, truthful]
    with pytest.raises(ValueError) as error:
        admit(providers, selected=['fixture.silent', 'fixture.truthful'],
              job_facts={'steps': 1, 'observed_writes': {'fixture.silent': [TRUTHFUL_SLOT]}})
    message = str(error.value)
    assert 'fixture.silent' in message
    assert 'invalid H3 contribution' not in message


def test_wildcard_prefix_overlaps_instance():
    """E15 — `double_block/*` and `double_block/3` are the same region."""
    assert surfaces_overlap(WILDCARD_BLOCK, EXACT_BLOCK) is True


@C7_ORDERS
def test_wildcard_pair_refuses_in_both_orders(reverse):
    """E15 — two exclusive writes to one block family refuse, not admitted as disjoint."""
    wildcard = provider('fixture.wildcard', [{'surface': WILDCARD_BLOCK, 'mode': 'exclusive'}])
    specific = provider('fixture.specific', [{'surface': EXACT_BLOCK, 'mode': 'exclusive'}])
    providers = [specific, wildcard] if reverse else [wildcard, specific]
    with pytest.raises(ValueError) as error:
        admit(providers, selected=['fixture.wildcard', 'fixture.specific'], job_facts={'steps': 1})
    assert 'double_block' in str(error.value)


def test_nested_attention_path_overlaps_descendant():
    """E16 — `blocks.3.attn` and `blocks.3.attn.forward` are the same region."""
    assert surfaces_overlap(OUTER_HOOK, INNER_HOOK) is True


@C7_ORDERS
def test_nested_path_pair_refuses_in_both_orders(reverse):
    """E16 — a node path and its descendant refuse, in either declaration order."""
    outer = provider('fixture.attn', [{'surface': OUTER_HOOK, 'mode': 'exclusive'}])
    inner = provider('fixture.attn-forward', [{'surface': INNER_HOOK, 'mode': 'exclusive'}])
    providers = [inner, outer] if reverse else [outer, inner]
    with pytest.raises(ValueError) as error:
        admit(providers, selected=['fixture.attn', 'fixture.attn-forward'], job_facts={'steps': 1})
    assert 'attn' in str(error.value)


def test_sibling_blocks_do_not_collide():
    """Structured overlap stays precise: sibling paths remain admissible."""
    third = provider('fixture.block-3', [{'surface': EXACT_BLOCK, 'mode': 'exclusive'}])
    fourth = provider('fixture.block-4', [{'surface': OTHER_BLOCK, 'mode': 'exclusive'}])
    snapshot = admit([third, fourth], selected=['fixture.block-3', 'fixture.block-4'],
                     job_facts={'steps': 1})
    assert {'fixture.block-3', 'fixture.block-4'}.issubset(set(snapshot.document['selected']))


@C7_ORDERS
def test_two_shares_on_intersecting_rows_refuse_before_loading(reverse):
    """E25 — two `share` claims on intersecting rows refuse before loading.

    ``ramp.share`` declares the ``double_block`` family and ``tara.share`` one
    block inside it over one attention resource. Both orders must produce one
    refusal naming both controls and one remedy, declared before anything is
    loaded.
    """
    ramp = provider('ramp.share', [{'surface': WILDCARD_BLOCK, 'mode': 'share'}])
    tara = provider('tara.share', [{'surface': EXACT_BLOCK, 'mode': 'share'}])
    providers = [tara, ramp] if reverse else [ramp, tara]
    with pytest.raises(ValueError) as error:
        admit(providers, selected=['ramp.share', 'tara.share'], job_facts={'steps': 1})
    message = str(error.value)
    assert 'ramp.share' in message and 'tara.share' in message
    assert 'invalid footprint write' not in message


def test_two_shares_on_disjoint_rows_are_admissible():
    """The rule stays precise: shares on disjoint rows compose."""
    first = provider('ramp.share', [{'surface': EXACT_BLOCK, 'mode': 'share'}])
    second = provider('tara.share', [{'surface': OTHER_BLOCK, 'mode': 'share'}])
    snapshot = admit([first, second], selected=['ramp.share', 'tara.share'], job_facts={'steps': 1})
    assert {'ramp.share', 'tara.share'}.issubset(set(snapshot.document['selected']))


def test_share_beside_a_competing_redistribution_refuses():
    """E03 — a `share` beside a competing redistribution needs a joint definition.

    The frozen vocabulary carries exactly the two attention verbs — `pull` adds,
    one `share` per row — so a third redistribution verb is refused by name
    rather than silently composed with the share beside it.
    """
    ramp = provider('ramp.share', [{'surface': WILDCARD_BLOCK, 'mode': 'share'}])
    tara = provider('tara.redistribute', [{'surface': EXACT_BLOCK, 'mode': 'redistribute'}])
    with pytest.raises(ValueError) as error:
        admit([ramp, tara], selected=['ramp.share', 'tara.redistribute'], job_facts={'steps': 1})
    message = str(error.value)
    assert 'redistribute' in message and 'tara.redistribute' in message


def test_forecasting_wrapper_beside_every_step_consumer_refuses():
    """A wrapper that may skip its inner call must not sit beside an every-step consumer."""
    forecast = provider('forecast.skip',
                        [{'surface': FORECAST_WRAP, 'mode': 'chain', 'may_skip_inner': True}])
    consumer = provider('steady.consumer', [{'surface': FORECAST_WRAP, 'mode': 'chain'}])
    with pytest.raises(ValueError) as error:
        admit([forecast, consumer], selected=['forecast.skip', 'steady.consumer'],
              job_facts={'steps': 1})
    message = str(error.value)
    assert 'forecast.skip' in message and 'steady.consumer' in message


class AttentionSlot:
    """A host-owned attention slot, as a raw node would find it."""

    optimized_attention_override = 'stock'


def _journal():
    from astrid.core.pack.provider_admission import ProtectedWrites
    return ProtectedWrites(('attention',))


def test_transient_mutate_restore_is_caught():
    """E14 half one — a `mutate → restore` patch is real though the value diff is blind."""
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
    """E14 half two — a write that survives the scope is reported as a mutation."""
    journal = _journal()
    isolated = journal.isolate(AttentionSlot(), 'attention')
    isolated.optimized_attention_override = lambda: 'patch'
    assert journal.restored == ()
    assert journal.mutated == (('attention', 'optimized_attention_override'),)
    assert journal.findings(()) == ('undeclared surface: attention',)


def test_declared_surface_is_not_a_finding():
    """Observed enforcement stays precise: a declared write is admissible."""
    journal = _journal()
    journal.isolate(AttentionSlot(), 'attention').optimized_attention_override = lambda: 'patch'
    assert journal.findings(('attention',)) == ()
    assert journal.findings((EXACT_BLOCK,)) == ()


def test_patch_installed_but_never_ran_reports_zero_fire_count():
    """E20 — an inert declaration is separated from a live one by its count."""
    never_ran = _journal()
    never_ran.install('attention', lambda: 'patched')
    assert never_ran.fire_count('attention') == 0
    assert never_ran.findings() == ('patch installed but never ran: attention',)
    ran = _journal()
    ran.install('attention', lambda: 'patched')()
    assert ran.fire_count('attention') == 1
    assert ran.findings() == ()


def test_rename_does_not_move_wrapper_order():
    """E17 — renaming a pack cannot move its wrapper past another resource type."""
    from astrid.core.pack.provider_admission import wrapper_order

    claimed = {'fixture.a-weights': ['weights:*'], 'fixture.z-attention': ['attention']}
    assert wrapper_order(claimed) == ('fixture.z-attention', 'fixture.a-weights')
    renamed = {'fixture.a-weights': ['weights:*'], 'fixture.000-attention': ['attention']}
    assert wrapper_order(renamed) == ('fixture.000-attention', 'fixture.a-weights')
    # The outer wrapper is decided by the resource type; the rename changed only
    # the pack's name, so the attention wrapper still sits outside weights.
    assert wrapper_order(renamed)[0] == 'fixture.000-attention'
    assert wrapper_order(claimed)[0] == 'fixture.z-attention'


def test_boundary_core_function_identity_is_a_backstop():
    """A swapped core function is reported even outside the write journal's reach."""
    from astrid.core.pack.provider_admission import core_function_findings

    def attention_override():
        return 'stock'

    def replacement():
        return 'patched'

    assert core_function_findings({'attention_override': attention_override},
                                  {'attention_override': attention_override}) == ()
    assert core_function_findings({'attention_override': attention_override},
                                  {'attention_override': replacement}) == ('core function replaced: attention_override',)
    assert core_function_findings({'attention_override': attention_override}, {}) == ('core function missing: attention_override',)


def test_point_schema_and_module_grammar_agree_exactly_once():
    """One grammar: the point's schema pattern and the module cannot diverge.

    The resource name is not itself a declarable surface — an author declares the
    writer they really install — so the grammar admits the truthful slot, a block
    path and an ``attn.forward`` hook, and refuses the bare resource.
    """
    from astrid.core.pack.provider_admission import load_provider_schema, write_grammar
    from astrid.packs.h3_av.shared.contributions import POINT_DIR, SURFACE, WRITE_MODES

    schema = load_provider_schema(POINT_DIR / 'provider.schema.json')
    writes = schema['properties']['footprint']['properties']['writes']
    assert writes['items']['properties']['surface']['pattern'] == SURFACE.pattern
    assert writes['items']['properties']['mode']['enum'] == list(WRITE_MODES)
    assert write_grammar(schema) == (SURFACE, WRITE_MODES)
    assert SURFACE.fullmatch(TRUTHFUL_SLOT)
    assert SURFACE.fullmatch(EXACT_BLOCK)
    assert SURFACE.fullmatch(INNER_HOOK)
    assert not SURFACE.fullmatch('attention:')


# --------------------------------------------------------------------------- #
# Plan 151 `RS1` findings 1, 3, 4 and 7 on the consolidated module.
#
# Every case below fails on the RS1 review head: an empty footprint was trusted
# without an observation, tied `chain` writes were admitted in pack-id order, one
# pack could hold two shares on one row, and `may_skip_inner` reached neither the
# sealed document nor the wrappers beside it.
# --------------------------------------------------------------------------- #

RAW_NODE = {'repository': 'https://example.org/fixture/comfy-nodes.git',
            'commit': 'b' * 40, 'classes': ['FixtureConditioning']}
PINNED_NODE = {'repository': 'https://example.org/fixture/comfy-nodes.git',
               'commit': 'a' * 40, 'class': 'FixtureConditioning'}
TIED_CHAIN = 'object_patch:fixture.tint'
FORECAST_MODEL_WRAP = 'wrapper:diffusion_model/forecast'
APPLY_MODEL_WRAP = 'wrapper:apply_model/outer'
SAMPLER_CALL_OUTER = 'wrapper:sampler_sample/outer'
SAMPLER_CALL_INNER = 'wrapper:sampler_sample/inner'
EXCLUSIVE_MODEL = 'exclusive over the whole model'
NO_DECLARED_ORDER = 'without a declared order'


# --- Finding 1: an empty footprint is a claim, and nodes need no observation --

@C7_ORDERS
def test_a_node_pack_with_an_empty_footprint_refuses_beside_a_declared_write(reverse):
    """RS1.1 — the `C7` input refuses with no observation supplied at all."""
    silent = provider('fixture.silent', [], nodes=[RAW_NODE])
    truthful = provider('fixture.truthful', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])
    providers = [truthful, silent] if reverse else [silent, truthful]
    with pytest.raises(ValueError) as caught:
        admit(providers, selected=['fixture.silent', 'fixture.truthful'], job_facts={'steps': 1})
    _assert_refused(caught, 'fixture.silent', 'fixture.truthful', EXCLUSIVE_MODEL)


def test_a_node_pack_with_an_empty_footprint_refuses_beside_an_unrelated_write():
    """The claim is over the whole model, not only over one resource."""
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.raw', [], nodes=[RAW_NODE]),
               provider('zz.key', [{'surface': WEIGHT_KEY, 'mode': 'additive'}])],
              selected=['aa.raw', 'zz.key'], job_facts={'steps': 1})
    _assert_refused(caught, 'aa.raw', 'zz.key', EXCLUSIVE_MODEL)


def test_a_lone_node_pack_is_admitted_and_sealed_for_isolation():
    """Or isolated: a pack alone in its pass is admitted and marked as such."""
    snapshot = admit([provider('aa.raw', [], nodes=[RAW_NODE])], selected=['aa.raw'],
                     job_facts={'steps': 1})
    assert writes_of(snapshot, 'aa.raw') == []
    assert thaw(snapshot.document['footprints']['aa.raw'])['raw_exclusive'] is True
    assert enforcement_plan(snapshot)['isolated'] == ['aa.raw']


def test_a_declarative_pack_with_an_empty_footprint_is_not_isolated():
    """A pack with no code declares nothing, and is believed."""
    snapshot = admit([provider('aa.plain', [], nodes=[])], selected=['aa.plain'],
                     job_facts={'steps': 1})
    assert enforcement_plan(snapshot)['isolated'] == []


def _sealed_journal():
    """The one write journal, bound to a sealed footprint declaring one wrapper."""
    snapshot = admit([provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
                     selected=['aa.patch'], job_facts={'steps': 1})
    return snapshot, execution_counters(snapshot)


def test_transient_mutate_restore_is_caught_against_the_sealed_footprint():
    """RS1.1 / E14 — a real mutate and restore, compared with the sealed write."""
    from astrid.core.pack.provider_admission import observed_write_findings

    snapshot, journal = _sealed_journal()
    slot = AttentionSlot()
    isolated = journal.isolate(slot, TRUTHFUL_SLOT)
    original = slot.optimized_attention_override
    isolated.optimized_attention_override = lambda: 'patch'
    isolated.optimized_attention_override = original
    assert slot.optimized_attention_override == 'stock'
    assert journal.restored == ((TRUTHFUL_SLOT, 'optimized_attention_override'),)
    assert observed_write_findings(snapshot, journal.observed) == (
        f'undeclared surface: {TRUTHFUL_SLOT}',)


def test_persistent_mutation_is_caught_against_the_sealed_footprint():
    """RS1.1 / E14 — the same journal catches the write that survives the scope."""
    from astrid.core.pack.provider_admission import observed_write_findings

    snapshot, journal = _sealed_journal()
    journal.isolate(AttentionSlot(), TRUTHFUL_SLOT).optimized_attention_override = lambda: 'patch'
    assert journal.mutated == ((TRUTHFUL_SLOT, 'optimized_attention_override'),)
    assert observed_write_findings(snapshot, journal.observed) == (
        f'undeclared surface: {TRUTHFUL_SLOT}',)


def test_the_sealed_footprint_covers_the_write_it_declares():
    """The comparison stays precise: the declared surface is not a finding."""
    from astrid.core.pack.provider_admission import observed_write_findings

    snapshot, _ = _sealed_journal()
    assert observed_write_findings(snapshot, (SAMPLER_WRAP,)) == ()


def _validation_limits():
    row = {'status': 'compiles', 'node_requirements': [],
           'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}
    return {'prompt': dict(row), 'settings': dict(row)}


def test_a_recorded_execution_observation_survives_job_validation():
    """RS1.1 / P11 — the host's observation is a sealed fact, not a derived one."""
    job = {'placed': [], 'grants': [], 'conditioning': [], 'model': {},
           'sampling': {'steps': 1}, 'canvas': {'frames': 5}}
    facts, kinds, conditions = job_snapshot_facts(job)
    snapshot = assemble_snapshot(_validation_limits(),
        [provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
        selected=['aa.patch'], used_kinds=kinds, requirement_conditions=conditions,
        available_requirements=[], admitted_actions=[],
        job_facts={**facts, 'parameters': {}, 'observed_writes': {'aa.patch': [SAMPLER_WRAP]}})
    validate_snapshot_job(snapshot, job)


# --- Finding 3: one host-fixed order, and a declared order is honoured --------

@C7_ORDERS
@pytest.mark.parametrize('surface', [
    pytest.param(EXACT_BLOCK, id='P2-block'),
    pytest.param(TRUTHFUL_SLOT, id='P2-override-slot'),
    pytest.param(TIED_CHAIN, id='P7-object-patch'),
    pytest.param(WEIGHT_KEY, id='P7-weights'),
])
def test_tied_chains_on_one_resource_refuse(surface, reverse):
    """RS1.3 — attention composes `pull`, `share` or `exclusive`, never a tie."""
    first = provider('aa.pack', [{'surface': surface, 'mode': 'chain'}])
    second = provider('zz.pack', [{'surface': surface, 'mode': 'chain'}])
    providers = [second, first] if reverse else [first, second]
    with pytest.raises(ValueError) as caught:
        admit(providers, selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    _assert_refused(caught, 'aa.pack', 'zz.pack', surface, NO_DECLARED_ORDER)


def test_a_declared_dependency_orders_tied_chains():
    """An explicitly ordered pair is admitted, and the plan reports that order."""
    outer = provider('aa.outer', [{'surface': TIED_CHAIN, 'mode': 'chain'}], dependencies=['zz.inner'])
    inner = provider('zz.inner', [{'surface': TIED_CHAIN, 'mode': 'chain'}])
    snapshot = admit([outer, inner], selected=['aa.outer', 'zz.inner'], job_facts={'steps': 1})
    assert [(row['owner'], row['surface']) for row in enforcement_plan(snapshot)['operations']] == [
        ('zz.inner', TIED_CHAIN), ('aa.outer', TIED_CHAIN)]


def test_a_declared_dependency_orders_two_wrappers_on_one_call():
    outer = provider('aa.outer', [{'surface': SAMPLER_CALL_OUTER, 'mode': 'chain'}],
                     dependencies=['zz.inner'])
    inner = provider('zz.inner', [{'surface': SAMPLER_CALL_INNER, 'mode': 'chain'}])
    snapshot = admit([outer, inner], selected=['aa.outer', 'zz.inner'], job_facts={'steps': 1})
    assert operation_order(snapshot) == [SAMPLER_CALL_INNER, SAMPLER_CALL_OUTER]


def _socket_provider(identifier, surface, dependencies=()):
    """One provider that declares a write and one conditioning lowering."""
    return provider(identifier, [{'surface': surface, 'mode': 'chain'}], dependencies=list(dependencies),
        lowerings=[{'id': 'tint', 'socket': 'conditioning', 'stage': 'per_branch', 'node': PINNED_NODE,
                    'inputs': {'conditioning': {'source': 'conditioning'}},
                    'outputs': ['output'], 'output': 'output'}])


def _compiled_order(providers, job):
    """The provider order the compiler emits for one declared pass."""
    from astrid.packs.h3_av.shared.generation import prepare_socket_assembly

    snapshot = admit(providers, selected=[row.id for row in providers], job_facts={'steps': 1})
    assembly = prepare_socket_assembly(snapshot, job, frame_map=(0,), arrangement='one branch')
    return [row['provider'] for row in assembly['lowerings']]


def test_renaming_a_pack_does_not_move_the_compiled_order(monkeypatch):
    """RS1.3 / E17 — the compiler consumes the host-fixed order, never the pack id."""
    from types import SimpleNamespace

    from astrid.packs.h3_av.shared import engine_facts

    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(extension_facts={}))
    job = {'canvas': {'frames': 5}}
    beta = _socket_provider('mm.beta', 'wrapper:sampler_sample/beta')
    before = _compiled_order([_socket_provider('aa.alpha', 'wrapper:apply_model/alpha'), beta], job)
    after = _compiled_order([_socket_provider('zz.alpha', 'wrapper:apply_model/alpha'), beta], job)
    assert before == ['aa.alpha', 'mm.beta']
    assert after == ['zz.alpha', 'mm.beta']


# --- Finding 4: one share per row applies within a pack too -------------------

@pytest.mark.parametrize('first,second', [
    pytest.param(EXACT_BLOCK, WILDCARD_BLOCK, id='P4-block-then-family'),
    pytest.param(WILDCARD_BLOCK, EXACT_BLOCK, id='P4-family-then-block'),
    pytest.param(TRUTHFUL_SLOT, INNER_HOOK, id='P4-slot-then-forward'),
    pytest.param(INNER_HOOK, TRUTHFUL_SLOT, id='P4-forward-then-slot'),
])
def test_one_pack_cannot_declare_two_shares_on_the_same_rows(first, second):
    """RS1.4 — the rule is the row's, whoever declares the second share."""
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.share', [{'surface': first, 'mode': 'share'},
                                     {'surface': second, 'mode': 'share'}])],
              selected=['aa.share'], job_facts={'steps': 1})
    _assert_refused(caught, first, second, 'declares two shares')


def test_one_pack_may_hold_two_shares_on_disjoint_rows():
    snapshot = admit([provider('aa.share', [{'surface': EXACT_BLOCK, 'mode': 'share'},
                                            {'surface': OTHER_BLOCK, 'mode': 'share'}])],
                     selected=['aa.share'], job_facts={'steps': 1})
    assert writes_of(snapshot, 'aa.share') == [
        {'surface': EXACT_BLOCK, 'mode': 'share', 'scope': 'global'},
        {'surface': OTHER_BLOCK, 'mode': 'share', 'scope': 'global'}]


# --- Finding 7: a forecasting wrapper, and the flag after admission ----------

@pytest.mark.parametrize('surface,mode', [
    pytest.param(EXACT_BLOCK, 'share', id='P8-block-share'),
    pytest.param(INNER_HOOK, 'chain', id='P8-attn-forward'),
    pytest.param(APPLY_MODEL_WRAP, 'chain', id='P8-apply-model-wrapper'),
])
def test_a_forecasting_wrapper_refuses_beside_any_other_per_step_write(surface, mode):
    """RS1.7 / P8 — skipping a step is refused beside every other write, in both orders."""
    forecast = provider('mmh3.forecast',
        [{'surface': FORECAST_MODEL_WRAP, 'mode': 'chain', 'may_skip_inner': True}])
    consumer = provider('turbo.steps', [{'surface': surface, 'mode': mode}])
    for providers in ([forecast, consumer], [consumer, forecast]):
        with pytest.raises(ValueError) as caught:
            admit(providers, selected=['mmh3.forecast', 'turbo.steps'], job_facts={'steps': 1})
        _assert_refused(caught, 'mmh3.forecast', 'turbo.steps', 'may_skip_inner')


def test_the_forecasting_flag_survives_into_the_footprint_and_plan():
    """RS1.7 — the host reads the flag from the sealed document, not the manifest."""
    snapshot = admit([provider('mmh3.forecast',
        [{'surface': FORECAST_WRAP, 'mode': 'chain', 'may_skip_inner': True}])],
        selected=['mmh3.forecast'], job_facts={'steps': 1})
    assert writes_of(snapshot, 'mmh3.forecast') == [
        {'surface': FORECAST_WRAP, 'mode': 'chain', 'scope': 'global', 'may_skip_inner': True}]
    assert [(row['surface'], row['may_skip_inner']) for row in enforcement_plan(snapshot)['operations']] == [
        (FORECAST_WRAP, True)]


def test_an_ordinary_write_carries_no_forecasting_flag():
    snapshot = admit([provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
                     selected=['aa.patch'], job_facts={'steps': 1})
    assert writes_of(snapshot, 'aa.patch') == [
        {'surface': SAMPLER_WRAP, 'mode': 'chain', 'scope': 'global'}]
    assert [row['may_skip_inner'] for row in enforcement_plan(snapshot)['operations']] == [False]


# --------------------------------------------------------------------------- #
# Plan 151 `RS1` finding 9: one admission rule for a lowering, and it admits
# `E12` and `E13` through `assemble_snapshot`. The wire format's `model`-only
# asset rule is deleted rather than kept beside `references.admit_lowering`.
# --------------------------------------------------------------------------- #

NODES = [{'repository': 'https://example.org/fixture/comfy-nodes.git', 'commit': 'a' * 40,
          'classes': ['FixtureConditioning']}]
LOADER = {'repository': NODES[0]['repository'], 'commit': NODES[0]['commit'],
          'class': 'FixtureConditioning', 'input': 'asset', 'output': 'IMAGE'}
MULTI_OUTPUT_PORTS = {'conditioning': 'CONDITIONING', 'output': 'CONDITIONING',
                      'latents': 'LATENT', 'mask': 'MASK'}
ASSET_PORTS = {'conditioning': 'CONDITIONING', 'asset_in': 'CONDITIONING', 'output': 'CONDITIONING'}


def lowering_of(snapshot, identifier):
    """The sealed lowering of ``identifier``, read from the frozen document."""
    return next(row for row in snapshot.as_dict()['providers']
                if row['id'] == identifier)['fields']['lowerings'][0]


def conditioning_lowering(**overrides):
    """One data-only conditioning lowering on the fixture node."""
    return {'id': 'fixture', 'socket': 'conditioning',
            'node': {'repository': NODES[0]['repository'], 'commit': NODES[0]['commit'],
                     'class': 'FixtureConditioning'},
            'inputs': {'conditioning': {'source': 'conditioning'}},
            'outputs': ['output'], 'output': 'output', 'stage': 'per_branch', **overrides}


def test_e12_a_multi_output_lowering_is_admitted_all_or_nothing():
    """RS1.9 / E12 — the lowering returns exactly its declared slots, nothing else."""
    snapshot = admit([provider('mmh3.reference', [], nodes=NODES, ports=MULTI_OUTPUT_PORTS,
        lowerings=[conditioning_lowering(outputs=['output', 'latents', 'mask'])])],
        selected=['mmh3.reference'], job_facts={'steps': 1})
    sealed = lowering_of(snapshot, 'mmh3.reference')
    assert sealed['outputs'] == ['output', 'latents', 'mask']
    assert sealed['output'] == 'output'


def test_e12_a_selected_output_the_lowering_did_not_declare_refuses_it():
    """RS1.9 / E12 — a partial result is refused: only a declared slot may be selected."""
    with pytest.raises(ValueError, match='selected output does not match the conditioning socket'):
        admit([provider('mmh3.reference', [], nodes=NODES, ports=MULTI_OUTPUT_PORTS,
            lowerings=[conditioning_lowering(outputs=['output'], output='latents')])],
            selected=['mmh3.reference'], job_facts={'steps': 1})


def test_e13_an_asset_on_a_non_model_lowering_is_admitted():
    """RS1.9 / E13 / P12 — the `model`-only asset rule is deleted, not kept beside the contract."""
    snapshot = admit([provider('mmh3.reference', [], nodes=NODES, ports=ASSET_PORTS,
        parameters_schema={'type': 'object', 'additionalProperties': False,
                           'properties': {'ref': {'type': 'string'}}},
        lowerings=[conditioning_lowering(inputs={'conditioning': {'source': 'conditioning'},
            'asset_in': {'admitted_asset': 'ref', 'expected_type': 'CONDITIONING',
                         'loader': dict(LOADER)}})])],
        selected=['mmh3.reference'], job_facts={'steps': 1})
    sealed = lowering_of(snapshot, 'mmh3.reference')
    assert sealed['socket'] == 'conditioning'
    assert sealed['inputs']['asset_in']['admitted_asset'] == 'ref'


def test_e13_an_asset_binding_still_needs_a_declared_parameter():
    """RS1.9 — one rule, not none: an asset binds to a declared parameter or it refuses."""
    with pytest.raises(ValueError, match='asset input requires a declared parameter'):
        admit([provider('mmh3.reference', [], nodes=NODES, ports=ASSET_PORTS,
            lowerings=[conditioning_lowering(inputs={'conditioning': {'source': 'conditioning'},
                'asset_in': {'admitted_asset': 'ref', 'expected_type': 'CONDITIONING',
                             'loader': dict(LOADER)}})])],
            selected=['mmh3.reference'], job_facts={'steps': 1})


# --------------------------------------------------------------------------- #
# Plan 151 `RS1` finding 10: the report names each owner and surface that never
# ran, which the per-control receipt needs. Two owners on one surface with one
# recorded fire must both be reported, the non-firing one as never-ran.
# --------------------------------------------------------------------------- #

def test_rs110_the_report_names_each_owner_that_never_ran():
    """RS1.10 / P9 — one fire on a shared surface must not hide the other owner."""
    snapshot = admit([provider('aa.pull', [{'surface': EXACT_BLOCK, 'mode': 'pull'}]),
                      provider('zz.pull', [{'surface': EXACT_BLOCK, 'mode': 'pull'}])],
                     selected=['aa.pull', 'zz.pull'], job_facts={'steps': 1})
    counters = execution_counters(snapshot)
    assert counters.installed == (('aa.pull', EXACT_BLOCK), ('zz.pull', EXACT_BLOCK))
    counters.record('aa.pull', EXACT_BLOCK)
    report = counters.report()
    assert report['fired'] == [{'owner': 'aa.pull', 'surface': EXACT_BLOCK, 'count': 1}]
    assert report['never_ran'] == [{'owner': 'zz.pull', 'surface': EXACT_BLOCK}]
    assert report['findings'] == [f'zz.pull {EXACT_BLOCK}: installed but never ran']
    with pytest.raises(ValueError, match='admission did not instrument this surface'):
        counters.record('aa.pull', 'patch_replace:dit/double_block/9')


# --------------------------------------------------------------------------- #
# Plan 151 `RS1` finding 11: an observed write is accepted only when a
# declaration fully contains it. The comparison was symmetric, so a narrow
# declaration vouched for a broader write (P10).
# --------------------------------------------------------------------------- #

BROADER_BLOCK = 'patch_replace:dit'
BROADER_WEIGHT = 'weights:diffusion_model'


@pytest.mark.parametrize('declared,mode,observed', [
    pytest.param(EXACT_BLOCK, 'exclusive', BROADER_BLOCK, id='P10-narrow-block'),
    pytest.param(WEIGHT_KEY, 'additive', BROADER_WEIGHT, id='P10-narrow-weight'),
])
def test_rs111_a_narrow_declaration_does_not_cover_a_broader_observation(declared, mode, observed):
    """RS1.11 / P10 — one-way containment: the declaration must reach every observed row."""
    with pytest.raises(ValueError) as caught:
        admit([provider('aa.patch', [{'surface': declared, 'mode': mode}])],
              selected=['aa.patch'],
              job_facts={'steps': 1, 'observed_writes': {'aa.patch': [observed]}})
    _assert_refused(caught, 'aa.patch', observed,
                    'undeclared mutating capability observed at execution')


def test_rs111_a_wildcard_declaration_fully_contains_the_observation():
    """RS1.11 — the rule stays precise: a declaration that reaches the rows is honest."""
    snapshot = admit([provider('turbo.stack', [{'surface': 'weights:*', 'mode': 'chain'}])],
        selected=['turbo.stack'],
        job_facts={'steps': 1, 'observed_writes': {'turbo.stack': [WEIGHT_KEY]}})
    assert writes_of(snapshot, 'turbo.stack') == [
        {'surface': 'weights:*', 'mode': 'chain', 'scope': 'global'}]
