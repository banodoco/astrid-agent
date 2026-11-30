"""The intent view is an index into authored sections, not another admission table."""
from dataclasses import replace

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
