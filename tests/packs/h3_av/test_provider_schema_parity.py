"""The Agent host snapshot's provider schema is projected from one canonical source.

The canonical provider schema lives in ``banodoco/Steerable-Motion`` at
``extensions/points/provider.schema.json`` (Release 18 base ``release/18/main``).
Plan 141 extracted the pack, so the Agent's host snapshot carries a copy at
``tests/fixtures/steerable_motion/steerable_motion``. That snapshot is the
extraction donor's host tree (``installed-baseline.json`` ``source.base``) with
one declared overlay: EX-13 projects exactly
``extensions/points/provider.schema.json`` from the canonical revision, so a
single admission implementation backs both repositories. These tests pin the
overlay to the canonical source (byte-for-byte, at a recorded revision), verify
every other blob against the base commit, and run identical admission fixtures
through both admission implementations - the canonical schema and the host
snapshot's own ``providers/contributions.py`` - comparing decisions and
normalized snapshots, not just jsonschema errors, so the two can never silently
re-diverge.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[3]
HOST = ROOT / 'tests/fixtures/steerable_motion/steerable_motion'
GENERATED = HOST / 'extensions/points/provider.schema.json'
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
CANONICAL = FIXTURES / 'canonical_provider.schema.json'
PROVENANCE = FIXTURES / 'canonical_provider.provenance.json'
BASELINE = FIXTURES / 'installed-baseline.json'
SCHEMA_OVERLAY = 'extensions/points/provider.schema.json'
PROVIDER_ID = 'fixture.palette'
#: One ``compiles`` row is enough for admission; a row per advertised capability is not required.
LIMITS = {'prompt': {'status': 'compiles', 'node_requirements': [],
                     'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _canonical(value: object) -> str:
    """The pack's own canonical encoding, so equal data compares equal."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _git_blob(data: bytes) -> str:
    """The git object id of a blob: ``sha1('blob <len>\\0' + data)``."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def _snapshot_files() -> dict[str, bytes]:
    return {path.relative_to(HOST).as_posix(): path.read_bytes()
            for path in sorted(HOST.rglob('*'))
            if path.is_file() and '__pycache__' not in path.parts}


def _schema_admission(schema: dict, instance: object) -> tuple[bool, tuple]:
    """The schema admission implementation: its decision and its normalized errors."""
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    errors = tuple(sorted((list(error.path), error.message) for error in validator.iter_errors(instance)))
    return (not errors), errors


_ADMISSION_MODULE = None


def _host_admission_module():
    """The host snapshot's own admission implementation (``providers/contributions.py``).

    It is loaded straight from the snapshot file - never through ``sys.path`` - so
    it cannot make the pack's ``providers``/``h3``/``generation`` modules importable
    on the host and trip pack admission elsewhere in the suite. Its dataclasses need
    the module registered under its private name while it executes.
    """
    global _ADMISSION_MODULE
    if _ADMISSION_MODULE is None:
        path = HOST / 'providers/contributions.py'
        spec = importlib.util.spec_from_file_location('_steerable_motion_provider_admission', path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _ADMISSION_MODULE = module
    return _ADMISSION_MODULE


def _code_admission(fixture: dict) -> tuple[bool, dict | None]:
    """The host snapshot admission implementation: its decision and normalized snapshot.

    It reads the snapshot's ``provider.schema.json`` - the canonical bytes - and
    freezes the admitted contribution; the returned snapshot is that contribution,
    normalized. A refusal returns no snapshot at all.
    """
    contributions = _host_admission_module()
    schema = Path(contributions.__file__).resolve().parents[1] / SCHEMA_OVERLAY
    assert schema.read_bytes() == CANONICAL.read_bytes(), (
        'the host admission implementation is not reading the canonical provider schema')
    provider = contributions.ProviderContribution(
        PROVIDER_ID, 1, {'pack': 'fixture', 'version': '1', 'digest': 'a' * 12}, fixture)
    try:
        snapshot = contributions.assemble_snapshot(LIMITS, [provider])
    except ValueError:
        return False, None
    return True, snapshot.as_dict()['providers'][0]['fields']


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
    # The baseline records the same overlay, so the projection has one authority.
    overlay = _load(BASELINE)['source']['overlays'][SCHEMA_OVERLAY]
    assert (overlay['revision'], overlay['sha256']) == (provenance['revision'], provenance['sha256']), (
        'installed-baseline.json and canonical_provider.provenance.json disagree on the schema overlay'
    )


def test_every_projected_blob_matches_the_recorded_base_and_overlays():
    """The host snapshot is the base commit's host tree plus only the declared overlays."""
    source = _load(BASELINE)['source']
    base, overlays = source['base'], source['overlays']
    snapshot = _snapshot_files()
    assert set(snapshot) == set(base['blobs']) | set(overlays), (
        'the host snapshot is not the base commit host tree plus the declared overlays'
    )
    for path, data in snapshot.items():
        if path in overlays:
            assert hashlib.sha256(data).hexdigest() == overlays[path]['sha256'], (
                f'{path}: overlay bytes drifted from the recorded sha256'
            )
        else:
            assert _git_blob(data) == base['blobs'][path], (
                f'{path}: blob drifted from {source["repository"]}@{base["commit"]}'
            )
    for path in source['absent']:
        assert path not in snapshot, f'{path}: recorded as absent but present in the host snapshot'


def test_host_admission_code_is_the_recorded_base_blob():
    """The host snapshot's admission code is the extraction donor's, not the canonical revision's.

    EX-13 projected only ``extensions/points/provider.schema.json`` from the
    canonical revision; ``providers/contributions.py`` stays at the base commit, so
    the two repositories share the schema but not the admission code. Pinning the
    code to the base manifest keeps that attribution exact.
    """
    source = _load(BASELINE)['source']
    code = HOST / 'providers/contributions.py'
    assert _git_blob(code.read_bytes()) == source['base']['blobs']['providers/contributions.py'], (
        'the host admission implementation drifted from the recorded base commit')
    assert 'providers/contributions.py' not in source['overlays'], (
        'the host admission code is not projected from the canonical revision')


def test_both_schemas_are_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(_load(CANONICAL))
    jsonschema.Draft202012Validator.check_schema(_load(GENERATED))


@pytest.mark.parametrize('name,fixture', _admission_fixtures(), ids=lambda value: value if isinstance(value, str) else '')
def test_identical_fixtures_are_admitted_identically(name, fixture):
    canonical = _load(CANONICAL)
    canonical_ok, canonical_errors = _schema_admission(canonical, fixture)
    generated_ok, generated_errors = _schema_admission(_load(GENERATED), fixture)
    assert canonical_ok == generated_ok, (
        f'{name}: the canonical and generated schemas disagree on admission: '
        f'{canonical_errors} != {generated_errors}'
    )
    code_ok, code_snapshot = _code_admission(fixture)
    assert code_ok == canonical_ok, (
        f'{name}: the host snapshot admission disagrees with the canonical schema'
    )
    # Decisions and normalized snapshots agree: a refusal yields no snapshot, an
    # admission yields the declaration unchanged, in the pack's canonical form.
    assert (code_snapshot is not None) == code_ok, (
        f'{name}: the host snapshot admission returned a snapshot for a refusal or none for an admission'
    )
    if canonical_ok:
        assert _canonical(code_snapshot) == _canonical(fixture), (
            f'{name}: the admitted snapshot is not the declaration, normalized'
        )
        # The host admission's own output is admitted by the canonical schema.
        assert _schema_admission(canonical, code_snapshot)[0], (
            f'{name}: the host snapshot admission produced a declaration the canonical schema refuses'
        )


def test_canonical_admits_valid_and_refuses_invalid():
    """Guard the fixtures themselves: the valid ones pass and the invalid ones fail."""
    canonical = _load(CANONICAL)
    for name, fixture in _admission_fixtures():
        errors = _schema_admission(canonical, fixture)[1]
        assert (not errors) == name.startswith('valid_'), f'{name}: fixture expectation is wrong; got {errors}'
