"""Detached save after native parent-track edits on a mirrored three-media timeline.

The parent carries the same ``picture`` and ``sound`` tracks at top level and
under ``config``. A native track create/set must keep both lists in agreement
so the resulting bundle can be saved through ``Checkout.save()``.
"""
from __future__ import annotations

import pytest

from astrid.sdk.timeline._track_commands import capture_track_set
from astrid.sdk.timeline.capture import capture_track_create
from astrid.sdk.timeline.commands import execute
from astrid.sdk.timeline_checkout import Checkout
from tests.editing_conformance.app_open.fixture_recipe import build


def _loaded_bundle(tmp_path):
    checkout = build(tmp_path)
    checkout.save(quiet=True)
    bundle = Checkout.load(checkout.path).bundle
    parent = bundle['parent']
    assert [row['id'] for row in parent['tracks']] == ['picture', 'sound']
    assert [row['id'] for row in parent['config']['tracks']] == ['picture', 'sound']
    assert parent['tracks'] == parent['config']['tracks']
    return bundle


def _track_ids(rows):
    return [row['id'] for row in rows]


def test_detached_track_create_keeps_both_track_lists_and_saves(tmp_path):
    original = _loaded_bundle(tmp_path)
    command = capture_track_create(original, 'parent', {'id': 'extra', 'kind': 'visual'})
    plan = execute(original, [command])

    parent = plan.bundle['parent']
    created_ids = (_track_ids(parent['tracks']), _track_ids(parent['config']['tracks']))

    edited = Checkout(plan.bundle, path=tmp_path / 'created-draft.json')
    edited.save(quiet=True)

    assert created_ids == (['picture', 'sound', 'extra'], ['picture', 'sound', 'extra'])
    saved = Checkout.load(edited.path).bundle['parent']
    assert _track_ids(saved['tracks']) == ['picture', 'sound', 'extra']
    assert _track_ids(saved['config']['tracks']) == ['picture', 'sound', 'extra']


def test_detached_track_set_keeps_both_track_lists_and_saves(tmp_path):
    original = _loaded_bundle(tmp_path)
    command = capture_track_set(original, 'parent/track:picture', values={'label': 'Qualified'})
    plan = execute(original, [command])

    parent = plan.bundle['parent']
    labels = (
        next(row for row in parent['tracks'] if row['id'] == 'picture').get('label'),
        next(row for row in parent['config']['tracks'] if row['id'] == 'picture').get('label'),
    )

    edited = Checkout(plan.bundle, path=tmp_path / 'edited-draft.json')
    edited.save(quiet=True)

    assert labels == ('Qualified', 'Qualified')
    saved = Checkout.load(edited.path).bundle['parent']
    assert next(row for row in saved['tracks'] if row['id'] == 'picture')['label'] == 'Qualified'
    assert next(row for row in saved['config']['tracks'] if row['id'] == 'picture')['label'] == 'Qualified'


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
