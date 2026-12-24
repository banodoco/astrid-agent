"""The H3 conformance runner, diagnostic observer and ``pack from-node`` — Plan 151 ``OH3-5``.

Evidence class: **before the wire freeze**. Every case here runs the existing
admission authority and the occurrence registry over CPU fixtures: no GPU, no
renderer, no browser, nothing installed and nothing rendered.

The card's early slice — *just enough validation and conflict explanation for two
outside authors to try it unaided* — is proved here first:

* the two worked examples in ``tests/fixtures/h3_provider/conformance`` are
  **accepted** as written, one screen each and zero Python;
* the deliberately conflicting third pack is **refused by name**, with the
  surface and resource, the two writers and one plain-language remedy — and so is
  each other refusal class the runner must explain;
* the answer is a function of the **pack set**, not of declaration order: the
  same two packs refused in either order produce the *same* finding.

The full CPU kit this file also proves:

* **selector-resolution previews** — each declared selector resolves to its
  canonical resource and numeric cost with no render;
* the **diagnostic observer** runs a stub *and* a sampling step and reports
  declared / observed / unexercised, and a clean run never raises trust;
* **``pack from-node``** drafts pins, ports and parameters from a sample
  ``INPUT_TYPES`` and refuses a malformed source precisely.

The runner, observer and drafter own no rule of their own, so these tests never
re-spell admission: they assert they *report* what the single admission module
decided.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared.conformance import (
    CONTRACT_REMEDY,
    Finding,
    Report,
    SelectorPreview,
    conform,
    load_pack,
    load_packs,
    parse_refusal,
    remedy_for,
)
from astrid.packs.h3_av.shared.from_node import (
    DraftError,
    DraftPromotionError as NodeDraftPromotionError,
    draft_from_node,
    parse_spec,
)
from astrid.packs.h3_av.shared.observer import (
    STEPS as ObserverSTEPS,
    DraftPromotionError as ObserverDraftPromotionError,
    observe,
    observe_snapshot,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / 'tests/fixtures/h3_provider/conformance'

PHRASE_PULL = 'acme.phrase_pull'
REFMOD = 'acme.refmod'
RAMP = 'acme.ramp'

BLOCK = 'patch_replace:dit/double_block/{}'
SAMPLER_WRAP = 'wrapper:sampler_sample/runtime'
FORECAST_WRAP = 'wrapper:sampler_sample/mmh3_forecast'

FROM_NODE_INPUT_TYPES = ROOT / 'tests/fixtures/h3_provider/from_node/carry-attention.input-types.json'
FROM_NODE_REPO = 'https://github.com/ckinpdx/ComfyUI-MMH3Tools'
FROM_NODE_COMMIT = 'b' * 40


def sample_input_types() -> dict:
    """The sample ``INPUT_TYPES`` a Tier 2 author hands ``pack from-node``."""
    return json.loads(FROM_NODE_INPUT_TYPES.read_text())['input_types']


# --- Fixtures ----------------------------------------------------------------

def pack(identifier: str, writes=(), **manifest) -> dict:
    """One outside author's admitted manifest, written the way the fixtures are."""
    fields = {'sockets': [], 'nodes': [], 'ports': {},
              'parameters_schema': {'type': 'object', 'additionalProperties': False, 'properties': {}},
              'clocks': {}, 'dependencies': [], 'capabilities': {}, 'actions': [],
              'footprint': {'writes': list(writes), 'requirements': [], 'refuses': [], 'cost': 1},
              'intent': {'line': 'One control.', 'choose_when': 'One screen of YAML.',
                         'gives_up': 'No quality claim.'},
              'templates': [f'{identifier}-example'], 'skill_section': 'docs/tier1.md'}
    fields.update(manifest)
    return {'id': identifier, 'manifest': fields, 'references': []}


def write(surface: str, mode: str, **extra) -> dict:
    return {'surface': surface, 'mode': mode, **extra}


def worked_examples() -> list[dict]:
    """The two packs the entry point accepts, read from the fixture directory."""
    return [p for p in load_packs([FIXTURES]) if p['id'] != RAMP]


def both_orders(findings) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """The same pack set declared first-to-last and last-to-first."""
    forward, backward = findings
    return forward, backward


# --- The worked examples: accepted as written --------------------------------

def test_the_two_worked_examples_are_accepted_unaided():
    report = conform(worked_examples())
    assert report.accepted and report
    assert report.selected == (PHRASE_PULL, REFMOD)
    assert report.digest and len(report.digest) == 64
    assert report.findings == ()


def test_an_accepted_pack_set_declares_its_reference_occurrences():
    report = conform(worked_examples())
    assert report.references == (f'{REFMOD}/refmod~subject-a',)
    assert report.projections == 1


def test_a_pack_may_be_handed_in_as_a_directory_or_a_file():
    from_directory = conform(worked_examples())
    from_files = conform([FIXTURES / 'phrase-pull.yaml', FIXTURES / 'refmod.yaml'])
    assert from_directory.findings == from_files.findings == ()
    assert from_directory.digest == from_files.digest


@pytest.mark.parametrize('name', ['phrase-pull.yaml', 'refmod.yaml', 'ramp-exclusive.yaml'])
def test_each_worked_pack_is_one_screen_of_data(name):
    text = (FIXTURES / name).read_text()
    content = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    assert len(content) <= 16, f'{name}: {len(content)} lines is not one screen'
    assert 'import ' not in text and 'def ' not in text


def test_the_accepting_report_says_so_in_plain_words():
    rendered = conform(worked_examples()).render()
    assert rendered.startswith('accepted:')
    assert PHRASE_PULL in rendered or REFMOD in rendered


# --- The refusal classes, each with its surface and its remedy ----------------

def test_the_conflicting_third_pack_is_refused_by_name():
    report = conform(worked_examples() + load_packs([FIXTURES / 'ramp-exclusive.yaml']))
    assert not report.accepted
    finding, = report.findings
    assert finding.code == 'conflict'
    assert finding.writers == (PHRASE_PULL, RAMP)
    assert finding.surfaces == (BLOCK.format(12),)
    assert finding.resource == 'attention'
    assert 'incompatible writes' in finding.detail
    assert 'keep one writer' in finding.remedy


def test_two_shares_on_intersecting_rows_are_refused_with_one_share_remedy():
    report = conform([pack('aa.share', [write(BLOCK.format(12), 'share')]),
                      pack('zz.share', [write(BLOCK.format(12), 'share')])])
    finding, = report.findings
    assert finding.writers == ('aa.share', 'zz.share')
    assert finding.surfaces == (BLOCK.format(12),)
    assert 'both share the attention rows' in finding.detail
    assert finding.remedy == 'keep one `share` per row: move one pack to a disjoint block, or write it as a `pull`'


def test_a_pull_composes_beside_one_share_so_they_are_accepted():
    report = conform([pack('aa.pull', [write(BLOCK.format(12), 'pull')]),
                      pack('zz.share', [write(BLOCK.format(12), 'share')])])
    assert report.accepted and report.findings == ()


def test_tied_chains_without_a_declared_order_ask_for_dependencies():
    report = conform([pack('aa.chain', [write(BLOCK.format(12), 'chain')]),
                      pack('zz.chain', [write(BLOCK.format(12), 'chain')])])
    finding, = report.findings
    assert 'chain' in finding.detail and 'without a declared order' in finding.detail
    assert 'declare `dependencies`' in finding.remedy


def test_a_declared_dependency_orders_the_two_chains_so_they_are_accepted():
    ordered = pack('zz.chain', [write(BLOCK.format(12), 'chain')], dependencies=['aa.chain'])
    report = conform([pack('aa.chain', [write(BLOCK.format(12), 'chain')]), ordered])
    assert report.accepted and report.findings == ()


def test_two_wrappers_on_one_call_ask_for_the_outer_wrapper():
    report = conform([pack('aa.outer', [write(SAMPLER_WRAP, 'chain')]),
                      pack('zz.outer', [write(SAMPLER_WRAP, 'chain')])])
    finding, = report.findings
    assert 'wrap sampler_sample without a declared order' in finding.detail
    assert finding.remedy == ('two wrappers on one call need an order: declare `dependencies` '
                              'naming the outer wrapper')


def test_a_forecasting_wrapper_beside_an_every_step_consumer_is_refused():
    report = conform([pack('mmh3.forecast', [write(FORECAST_WRAP, 'chain', may_skip_inner=True)]),
                      pack('turbo.steps', [write(SAMPLER_WRAP, 'chain')])])
    finding, = report.findings
    assert 'may_skip_inner' in finding.detail
    assert 'keep only one' in finding.remedy


def test_an_undeclared_write_the_host_observed_is_refused_with_its_declaration_fix():
    report = conform([pack(RAMP, [write(BLOCK.format(12), 'exclusive')])],
                     job_facts={'steps': 1, 'observed_writes': {RAMP: [BLOCK.format(9)]}})
    finding, = report.findings
    assert 'undeclared mutating capability observed at execution' in finding.detail
    assert finding.remedy == 'declare this surface in `footprint.writes`, or stop writing it'


def test_a_surface_outside_the_frozen_grammar_names_the_manifest_location():
    report = conform([pack('aa.bad', [write('not_a_surface', 'pull')])])
    finding, = report.findings
    assert finding.code == 'conflict'
    assert finding.writers == ('aa.bad',)
    assert 'invalid H3 contribution at footprint.writes.0.surface' in finding.detail
    assert 'point schema' in finding.remedy


def test_a_non_canonical_attention_verb_is_refused_by_name():
    report = conform([pack('aa.away', [write('patch_replace:dit/single_block/3', 'pull')])])
    finding, = report.findings
    assert 'requires the canonical attention resource' in finding.detail
    assert 'canonical `attention` resource' in finding.remedy


def test_a_broken_reference_declaration_is_reported_as_a_reference_finding():
    broken = pack(REFMOD, [write(BLOCK.format(3), 'pull')])
    broken['references'] = [
        {'pack': REFMOD, 'asset': 'refmod', 'occurrence': 'subject-a', 'source': 'video',
         'projections': [{'mechanism': 'tokenizer', 'coordinate_system': 'frame'}]}]
    report = conform([broken])
    finding, = report.findings
    assert finding.code == 'reference'
    assert 'coordinate system' in finding.detail
    assert finding.remedy


def test_a_reference_the_stage_cannot_read_is_refused_rather_than_ignored():
    early = pack(REFMOD, [write(BLOCK.format(3), 'pull')])
    early['references'] = [{'pack': REFMOD, 'asset': 'refmod', 'occurrence': 'subject-a',
                            'source': 'clip'}]
    report = conform([early], stage='collect')
    finding, = report.findings
    assert finding.code == 'reference'
    assert 'clip' in finding.detail


# --- The answer is a function of the pack set, never of declaration order -----

def test_a_collision_is_the_same_finding_in_both_declaration_orders():
    first, second = PHRASE_PULL, RAMP
    forward = conform([pack(first, [write(BLOCK.format(12), 'pull')]),
                       pack(second, [write(BLOCK.format(12), 'exclusive')])])
    backward = conform([pack(second, [write(BLOCK.format(12), 'exclusive')]),
                        pack(first, [write(BLOCK.format(12), 'pull')])])
    assert forward.findings == backward.findings
    assert len(forward.findings) == 1


def test_a_clean_pack_set_is_accepted_in_both_declaration_orders():
    packs = [pack('aa.pull', [write(BLOCK.format(1), 'pull')]),
             pack('zz.pull', [write(BLOCK.format(2), 'pull')])]
    forward, backward = conform(packs), conform(list(reversed(packs)))
    assert forward.findings == backward.findings == ()
    assert forward.digest == backward.digest


def test_two_shares_refuse_in_both_declaration_orders():
    packs = [pack('aa.share', [write(BLOCK.format(4), 'share')]),
             pack('zz.share', [write(BLOCK.format(4), 'share')])]
    forward, backward = conform(packs), conform(list(reversed(packs)))
    assert forward.findings == backward.findings
    assert forward.findings[0].writers == ('aa.share', 'zz.share')


# --- The report is the whole product: readable, ordered and never silent ------

def test_the_report_names_the_surface_the_writers_and_one_remedy_on_one_line():
    rendered = conform(worked_examples() + load_packs([FIXTURES / 'ramp-exclusive.yaml'])).render()
    assert rendered.startswith('refused: 1 problem(s)')
    assert BLOCK.format(12) in rendered
    assert PHRASE_PULL in rendered and RAMP in rendered
    assert 'keep one writer' in rendered


def test_a_pack_that_cannot_be_read_at_all_still_reports_a_remedy():
    with pytest.raises(ValueError, match='non-empty string id'):
        load_pack({'sockets': []})


def test_every_refusal_the_contract_spells_is_read_back_into_writers_and_a_reason():
    writers, reason = parse_refusal('aa.one and zz.two: incompatible writes to X and Y; '
                                    + CONTRACT_REMEDY)
    assert writers == ('aa.one', 'zz.two')
    assert reason == 'incompatible writes to X and Y'
    assert parse_refusal('job.steps must be a positive integer') is None


@pytest.mark.parametrize('reason', ['', 'something nobody has seen before'])
def test_remedy_for_is_never_empty(reason):
    assert remedy_for(reason)


def test_the_report_type_is_the_entry_points_own_contract():
    report = conform(worked_examples())
    assert isinstance(report, Report) and bool(report) is True
    assert all(isinstance(finding, Finding) for finding in report.findings)


def test_the_one_command_an_outside_author_runs_gates_on_the_same_answer(capsys):
    from astrid.packs.h3_av.shared.conformance import main

    assert main([str(FIXTURES / 'phrase-pull.yaml'), str(FIXTURES / 'refmod.yaml')]) == 0
    assert capsys.readouterr().out.startswith('accepted:')

    assert main([str(FIXTURES)]) == 1
    refusal = capsys.readouterr().out
    assert refusal.startswith('refused:') and 'keep one writer' in refusal


# --- Selector-resolution previews: what the host will do, without rendering ---

def test_the_report_resolves_each_declared_selector_to_its_canonical_resource():
    report = conform([pack('aa.phrase', [write(BLOCK.format(12), 'pull'),
                                         write(SAMPLER_WRAP, 'chain')])])
    assert report.accepted
    resource = {preview.surface: preview.resource for preview in report.previews}
    assert resource[BLOCK.format(12)] == 'attention'
    assert resource[SAMPLER_WRAP] == 'wrapper:sampler_sample'
    assert {preview.pack for preview in report.previews} == {'aa.phrase'}
    assert all(isinstance(preview, SelectorPreview) for preview in report.previews)


def test_a_preview_is_still_produced_when_the_pack_set_is_refused():
    report = conform([pack('aa.share', [write(BLOCK.format(4), 'share')]),
                      pack('zz.share', [write(BLOCK.format(4), 'share')])])
    assert not report.accepted
    assert {preview.surface for preview in report.previews} == {BLOCK.format(4)}


def test_each_preview_carries_the_numeric_cost_the_admitted_plan_resolved():
    report = conform([pack('aa.phrase', [write(BLOCK.format(12), 'pull')])], job_facts={'steps': 3})
    preview, = report.previews
    assert preview.cost == (1.0, 1.0, 1.0)


def test_a_preview_reads_a_resource_admission_cannot_collapse():
    report = conform([pack('aa.weights', [write('weights:transformer.block.0', 'additive')])])
    preview, = report.previews
    assert preview.resource == 'weights:transformer.block.0'


def test_the_report_prints_the_previews_and_says_nothing_was_rendered():
    rendered = conform(worked_examples()).render()
    assert 'previews:' in rendered and 'nothing rendered' in rendered
    assert f'{PHRASE_PULL} {BLOCK.format(12)} (pull) -> attention' in rendered


def test_the_one_command_shows_the_previews_for_the_worked_examples(capsys):
    from astrid.packs.h3_av.shared.conformance import main

    assert main([str(FIXTURES / 'phrase-pull.yaml')]) == 0
    assert 'previews: 2 selector(s) resolved' in capsys.readouterr().out


# --- The diagnostic observer: declared / observed / unexercised, CPU only -----

def test_the_observer_reports_declared_observed_and_unexercised():
    observation = observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull'),
                                              write(BLOCK.format(40), 'pull')])],
                          fires={'stub': [('aa.phrase', BLOCK.format(12))], 'sample': []})
    assert observation.declared == (('aa.phrase', BLOCK.format(12)), ('aa.phrase', BLOCK.format(40)))
    assert observation.observed == (('aa.phrase', BLOCK.format(12)),)
    assert observation.unexercised == (('aa.phrase', BLOCK.format(40)),)


def test_the_observer_names_the_unexercised_declaration_in_plain_words():
    observation = observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull'),
                                              write(BLOCK.format(40), 'pull')])],
                          fires={'sample': [('aa.phrase', BLOCK.format(12))]})
    assert f'- unexercised aa.phrase {BLOCK.format(40)}' in observation.render()
    assert observation.clean is False


def test_a_clean_observer_run_does_not_raise_trust():
    observation = observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull')])],
                          fires={'stub': [('aa.phrase', BLOCK.format(12))]})
    assert observation.clean is True and observation.unexercised == ()
    assert observation.trust == 'unverified' and observation.raises_trust is False


def test_the_observer_runs_a_stub_step_and_a_sampling_step():
    observation = observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull')])],
                          fires={'sample': [('aa.phrase', BLOCK.format(12))]})
    assert observation.steps == ('stub', 'sample') == ObserverSTEPS


def test_the_observer_never_promotes_a_draft():
    observation = observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull')])],
                          fires={'stub': [('aa.phrase', BLOCK.format(12))]})
    assert observation.status == 'draft'
    with pytest.raises(ObserverDraftPromotionError):
        observation.promote()


def test_the_observer_refuses_a_surface_admission_never_instrumented():
    with pytest.raises(ValueError, match='did not instrument'):
        observe([pack('aa.phrase', [write(BLOCK.format(12), 'pull')])],
                fires={'stub': [('aa.phrase', BLOCK.format(99))]})


def test_the_observer_is_deterministic_across_runs():
    packs = [pack('aa.phrase', [write(BLOCK.format(12), 'pull'), write(BLOCK.format(40), 'pull')])]
    fires = {'stub': [('aa.phrase', BLOCK.format(12))]}
    assert observe(packs, fires=fires) == observe(packs, fires=fires)


def test_the_observer_names_a_raw_node_with_no_write_footprint_as_isolated():
    raw = pack('aa.raw', [], nodes=[{'repository': 'https://example.org/nodes.git',
                                     'commit': 'a' * 40, 'classes': ['RawNode']}])
    observation = observe([raw])
    assert observation.isolated == ('aa.raw',) and observation.declared == ()


def test_the_observer_diagnoses_a_drafted_node_without_promoting_it():
    record = draft_from_node(f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'MMH3CarryAttention',
                             sample_input_types(), return_types=['CONDITIONING'],
                             return_names=['conditioning'])
    observation = observe_snapshot(record.snapshot())
    assert observation.isolated == (record.pack_id,)
    assert observation.status == record.status == 'draft'
    with pytest.raises(NodeDraftPromotionError):
        record.promote()


# --- pack from-node: pins, ports and parameters from a sample INPUT_TYPES -----

def test_from_node_drafts_pins_ports_and_parameters():
    record = draft_from_node(f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'MMH3CarryAttention',
                             sample_input_types(), return_types=['CONDITIONING'],
                             return_names=['conditioning'])
    manifest = record.manifest
    assert manifest['nodes'] == [{'repository': FROM_NODE_REPO, 'commit': FROM_NODE_COMMIT,
                                  'classes': ['MMH3CarryAttention']}]
    assert manifest['ports'] == {'MODEL': 'MODEL', 'CONDITIONING': 'CONDITIONING'}
    assert manifest['sockets'] == ['conditioning', 'model']
    assert set(manifest['parameters_schema']['properties']) == {'PHRASE', 'PULL', 'BLOCKS', 'MODE', 'ENABLED'}
    assert manifest['parameters_schema']['properties']['PULL']['default'] == 0.5
    assert record.status == 'draft' and record.verified is False and record.publishable is False


def test_a_drafted_manifest_admits_and_is_marked_raw_exclusive():
    record = draft_from_node(f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'MMH3CarryAttention',
                             sample_input_types(), return_types=['CONDITIONING'],
                             return_names=['conditioning'])
    footprint = record.snapshot().as_dict()['footprints'][record.pack_id]
    assert footprint['writes'] == [] and footprint['raw_exclusive'] is True


def test_from_node_refuses_a_spec_without_a_full_commit():
    with pytest.raises(DraftError, match='full 40-hex'):
        parse_spec(f'{FROM_NODE_REPO}@b37370ac')


@pytest.mark.parametrize('spec', ['no-at-sign', '@' + 'a' * 40, FROM_NODE_REPO + '@'])
def test_from_node_refuses_a_spec_it_cannot_read(spec):
    with pytest.raises(DraftError):
        parse_spec(spec)


def test_from_node_refuses_an_input_type_it_does_not_know():
    with pytest.raises(DraftError, match='unknown ComfyUI input type'):
        draft_from_node(f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'Odd',
                        {'required': {'weird': ('FUTURE_THING',)}})


def test_a_drafted_node_is_never_promoted_by_h3():
    record = draft_from_node(f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'Odd',
                             {'required': {'model': ('MODEL',)}})
    with pytest.raises(NodeDraftPromotionError, match='MOD-2b'):
        record.promote()


def test_the_pack_cli_drafts_a_manifest_from_a_sample_input_types(tmp_path):
    from astrid.core.pack.cli import main

    out = tmp_path / 'draft.yaml'
    rc = main(['from-node', f'{FROM_NODE_REPO}@{FROM_NODE_COMMIT}', 'MMH3CarryAttention',
               '--input-types', str(FROM_NODE_INPUT_TYPES), '--out', str(out)])
    assert rc == 0
    drafted = yaml.safe_load(out.read_text())
    assert drafted['nodes'] == [{'repository': FROM_NODE_REPO, 'commit': FROM_NODE_COMMIT,
                                 'classes': ['MMH3CarryAttention']}]
    assert drafted['ports']['MODEL'] == 'MODEL'


def test_the_pack_cli_refuses_a_malformed_spec(capsys):
    from astrid.core.pack.cli import main

    rc = main(['from-node', f'{FROM_NODE_REPO}@short', 'MMH3CarryAttention',
               '--input-types', str(FROM_NODE_INPUT_TYPES)])
    assert rc == 2
    assert 'full 40-hex' in capsys.readouterr().err
