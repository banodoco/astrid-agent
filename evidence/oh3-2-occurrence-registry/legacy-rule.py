"""Record the wire-format rule this card replaces, on whichever revision runs it.

`astrid/packs/h3_av/shared/contributions.py` admits an asset binding only on a
``model`` lowering. Plan 151 `OH3-2` E13 is the case where an asset is bound to a
non-``model`` lowering and must be admitted: the new contract
(``shared/references.py``) admits it, and this probe shows the rule it replaces
is still the wire format's, unchanged by this card (the card makes zero
wire-format edits).
"""
import sys

from astrid.packs.h3_av.shared.contributions import validate_lowering_records

NODE = {'repository': 'https://example.org/fixture/comfy-nodes.git', 'commit': 'a' * 40,
        'class': 'FixtureConditioning'}
FIELDS = {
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

try:
    validate_lowering_records('fixture.pack', FIELDS)
except ValueError as exc:
    print(f'wire format refuses an asset on a conditioning lowering: {exc}')
else:
    print('wire format admitted an asset on a conditioning lowering')
    sys.exit(1)
