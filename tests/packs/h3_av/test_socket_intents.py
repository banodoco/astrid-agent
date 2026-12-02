"""The intent view is an index into authored sections, not another admission table."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from astrid.packs.h3_av.shared.contributions import assemble_snapshot, thaw
from astrid.packs.h3_av.shared.generation import LIMITS, describe_capabilities, describe_intent_index
from tests.packs.h3_av.test_provider_contributions import fixture


def test_native_and_fixture_are_grouped_by_authored_intent():
    provider = fixture()
    fields = thaw(provider.fields)
    fields['intent']['line'] = 'Steer appearance, motion or sound'
    provider = replace(provider, fields=fields)
    snapshot = assemble_snapshot(LIMITS, [provider], admitted_actions=['fixture.palette'])
    before = snapshot.as_dict()
    groups = describe_intent_index(snapshot)
    shared = next(group for group in groups if group['intent'] == fields['intent']['line'])
    contributions = {item['id']: item for item in shared['contributions']}
    assert set(contributions) == {'h3_av.reference', 'h3_av.guide', 'fixture.tint'}
    assert contributions['fixture.tint']['skill_section'] == 'docs/fixture.md#tint'
    assert contributions['fixture.tint']['choose_when'] == fields['intent']['choose_when']
    assert contributions['fixture.tint']['gives_up'] == fields['intent']['gives_up']
    assert contributions['fixture.tint']['templates'] == fields['templates']
    assert contributions['fixture.tint']['provenance'] == dict(provider.provenance)
    assert contributions['h3_av.reference']['skill_section'] == 'docs/SKILL.md#time-regions-and-kinds'
    assert contributions['h3_av.reference']['status'] == LIMITS['reference']['status']
    assert snapshot.as_dict() == before


def test_intent_index_does_not_change_normal_capability_projection():
    snapshot = assemble_snapshot(LIMITS)
    describe_intent_index(snapshot)
    assert describe_capabilities(snapshot) == LIMITS


@pytest.mark.parametrize('selector', [['--entry', 'h3'], ['h3']])
def test_describe_intent_cli_groups_native_and_fixture_without_changing_normal_description(
        monkeypatch, capsys, selector):
    from astrid.core.generation import cli, engine_facts, entries
    from astrid.packs.h3_av.shared.contributions import ProviderInputs

    provider = fixture()
    fields = thaw(provider.fields)
    fields['intent']['line'] = 'Steer appearance, motion or sound'
    provider = replace(provider, fields=fields)
    injected = ProviderInputs(contributions=(provider,), admitted_actions=('fixture.palette',))
    native = engine_facts.comfyui_facts()
    engine = SimpleNamespace(**{**vars(native), 'extension_facts': {'h3_av.provider': injected}})
    monkeypatch.setattr(engine_facts, 'comfyui_facts', lambda registry=None: engine)
    monkeypatch.setattr(cli, '_open_client', lambda: pytest.fail('intent discovery opened a Runtime client'))
    normal = entries.describe_entry('h3')
    normal_bytes = json.dumps(normal, sort_keys=True)

    assert cli.main(['describe', *selector, '--intent', '--json']) == 0
    indexed = json.loads(capsys.readouterr().out)
    assert {key: value for key, value in indexed.items() if key != 'intent_index'} == normal
    group = next(row for row in indexed['intent_index']
                 if row['intent'] == fields['intent']['line'])
    by_id = {item['id']: item for item in group['contributions']}
    assert set(by_id) == {'h3_av.reference', 'h3_av.guide', 'fixture.tint'}
    assert by_id['fixture.tint']['skill_section'] == fields['skill_section']
    assert by_id['fixture.tint']['templates'] == fields['templates']
    assert by_id['fixture.tint']['choose_when'] == fields['intent']['choose_when']
    assert by_id['fixture.tint']['gives_up'] == fields['intent']['gives_up']
    assert by_id['fixture.tint']['provenance'] == dict(provider.provenance)
    assert by_id['h3_av.reference']['status'] == LIMITS['reference']['status']
    assert json.dumps(entries.describe_entry('h3'), sort_keys=True) == normal_bytes

    assert cli.main(['describe', *selector, '--intent']) == 0
    text = capsys.readouterr().out
    assert fields['intent']['line'] in text
    assert 'h3_av.reference' in text and provider.id in text
    assert fields['skill_section'] in text
    assert fields['intent']['choose_when'] in text


def test_generic_capability_hook_without_intent_keeps_its_mapping(monkeypatch):
    from astrid.core.generation import entries, workflows

    calls = []
    def provider(*, engine):
        calls.append(engine)
        return {'example': {'status': 'compiles'}}
    monkeypatch.setattr(entries, '_entry_contribution', lambda entry, registry=None: object())
    monkeypatch.setattr(workflows, 'hook', lambda *args: provider)
    assert entries._entry_capabilities({'id': 'example'}, intent=True) == {
        'capabilities': {'example': {'status': 'compiles'}}, 'intent_index': []}
    assert len(calls) == 1


def test_intent_cannot_quote_a_machine(monkeypatch, capsys):
    from astrid.core.generation import cli

    monkeypatch.setattr(cli, '_open_client', lambda: pytest.fail('intent discovery opened a Runtime client'))
    with pytest.raises(SystemExit) as exc:
        cli.main(['describe', '--placement', 'runpod', '--intent'])
    assert exc.value.code == 2
    assert '--intent requires an entry description' in capsys.readouterr().err
