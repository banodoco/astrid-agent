"""Candidate Tier 1 one-screen schema and its desugaring — Plan 151 `E27` (finding RS1.6).

Evidence class: **before the wire freeze**. Plan 151 `tasks.md` -> RS1 evidence bar,
case `E27`: a normal Tier 1 pack read as an outside author would — one screen, about
fifteen lines, zero Python, with no softmax, mask, normalization domain, backend
matrix or kernel name in it.

This module is the **candidate the `RS1` review evaluates before any format is
persisted**, so the whole authoring surface lives here rather than in the product; it
becomes disposable once the vocabulary is frozen into the host. Nothing here is a
second dialect: the author's four primitives desugar into exactly the admitted
footprint the one admission module already reads, and the only attention verbs used
are the contract's own — `pull` adds, at most one `share` per row.

Read as an outside author, the finding is:

* The pack **as written** (`contributes:` primitives) has no admitted form at all.
  The admission module reads a *provider* manifest — `footprint.writes` rows,
  `mask_claims`, inferred parameters — and a Tier 1 author writes none of those.
* The **minimum desugaring** is therefore small and total: a primitive-to-footprint
  map whose only translation is the author's `op` -> the contract's verb, plus the
  author's block selection -> the row-set surface spelling the grammar already
  parses. The desugared footprint is then admitted by the existing
  `assemble_snapshot` **unchanged** — this card needed no product edit.
* The one gap it did find is recorded by name: a `mask_claim`'s `hold` has no
  author-facing home in the admitted manifest yet (`OH3-2` owns the `hold` rule and
  its elementwise `min`), so the desugaring lands the hold on the host's existing
  `mask_time` parameter and invents nothing beyond that.

CPU only: no GPU, no browser, no ComfyUI, nothing installed, nothing rendered.
"""
from __future__ import annotations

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
    resource_of,
    thaw,
)

ROOT = Path(__file__).resolve().parents[3]
PROVIDER_SCHEMA = ROOT / 'astrid/packs/h3_av/extensions/points/provider.schema.json'

# The contract's own verbs, read from the generated point schema rather than
# re-spelled here: the admission module and this candidate must never disagree
# about which verbs exist.
_CONTRACT = json.loads(PROVIDER_SCHEMA.read_text())
_WRITES = _CONTRACT['properties']['footprint']['properties']['writes']['items']
WRITE_MODES = tuple(_WRITES['properties']['mode']['enum'])
SURFACE_PATTERN = re.compile(_WRITES['properties']['surface']['pattern'])
CLOCK_AXES = tuple(_CONTRACT['properties']['clocks']['additionalProperties']
                   ['properties']['clock']['enum'])

# The one canonical attention resource and its truthful override slot, as the
# admission module names them. A pull or a share on any other resource refuses.
ATTENTION = 'attention'
ATTENTION_SURFACE = 'optimized_attention_override'
ATTENTION_VERBS = ('pull', 'share')


# --- The candidate authoring surface -----------------------------------------

# E27 bans host internals from an author's file: the softmax, the mask, the
# normalization domain, the backend matrix and the kernel. The plan promotes
# ``mask_claim`` as author vocabulary, so the ban is on the *internal* spelling of
# a mask — a tensor or a function — never on the four declared primitive names.
BANNED = {
    'softmax': ('softmax',),
    'normalization domain': ('normalization',),
    'backend matrix': ('backend',),
    'kernel': ('kernel',),
    'mask': ('attn_mask', 'noise_mask', 'mask_fn', 'mask_tensor', 'masked_fill'),
}
PYTHON_MARKERS = ('import ', 'def ', 'lambda', 'exec(', 'eval(', '.py')

PACK_ID = r'^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*@[1-9][0-9]*$'
TARGET_ID = r'^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+@[1-9][0-9]*$'
_PARAMETER = r'^\$?[a-zA-Z][a-zA-Z0-9_]*$'

# One primitive -> the admitted footprint it desugars to:
#   * ``attention_term``  -> one row set per selected block, with the contract's verb
#   * ``mask_claim``      -> the host's ``mask_claims`` row (a hold, by name)
#   * ``reference_entry`` -> an occurrence identity the registry can address
#   * ``signal_target``   -> a Plan 149 binding target, unchanged field for field
# ``$``-prefixed values are the host's inferred parameters, never an author's type.
PRIMITIVE_SIGNATURES = {
    'attention_term': {'amount': 'number'},
    'mask_claim': {'hold': 'string'},
    'reference_entry': {'asset': 'string', 'strength': 'number'},
    'signal_target': {},
}
OP_VERBS = {'logit_bias': 'pull', 'gain': 'share'}

TIER1_SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    'type': 'object',
    'additionalProperties': False,
    'required': ['id', 'contributes'],
    'properties': {
        'id': {'type': 'string', 'pattern': PACK_ID},
        'contributes': {
            'type': 'object',
            'additionalProperties': False,
            'minProperties': 1,
            'properties': {
                'attention_term': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['query', 'key', 'op', 'amount', 'select'],
                    'properties': {
                        'query': {'type': 'string', 'minLength': 1},
                        'key': {'type': 'object', 'additionalProperties': False, 'minProperties': 1,
                                'properties': {'phrase': {'type': 'string', 'minLength': 1},
                                               'span': {'type': 'string', 'minLength': 1}}},
                        'op': {'enum': sorted(OP_VERBS)},
                        'amount': {'type': 'string', 'pattern': _PARAMETER},
                        'select': {'type': 'object', 'additionalProperties': False, 'minProperties': 1,
                                   'properties': {
                                       'blocks': {'type': 'array', 'minItems': 1, 'uniqueItems': True,
                                                  'items': {'type': 'integer', 'minimum': 0}},
                                       'progress': {'type': 'array', 'minItems': 2, 'maxItems': 2,
                                                    'items': {'type': 'number', 'minimum': 0,
                                                              'maximum': 1}}}},
                    },
                },
                'reference_entry': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['asset', 'occurrence'],
                    'properties': {
                        'asset': {'type': 'string', 'pattern': _PARAMETER},
                        'occurrence': {'type': 'string', 'minLength': 1},
                        'strength': {'type': 'string', 'pattern': _PARAMETER},
                        'at_seconds': {'type': 'number', 'minimum': 0},
                    },
                },
                'mask_claim': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['domain', 'hold'],
                    'properties': {
                        'domain': {'enum': ['video', 'audio']},
                        'hold': {'type': 'string', 'pattern': _PARAMETER},
                    },
                },
                'signal_target': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['id', 'parameter', 'axis'],
                    'properties': {
                        'id': {'type': 'string', 'pattern': TARGET_ID},
                        'parameter': {'type': 'string', 'pattern': _PARAMETER},
                        'axis': {'enum': sorted(CLOCK_AXES)},
                    },
                },
            },
        },
    },
}


# --- The examples, exactly as an outside author writes them -------------------

CANONICAL = """\
id: acme.phrase_pull@1
contributes:
  attention_term:
    query: video
    key: {phrase: $phrase}
    op: logit_bias
    amount: $pull
    select: {blocks: [12, 40], progress: [0.0, 0.6]}
  signal_target:
    id: acme.phrase_pull.amount@1
    parameter: pull
    axis: clip_time
"""

SHARE_PACK = """\
id: acme.gain_share@1
contributes:
  attention_term:
    query: video
    key: {span: ramp}
    op: gain
    amount: $gain
    select: {blocks: [3]}
"""

HOLD_PACK = """\
id: acme.region_hold@1
contributes:
  mask_claim:
    domain: video
    hold: $region_over_time
"""

REFERENCE_PACK = """\
id: acme.refmod@1
contributes:
  reference_entry:
    asset: $refmod
    occurrence: subject-a
    strength: $s
"""

TIMED_REFERENCE_PACK = """\
id: acme.timed_ref@1
contributes:
  reference_entry:
    asset: $image
    occurrence: pose-b
    at_seconds: 3.2
"""

EXAMPLES = [
    pytest.param('phrase-pull', CANONICAL, id='phrase-pull'),
    pytest.param('share', SHARE_PACK, id='share'),
    pytest.param('hold', HOLD_PACK, id='hold'),
    pytest.param('reference', REFERENCE_PACK, id='reference'),
    pytest.param('timed-reference', TIMED_REFERENCE_PACK, id='timed-reference'),
]


# --- Acceptance, the way the host reads an author's file ----------------------

def _content_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _reject_host_internals(text: str, pack_id: str) -> None:
    """E27's ban, by name: an author declares intent, never a host internal."""
    lowered = text.lower()
    for concept, tokens in BANNED.items():
        for token in tokens:
            if token in lowered:
                raise ValueError(
                    f'{pack_id}: {token!r} names the {concept} host internal; '
                    f'declare what the control does, not the {concept} it uses')


def _reject_python(text: str, pack_id: str) -> None:
    lowered = text.lower()
    found = [marker for marker in PYTHON_MARKERS if marker in lowered]
    if found:
        raise ValueError(f'{pack_id}: a Tier 1 pack is data, not code; '
                         f'declare intent in YAML and drop {found[0]!r}')


def accept(text: str) -> dict:
    """Read one author's file: data only, no host internals, then the schema."""
    pack = yaml.safe_load(text)
    if not isinstance(pack, dict) or not isinstance(pack.get('id'), str):
        raise ValueError('a Tier 1 pack is one mapping with an id')
    _reject_host_internals(text, pack['id'])
    _reject_python(text, pack['id'])
    jsonschema.Draft202012Validator(TIER1_SCHEMA).validate(pack)
    return pack


# --- The desugaring: author primitives -> the admitted footprint --------------

def _name(value: str) -> str:
    """``$pull`` is a host-inferred parameter; the sigil is not part of its name."""
    return value[1:] if isinstance(value, str) and value.startswith('$') else value


def _row_sets(select: dict) -> list[str]:
    """The author names blocks; the grammar names the rows they reach."""
    blocks = select.get('blocks')
    if not blocks:
        return [ATTENTION_SURFACE]  # every row: the whole resource, declared honestly
    return [f'patch_replace:dit/double_block/{block}' for block in blocks]


def desugar(pack: dict) -> dict:
    """The host side of the candidate: one pack -> one admitted footprint."""
    contributes = pack['contributes']
    footprint = {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}
    mask_claims, references, targets, parameters = [], [], [], {}

    term = contributes.get('attention_term')
    if term is not None:
        verb = OP_VERBS[term['op']]
        footprint['writes'] = [{'surface': surface, 'mode': verb, 'scope': 'global'}
                               for surface in _row_sets(term['select'])]
    claim = contributes.get('mask_claim')
    if claim is not None:
        # A hold is a hard restriction: the region stays protected for the whole of
        # its ``mask_time`` parameter. ``OH3-2`` owns how holds combine.
        mask_claims.append({'stream': claim['domain'], 'during': _name(claim['hold']), 'strength': 0})
    entry = contributes.get('reference_entry')
    if entry is not None:
        # Identity only: the registry addresses the occurrence, the value contract
        # stays the author's. ``OH3-2`` owns the projections into it.
        references.append({key: _name(value) for key, value in entry.items()})
    target = contributes.get('signal_target')
    if target is not None:
        targets.append({'id': target['id'], 'parameter': target['parameter'], 'axis': target['axis']})

    # The host infers the typed parameters from the primitive signatures, so an
    # author never declares a type, a normalization domain or a backend.
    for primitive, signature in PRIMITIVE_SIGNATURES.items():
        for field, wire in signature.items():
            value = contributes.get(primitive, {}).get(field)
            if isinstance(value, str) and value.startswith('$'):
                parameters[_name(value)] = ({'type': 'number', 'minimum': 0} if wire == 'number'
                                            else {'type': 'string', 'minLength': 1})
    return {'id': pack['id'], 'footprint': footprint, 'mask_claims': mask_claims,
            'references': references, 'targets': targets, 'parameters': parameters}


# --- The host-side manifest, and the existing admission path -----------------

# The schema requires both policy strings; the probe found them inert, so the host
# carries the value the author never writes.
CLOCK = {'clock': 'mask_time', 'space': 'frames',
         'kept_policy': 'keep', 'unsampled_policy': 'hold'}
INTENT = {'line': 'An outside author declares one H3 control on one screen.',
          'choose_when': 'About fifteen lines of YAML, no Python, no host internals.',
          'gives_up': 'The host owns the algebra, the mask and the backend choice.'}


def provider(pack: dict) -> ProviderContribution:
    """The manifest the host fills in around the author's declaration."""
    out = desugar(pack)
    clocks = {name: dict(CLOCK) for name in sorted({claim['during'] for claim in out['mask_claims']})}
    fields = {'sockets': [], 'nodes': [], 'ports': {}, 'clocks': clocks,
              'parameters_schema': {'type': 'object', 'additionalProperties': False,
                                    'properties': out['parameters']},
              'footprint': out['footprint'], 'dependencies': [], 'capabilities': {}, 'actions': [],
              'intent': dict(INTENT), 'templates': [f"{pack['id'].split('@', 1)[0]}-example"],
              'skill_section': 'docs/tier1.md'}
    if out['mask_claims']:
        fields['mask_claims'] = out['mask_claims']
    return ProviderContribution(pack['id'].split('@', 1)[0], 1,
        {'pack': pack['id'].split('.', 1)[0], 'version': '1.0.0', 'digest': 'a' * 64}, fields)


def base_limits() -> dict:
    return {'prompt': {'status': 'compiles', 'node_requirements': [],
                       'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}},
            'edit': {'node_requirements': []}}


def admit(packs: list[dict], **kwargs):
    providers = [provider(pack) for pack in packs]
    selected = [pack['id'].split('@', 1)[0] for pack in packs]
    return assemble_snapshot(base_limits(), providers, selected=selected, admitted_actions=[],
                             available_requirements=[], job_facts={'steps': 1}, **kwargs)


def writes_of(snapshot, identifier: str) -> list[dict]:
    return thaw(snapshot.document['footprints'][identifier])['writes']


def _operations(snapshot) -> list[tuple[str, str, str, str]]:
    return [(row['owner'], row['surface'], row['mode'], row['resource'])
            for row in enforcement_plan(snapshot)['operations']]


def pack(pack_id: str, contributes: dict) -> dict:
    """One more outside author's file, written the same way."""
    return accept(yaml.safe_dump({'id': pack_id, 'contributes': contributes}))


def _pull(blocks: list[int]) -> dict:
    return {'query': 'video', 'key': {'phrase': '$phrase'}, 'op': 'logit_bias',
            'amount': '$pull', 'select': {'blocks': blocks}}


def _gain(blocks=None) -> dict:
    select = {'blocks': blocks} if blocks else {'progress': [0.0, 1.0]}
    return {'query': 'video', 'key': {'span': 'ramp'}, 'op': 'gain',
            'amount': '$gain', 'select': select}


# --- E27: one screen, zero Python, no host internals -------------------------

@pytest.mark.parametrize('name,text', EXAMPLES)
def test_the_candidate_schema_accepts_each_worked_example(name, text):
    read = accept(text)  # rejects host internals and Python before the schema
    assert set(read) == {'id', 'contributes'}
    assert len(_content_lines(text)) <= 15, f'{name}: {len(_content_lines(text))} lines is not one screen'


def test_the_worked_example_keeps_the_authors_own_fields():
    """Reading the file never rewrites what the author declared."""
    read = accept(CANONICAL)
    assert read['id'] == 'acme.phrase_pull@1'
    assert read['contributes']['attention_term'] == {
        'query': 'video', 'key': {'phrase': '$phrase'}, 'op': 'logit_bias', 'amount': '$pull',
        'select': {'blocks': [12, 40], 'progress': [0.0, 0.6]}}
    assert read['contributes']['signal_target'] == {'id': 'acme.phrase_pull.amount@1',
                                                    'parameter': 'pull', 'axis': 'clip_time'}


@pytest.mark.parametrize('token', [token for tokens in BANNED.values() for token in tokens])
def test_each_name_e27_bans_is_rejected_by_name(token):
    smuggler = (f'id: acme.smuggle@1\ncontributes:\n  attention_term:\n    query: video\n'
                f'    key: {{phrase: $phrase}}\n    op: logit_bias\n    amount: {token}\n'
                f'    select: {{blocks: [12]}}\n')
    with pytest.raises(ValueError) as caught:
        accept(smuggler)
    assert token in str(caught.value), str(caught.value)


SMUGGLING_CODE = """\
id: acme.smuggle_code@1
contributes:
  mask_claim:
    domain: video
    hold: eval(region_over_time)
"""


def test_a_python_control_is_rejected_by_name():
    with pytest.raises(ValueError, match='is data, not code'):
        accept(SMUGGLING_CODE)


def test_the_declared_primitives_are_author_vocabulary_not_host_internals():
    """``mask_claim`` is the plan's own primitive, so the mask ban is on internals."""
    assert set(TIER1_SCHEMA['properties']['contributes']['properties']) == {
        'attention_term', 'reference_entry', 'mask_claim', 'signal_target'}
    assert accept(HOLD_PACK)['contributes']['mask_claim'] == {'domain': 'video',
                                                             'hold': '$region_over_time'}


# --- The desugaring: the contract's own verbs, and nothing else --------------

def test_the_candidate_schema_is_valid_and_the_verbs_come_from_the_contract():
    jsonschema.Draft202012Validator.check_schema(TIER1_SCHEMA)
    assert set(OP_VERBS.values()) == set(ATTENTION_VERBS)
    assert set(OP_VERBS.values()) <= set(WRITE_MODES)
    assert ATTENTION_SURFACE in _WRITES['properties']['surface']['pattern']


def test_the_worked_example_desugars_to_the_admitted_footprint():
    out = desugar(accept(CANONICAL))
    assert out['footprint'] == {
        'writes': [{'surface': 'patch_replace:dit/double_block/12', 'mode': 'pull', 'scope': 'global'},
                   {'surface': 'patch_replace:dit/double_block/40', 'mode': 'pull', 'scope': 'global'}],
        'requirements': [], 'refuses': [], 'cost': 0}
    for write in out['footprint']['writes']:
        assert SURFACE_PATTERN.fullmatch(write['surface'])
        assert write['mode'] in ATTENTION_VERBS
        assert resource_of(write['surface']) == ATTENTION


def test_a_share_op_desugars_to_the_share_verb():
    out = desugar(accept(SHARE_PACK))
    assert [write['mode'] for write in out['footprint']['writes']] == ['share']
    assert out['footprint']['writes'][0]['surface'] == 'patch_replace:dit/double_block/3'


def test_an_author_selecting_no_block_claims_the_whole_resource():
    out = desugar(pack('acme.every_row@1', {'attention_term': _gain()}))
    assert out['footprint']['writes'] == [
        {'surface': ATTENTION_SURFACE, 'mode': 'share', 'scope': 'global'}]
    assert resource_of(ATTENTION_SURFACE) == ATTENTION


def test_the_author_declares_no_type_and_the_host_infers_the_parameter():
    out = desugar(accept(CANONICAL))
    assert out['parameters'] == {'pull': {'type': 'number', 'minimum': 0}}
    assert out['targets'] == [{'id': 'acme.phrase_pull.amount@1', 'parameter': 'pull',
                               'axis': 'clip_time'}]
    for target in out['targets']:
        assert re.fullmatch(TARGET_ID, target['id'])
        assert target['axis'] in CLOCK_AXES  # a declared axis, not a new vocabulary
        assert target['parameter'] in out['parameters']


def test_the_admission_path_admits_the_desugared_pack():
    read = accept(CANONICAL)
    out = desugar(read)
    snapshot = admit([read])
    assert writes_of(snapshot, 'acme.phrase_pull') == out['footprint']['writes']
    resources = enforcement_plan(snapshot)['resources']
    assert list(resources) == [ATTENTION]
    assert resources[ATTENTION]['owners'] == ['acme.phrase_pull']
    assert enforcement_plan(snapshot)['protected'] == [
        {'owner': 'acme.phrase_pull', 'surface': write['surface'], 'resource': ATTENTION}
        for write in out['footprint']['writes']]


# --- The four sentences: pulls add, one share per row ------------------------

def test_pulls_add_on_the_rows_two_packs_share():
    first = pack('aa.pull@1', {'attention_term': _pull([12, 40])})
    second = pack('zz.pull@1', {'attention_term': _pull([12])})
    snapshot = admit([first, second])
    assert writes_of(snapshot, 'aa.pull') == [
        {'surface': 'patch_replace:dit/double_block/12', 'mode': 'pull', 'scope': 'global'},
        {'surface': 'patch_replace:dit/double_block/40', 'mode': 'pull', 'scope': 'global'}]
    assert writes_of(snapshot, 'zz.pull') == [
        {'surface': 'patch_replace:dit/double_block/12', 'mode': 'pull', 'scope': 'global'}]
    assert enforcement_plan(snapshot)['resources'][ATTENTION]['owners'] == ['aa.pull', 'zz.pull']


def test_one_share_composes_with_the_pulls_on_the_same_rows():
    snapshot = admit([pack('aa.pull@1', {'attention_term': _pull([12])}),
                      pack('zz.gain@1', {'attention_term': _gain([12])})])
    assert [(row['owner'], row['mode']) for row in enforcement_plan(snapshot)['operations']] == [
        ('aa.pull', 'pull'), ('zz.gain', 'share')]


@pytest.mark.parametrize('swapped', [False, True], ids=['as-written', 'swapped'])
@pytest.mark.parametrize('other', [
    pytest.param([12], id='same-block'),
    pytest.param(None, id='every-row'),
])
def test_a_second_share_on_intersecting_rows_refuses_in_either_order(other, swapped):
    blocks = pack('aa.gain@1', {'attention_term': _gain([12])})
    every = pack('zz.gain@1', {'attention_term': _gain(other)})
    packs = [every, blocks] if swapped else [blocks, every]
    with pytest.raises(ValueError) as caught:
        admit(packs)
    message = str(caught.value)
    assert 'aa.gain' in message and 'zz.gain' in message
    assert 'both share the attention rows' in message
    assert 'remove one contribution or change the request.' in message


def test_a_share_on_disjoint_rows_is_admitted():
    snapshot = admit([pack('aa.gain@1', {'attention_term': _gain([3])}),
                      pack('zz.gain@1', {'attention_term': _gain([7])})])
    assert [write['surface'] for write in writes_of(snapshot, 'aa.gain')] == [
        'patch_replace:dit/double_block/3']
    assert [write['surface'] for write in writes_of(snapshot, 'zz.gain')] == [
        'patch_replace:dit/double_block/7']


def test_declaration_order_and_pack_name_do_not_move_the_compiled_result():
    pull = pack('aa.pull@1', {'attention_term': _pull([12])})
    renamed = pack('mm.pull@1', {'attention_term': _pull([12])})
    gain = pack('zz.gain@1', {'attention_term': _gain([3])})
    as_written = _operations(admit([pull, gain]))
    assert _operations(admit([gain, pull])) == as_written
    # Renaming a pull cannot change a sum, so the rows, the verbs and the resource hold.
    renamed_rows = _operations(admit([renamed, gain]))
    assert sorted((row[1], row[2], row[3]) for row in renamed_rows) == \
        sorted((row[1], row[2], row[3]) for row in as_written)
    assert {row[3] for row in renamed_rows} == {ATTENTION}


# --- The other two primitives the plan promotes -----------------------------

def test_the_hold_example_desugars_to_an_admitted_hold():
    read = accept(HOLD_PACK)
    out = desugar(read)
    assert out['mask_claims'] == [{'stream': 'video', 'during': 'region_over_time', 'strength': 0}]
    assert out['footprint']['writes'] == []  # a hold is not an attention write
    snapshot = admit([read], requirement_conditions=['masked_edit'])
    fields = thaw(snapshot.document['providers'][0]['fields'])
    assert fields['mask_claims'] == out['mask_claims']
    assert fields['parameters_schema']['properties'] == {'region_over_time': {'type': 'string',
                                                                             'minLength': 1}}
    assert writes_of(snapshot, 'acme.region_hold') == []


@pytest.mark.parametrize('pack_id,text,expected', [
    ('acme.refmod@1', REFERENCE_PACK,
     [{'asset': 'refmod', 'occurrence': 'subject-a', 'strength': 's'}]),
    ('acme.timed_ref@1', TIMED_REFERENCE_PACK,
     [{'asset': 'image', 'occurrence': 'pose-b', 'at_seconds': 3.2}]),
])
def test_a_reference_entry_keeps_its_identity_and_claims_no_attention_rows(pack_id, text, expected):
    out = desugar(accept(text))
    assert out['id'] == pack_id
    assert out['references'] == expected
    assert out['footprint']['writes'] == []
    assert out['targets'] == []
