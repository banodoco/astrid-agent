"""The Agent host snapshot's provider schema is generated from one canonical source.

The canonical provider schema lives in ``banodoco/Steerable-Motion`` at
``extensions/points/provider.schema.json`` (Release 18 base ``release/18/main``).
Plan 141 extracted the pack, so the Agent's host snapshot carries the generated
copy at
``tests/fixtures/steerable_motion/steerable_motion/extensions/points/provider.schema.json``
so that a single admission implementation backs both repositories. These tests pin
the copy to the canonical source (byte-for-byte, at a recorded revision) and prove
that identical admission fixtures are admitted identically through both schemas,
so the two can never silently re-diverge.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[3]
GENERATED = ROOT / 'tests/fixtures/steerable_motion/steerable_motion/extensions/points/provider.schema.json'
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
CANONICAL = FIXTURES / 'canonical_provider.schema.json'
PROVENANCE = FIXTURES / 'canonical_provider.provenance.json'


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _errors(schema: dict, instance: object) -> list[tuple[list[object], str]]:
    """Every validation error as a (path, message) pair, order-independent."""
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    return sorted((list(error.path), error.message) for error in validator.iter_errors(instance))


def _base_fields() -> dict:
    """A minimal, wholly valid provider contribution body (no sockets -> no loop/media)."""
    return {
        'sockets': [],
        'nodes': [],
        'ports': {},
        'parameters_schema': {'type': 'object', 'additionalProperties': False},
        'clocks': {},
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0},
        'dependencies': [],
        'capabilities': {},
        'actions': [],
        'intent': {
            'line': 'Make a palette reference before requesting H3 generation.',
            'choose_when': 'A normal reference image should carry the palette.',
            'gives_up': 'Does not patch conditioning, models or samplers.',
        },
        'templates': ['fixture.palette-reference'],
        'skill_section': 'docs/fixture.md#palette',
    }


def _occurrence(**changes) -> dict:
    value = {
        'operation': 'reference.strength',
        'version': 1,
        'kind': 'reference.strength',
        'components': ['image'],
        'schema': {'type': 'number', 'minimum': 0, 'maximum': 1},
    }
    value.update(changes)
    return value


def _admission_fixtures() -> list[tuple[str, dict]]:
    base = _base_fields()
    with_occurrences = {**base, 'occurrences': [_occurrence()]}
    return [
        ('valid_minimal', base),
        ('valid_with_occurrence', with_occurrences),
        ('valid_occurrence_video_component', {
            **base,
            'occurrences': [_occurrence(components=['video', 'soundtrack'], caption='Paired inputs')],
        }),
        # The canonical ``occurrence`` definition is closed, versioned and non-empty:
        # each of these is admitted by neither schema and must fail identically.
        ('invalid_occurrence_unknown_property',
         {**base, 'occurrences': [_occurrence(translated_intent='weak')]}),
        ('invalid_occurrence_zero_version',
         {**base, 'occurrences': [_occurrence(version=0)]}),
        ('invalid_occurrence_unqualified_operation',
         {**base, 'occurrences': [_occurrence(operation='Strength')]}),
        ('invalid_occurrence_empty_components',
         {**base, 'occurrences': [_occurrence(components=[])]}),
        ('invalid_occurrence_duplicate_components',
         {**base, 'occurrences': [_occurrence(components=['image', 'image'])]}),
        ('invalid_missing_required_skill_section',
         {k: v for k, v in base.items() if k != 'skill_section'}),
    ]


def test_generated_copy_matches_canonical_source():
    provenance = _load(PROVENANCE)
    canonical_bytes = CANONICAL.read_bytes()
    assert hashlib.sha256(canonical_bytes).hexdigest() == provenance['sha256'], (
        'canonical fixture bytes drifted from the recorded provenance sha256'
    )
    assert GENERATED.read_bytes() == canonical_bytes, (
        'the generated h3_av provider schema must be the canonical Steerable-Motion bytes; '
        'regenerate it from '
        f"{provenance['repository']}@{provenance['revision']}:{provenance['path']}"
    )


def test_both_schemas_are_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(_load(CANONICAL))
    jsonschema.Draft202012Validator.check_schema(_load(GENERATED))


@pytest.mark.parametrize('name,fixture', _admission_fixtures(), ids=lambda value: value if isinstance(value, str) else '')
def test_identical_fixtures_are_admitted_identically(name, fixture):
    canonical = _load(CANONICAL)
    generated = _load(GENERATED)
    assert _errors(generated, fixture) == _errors(canonical, fixture), (
        f'{name}: the generated schema and the canonical source disagree on admission'
    )


def test_canonical_admits_valid_and_refuses_invalid():
    """Guard the fixtures themselves: the valid ones pass and the invalid ones fail."""
    canonical = _load(CANONICAL)
    for name, fixture in _admission_fixtures():
        errors = _errors(canonical, fixture)
        assert (not errors) == name.startswith('valid_'), f'{name}: fixture expectation is wrong; got {errors}'
