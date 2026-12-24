"""Red/green evidence for Plan 151 `OH3-1`: one scenario list, two revisions.

Run from a worktree holding the module under test. Each scenario declares the
outcome the card requires: ``want='refuse'`` (admission must raise, naming both
controls and one remedy) or ``want='hold'`` (admission must succeed, and any
``assert`` inside the scenario is part of the contract).

On the card's base revision the ``refuse`` rows are silently admitted or the API
is absent; on the fixed revision every row matches.
"""
import sys
from pathlib import Path

import yaml

from astrid.packs.h3_av.shared import contributions as C

ROOT = Path.cwd()
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'
TRUTHFUL_SLOT = 'optimized_attention_override'
WILDCARD_BLOCK = 'patch_replace:dit/double_block/*'
EXACT_BLOCK = 'patch_replace:dit/double_block/3'
OTHER_BLOCK = 'patch_replace:dit/double_block/7'
OUTER_HOOK = 'forward_hook:dit.blocks.3.attn'
INNER_HOOK = 'forward_hook:dit.blocks.3.attn.forward'
SAMPLER_WRAP = 'wrapper:sampler_sample/runtime'
FORECAST_WRAP = 'wrapper:sampler_sample/mmh3_forecast'
WEIGHT_KEY = 'weights:diffusion_model.condition_proj.bias'


def provider(identifier, writes, **overrides):
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    raw.update({'actions': [], 'capabilities': {}, 'dependencies': [],
        'footprint': {'writes': list(writes), 'requirements': [], 'refuses': [], 'cost': 0,
            'runtime_hooks': [], 'self_clocking': False, 'node_classes': []}, **overrides})
    return C.ProviderContribution(identifier, 1,
        {'pack': identifier.split('.', 1)[0], 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def admit(providers, **kwargs):
    return C.assemble_snapshot({'prompt': {'status': 'compiles', 'node_requirements': [],
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}},
        providers, admitted_actions=[], available_requirements=[], **kwargs)


def pair(first, second, mode='exclusive'):
    return admit([provider('aa.pack', [{'surface': first, 'mode': mode}]),
                  provider('zz.pack', [{'surface': second, 'mode': mode}])],
                 selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})


CASES = []
def case(name, want):
    def register(fn):
        CASES.append((name, want, fn))
        return fn
    return register


@case('E14 empty footprint beside an observed transient mutate->restore patch', 'refuse')
def _():
    admit([provider('aa.ramp', []), provider('zz.honest', [])], selected=['aa.ramp', 'zz.honest'],
          job_facts={'steps': 1, 'observed_writes': {'aa.ramp': ['patch_replace:dit/double_block/0']}})


@case('E14 empty footprint beside an observed persistent mutation', 'refuse')
def _():
    admit([provider('aa.ramp', [])], selected=['aa.ramp'],
          job_facts={'steps': 1, 'observed_writes': {'aa.ramp': [TRUTHFUL_SLOT]}})


@case('C7 the truthful override-slot name is admitted verbatim', 'hold')
def _():
    assert C.resource_of(TRUTHFUL_SLOT) == 'attention'
    admit([provider('ramp.patch', [{'surface': TRUTHFUL_SLOT, 'mode': 'exclusive'}])],
          selected=['ramp.patch'], job_facts={'steps': 1})


@case('C7 a false object_patch label on the override slot is refused', 'refuse')
def _():
    admit([provider('ramp.patch', [{'surface': 'object_patch:' + TRUTHFUL_SLOT, 'mode': 'exclusive'}])],
          selected=['ramp.patch'], job_facts={'steps': 1})


@case('E15 double_block/* beside double_block/3, both orders', 'refuse')
def _():
    for first, second in ((WILDCARD_BLOCK, EXACT_BLOCK), (EXACT_BLOCK, WILDCARD_BLOCK)):
        pair(first, second)


@case('E16 blocks.3.attn beside blocks.3.attn.forward, both orders', 'refuse')
def _():
    for first, second in ((OUTER_HOOK, INNER_HOOK), (INNER_HOOK, OUTER_HOOK)):
        pair(first, second)


@case('E18 two wrappers on one call without a declared order', 'refuse')
def _():
    admit([provider('aa.outer', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}]),
           provider('zz.outer', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
          selected=['aa.outer', 'zz.outer'], job_facts={'steps': 1})


@case('E19 a forecasting wrapper beside an every-step consumer', 'refuse')
def _():
    admit([provider('mmh3.forecast', [{'surface': FORECAST_WRAP, 'mode': 'chain', 'may_skip_inner': True}]),
           provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
          selected=['mmh3.forecast', 'turbo.steps'], job_facts={'steps': 1})


@case('E25 two shares on intersecting rows, both orders', 'refuse')
def _():
    for first, second in ((WILDCARD_BLOCK, EXACT_BLOCK), (EXACT_BLOCK, WILDCARD_BLOCK)):
        pair(first, second, mode='share')


@case('E25 two shares on disjoint blocks are admitted', 'hold')
def _():
    pair(EXACT_BLOCK, OTHER_BLOCK, mode='share')


@case('E17 the wrapper order is a function of the resources, not the pack id', 'hold')
def _():
    snapshot = admit([provider('zz.pack', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}]),
                      provider('aa.pack', [{'surface': WEIGHT_KEY, 'mode': 'additive'}])],
                     selected=['aa.pack', 'zz.pack'], job_facts={'steps': 1})
    order = [row['surface'] for row in C.enforcement_plan(snapshot)['operations']]
    assert order == [WEIGHT_KEY, SAMPLER_WRAP], order


@case('E20 a patch that installed but never ran reports zero fires', 'hold')
def _():
    snapshot = admit([provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
                     selected=['turbo.steps'], job_facts={'steps': 1})
    report = C.execution_counters(snapshot).report()
    assert report['never_ran'] == [SAMPLER_WRAP], report
    assert report['findings'] == [f'{SAMPLER_WRAP}: installed but never ran'], report


@case('E20 every admitted write is instrumented during execution', 'hold')
def _():
    snapshot = admit([provider('turbo.steps', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}])],
                     selected=['turbo.steps'], job_facts={'steps': 1})
    assert C.enforcement_plan(snapshot)['protected'] == [
        {'owner': 'turbo.steps', 'surface': SAMPLER_WRAP, 'resource': 'wrapper:sampler_sample'}]


@case('E20 a moved boundary core function is refused by the backstop', 'refuse')
def _():
    snapshot = admit([provider('aa.patch', [])], selected=['aa.patch'],
                     job_facts={'steps': 1, 'core_functions': {'comfy.samplers.sample': 'deadbeef'}})
    C.verify_core_function_identity(snapshot, {'comfy.samplers.sample': 'cafebabe'})


@case('one canonical attention resource covers every attention home', 'hold')
def _():
    assert {C.resource_of(surface) for surface in
            (TRUTHFUL_SLOT, WILDCARD_BLOCK, OUTER_HOOK, INNER_HOOK)} == {'attention'}


@case('raw nodes are isolated from the declarative resources', 'hold')
def _():
    node = {'repository': 'https://example.org/fixture/comfy-nodes.git', 'commit': 'a' * 40,
            'classes': ['FixtureConditioning']}
    snapshot = admit([provider('aa.patch', [{'surface': SAMPLER_WRAP, 'mode': 'chain'}], nodes=[node])],
                     selected=['aa.patch'], job_facts={'steps': 1})
    plan = C.enforcement_plan(snapshot)
    assert plan['raw_nodes'] == [{'owner': 'aa.patch', **node}], plan['raw_nodes']
    assert set(plan['resources']) == {'wrapper:sampler_sample'}, plan['resources']


print(f'module: {C.__file__}')
missing = [name for name in ('enforcement_plan', 'execution_counters', 'resource_of',
                             'verify_core_function_identity') if not hasattr(C, name)]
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
