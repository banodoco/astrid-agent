"""Production reservation checks require the entire native ABI-1 binding set."""
#
# AG-A6d diagnosis (read-only verdict; no test, fixture or assertion changed).
#
# The card asks which of three causes explains the ABI-1 fork-binding failures
# over its ids: an outdated fixture (with source), a wrong restore_native_fork,
# or ABI-1 retired (D5). None holds. The card's own id list
# (plans/91-agent-main-green/evidence/release-18-f7efe996/cards/AG-A6.tsv) is 22
# ids over four files, not 23: 18 are already fixed in the product, and the other
# 4 are a distinct, unrelated cause.
#
# Verified on the task base 777481262 (plan head f9aae3012):
#   python -m pytest -q -p no:cacheprovider <the 22 AG-A6.tsv ids>
#   -> 4 failed, 18 passed.
#
# 1. The 18 fork-binding ids are fixed in the product - not an outdated fixture,
#    not a wrong restore_native_fork, not ABI-1 retirement:
#      test_fork_abi1_binding_set.py::test_authenticated_history_abi_preserves_original_fork_proofs[1-False]
#      test_fork_abi1_binding_set.py::test_authenticated_history_abi_preserves_original_fork_proofs[absent-False]
#      test_fork_abi1_binding_set.py::test_caller_annotations_and_recorder_schema_do_not_supply_history_abi
#      test_fork_abi1_binding_set.py::test_malformed_authenticated_recorder_abi_fails_closed[0|1|1.0|2|2.0|3|False|None|True|metadata9|metadata10|metadata11]  (12)
#      test_recipe_occurrence_fork.py::test_reload_undo_redo_exact_and_replay[1]
#      test_recipe_occurrence_fork.py::test_reload_undo_redo_exact_and_replay[2]
#      test_recipe_occurrence_fork.py::test_undo_refuses_aba_and_surviving_owner
#    At the ceiling base f7efe996 they failed with `CommitRejected: fork native
#    binding schema changed` (astrid/sdk/timeline/commit.py:929, raised through
#    _check_reservations at commit.py:1507 and surfaced at commit.py:1590).
#    Commit 7409c71f9 ("HF-4445: keep ABI-1 fork records native ...", PR #791,
#    13 Dec 2026), an ancestor of the plan head, changed
#    astrid/sdk/timeline/_commit_patch.py:645-647 so a legacy (ABI-1) step that
#    contains occurrence.fork skips the commit.effect pins
#    (`if self.v2 or (self.active and not fork_step)`, replacing `if self.active:`).
#    The record then keeps exactly the four native bindings the verifier compares
#    at commit.py:899-929. The `runtime_abi` fixture
#    (tests/sdk/test_timeline_commit_provider.py:38) is not implicated,
#    restore_native_fork (commit.py:794) is not wrong, and ABI-1 is not retired.
#    Reproduced: reverting only _commit_patch.py to f7efe996 makes
#    test_caller_annotations_and_recorder_schema_do_not_supply_history_abi and
#    test_reload_undo_redo_exact_and_replay[1] fail again with that message.
#
# 2. The 4 remaining ids fail on the fps typed-location check, a distinct cause:
#      tests/editing_conformance/test_authoring_item_observation_boundary.py::
#        test_retained_source_copy_inverse_passes_the_same_runtime_validator[False|True]
#      tests/editing_conformance/test_authoring_undo_projection.py::
#        test_final_stage_uses_authenticated_parent_after_retained_pin_removal[False|True]
#    Failure: `CommitRejected: candidate: all authored fps declarations must
#    retain their typed locations` (astrid/sdk/timeline/validation.py:348, from
#    validation.py:928). Both share the `retained_copy` fixture
#    (tests/editing_conformance/test_authoring_undo_projection.py:102): an empty
#    baseline receives a source timeline with config.output.fps = 30000/1001
#    (tests/sdk/test_timeline_commit_provider_document.py:27), then the copy is
#    undone. The copy writes parent['config'] wholesale
#    (astrid/sdk/timeline/native_timeline_duplicate.py:83-87), introducing
#    parent.config.output.fps; the inverse writes parent['config'] wholesale back.
#    On the undo, authenticated_copy is False (op timeline.inverse; commit.py:1532
#    is True only for timeline.duplicate), so _validate_fps runs and finds
#    parent.config.output.fps missing; _authenticated_initialization_fps_removals
#    (validation.py:226-287) does not excuse it - it needs a granular
#    ['config','output'] write (validation.py:238-245) on a
#    timeline.init/clip.set/track.set step (validation.py:263-276), while the
#    copy's op is timeline.duplicate and its write path is ['config']. The sibling
#    shot fps is excused by _authenticated_deleted_shot_fps_removals
#    (validation.py:290-330), leaving only the parent slot missing.
#
# Proposed fix (product, outside this card's scope): teach
# _authenticated_initialization_fps_removals to recognise a timeline.duplicate step
# whose parent['config'] write introduces output.fps, mirroring the timeline.init
# branch. Kind: product-bug. Proof: the 4 ids go green with no assertion change.
#
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline import commit
from tests.editing_conformance.test_doc_patch_v2 import submit
from tests.editing_conformance.test_provider_occurrence_fork import fork
from tests.editing_conformance.test_recipe_occurrence_fork import fork_document
from tests.sdk.test_timeline_commit_provider import (
    CommitRejected,
    DetachedRealm,
    inverse,
)
from tests.sdk.test_timeline_commit_provider import runtime_abi as runtime_abi


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('damage', [
    'reviewer-stripped-v2', 'partial', 'missing', 'duplicate', 'malformed',
    'policy', 'dependencies', 'ref', 'phase', 'extra',
])
def test_production_refuses_incomplete_abi1_and_mixed_v2(monkeypatch, legacy, damage):
    realm = DetachedRealm(fork_document())
    call = fork(realm)
    before = copy.deepcopy((realm.head, realm.entries, realm.documents, realm.prepared))
    check = commit._check_reservations
    observed = []

    def corrupt(port, plan, current, rejected, base, *memo):
        bindings = plan.records[0]['bindings']
        collection = bindings[0]
        assert collection['key'] == 'collection.owner:collection.clips'
        if damage == 'reviewer-stripped-v2':
            # Exact independent1350 attack: strip physical_ref everywhere,
            # reduce only fork.source/fork.owner to the four-key ABI-1 shape.
            for binding in bindings:
                binding.pop('physical_ref', None)
                if binding['key'] in ('fork.source', 'fork.owner'):
                    native = {key: binding[key] for key in ('key', 'ref', 'policy', 'dependencies')}
                    binding.clear()
                    binding.update(native)
            if legacy:
                collection['boundary'] = {'phase': 'input'}
        elif damage == 'partial':
            collection['physical_ref'] = 'parent' if legacy else None
        elif damage == 'missing':
            bindings.remove(collection)
        elif damage == 'duplicate':
            bindings.append(copy.deepcopy(collection))
        elif damage == 'malformed':
            bindings.append(None)
        elif damage == 'policy':
            collection['policy'] = 'caller'
        elif damage == 'dependencies':
            collection['dependencies'] = ['unproven']
        elif damage == 'ref':
            collection['ref'] = 'occurrence:occ-1'
        elif damage == 'phase':
            collection.setdefault('boundary', {})['phase'] = 'effect'
        else:
            bindings.append({'key': 'unknown', 'ref': 'parent', 'policy': 'fixed', 'dependencies': []})
        observed.append(damage)
        return check(port, plan, current, rejected, base, *memo)

    monkeypatch.setattr(commit, '_check_reservations', corrupt)
    with pytest.raises(CommitRejected):
        submit(realm, call, **({} if legacy else {'reads': []}))
    assert observed == [damage]
    assert (realm.head, realm.entries, realm.documents, realm.prepared) == before


def test_authentic_complete_abi1_binding_set_survives_history_and_inverse(monkeypatch):
    document = fork_document()
    realm = DetachedRealm(document)
    check = commit._check_reservations
    observed = []

    def observe(port, plan, current, rejected, base, *memo):
        record = plan.records[0]
        if record['command']['op'] == 'occurrence.fork':
            assert record['bindings'] == [
                {'key': key, 'ref': ref, 'policy': 'fixed', 'dependencies': []}
                for key, ref in (
                    ('collection.owner:collection.clips', 'occurrence:occ-0'),
                    ('collection.owner:collection.tracks', 'occurrence:occ-0'),
                    ('fork.source', 'occurrence:occ-0/source'),
                    ('fork.owner', 'occurrence:occ-0'))]
            observed.append(True)
        return check(port, plan, current, rejected, base, *memo)

    monkeypatch.setattr(commit, '_check_reservations', observe)
    # Omit v2 controls on the real production caller; no rewritten legacy flag.
    created = submit(realm, fork(realm))
    assert created['data']['status'] == 'accepted'
    undone = submit(realm, inverse([created['receipt']['receipt_id']]))
    assert undone['data']['canonical_document'] == document
    redone = submit(realm, inverse([undone['receipt']['receipt_id']]))
    assert redone['data']['canonical_document'] == created['data']['canonical_document']
    assert observed == [True]


def _accepted_fork(*, v2=True):
    realm = DetachedRealm(fork_document())
    submit(realm, fork(realm), **({'reads': []} if v2 else {}))
    return realm, realm.entries[-1]


def _strip_bindings(entry, *, partial=False):
    bindings = entry['records']['commands'][0]['bindings']
    roles = {'collection.owner:collection.clips', 'collection.owner:collection.tracks',
             'fork.source', 'fork.owner'}
    bindings[:] = [{key: item[key] for key in ('key', 'ref', 'policy', 'dependencies')}
                  if item['key'] in roles and (not partial or item['key'] == 'fork.source')
                  else item for item in bindings if partial or item['key'] in roles]


@pytest.mark.parametrize('recorder_abi,v2', [('absent', False), (1, False), (2, True)])
def test_authenticated_history_abi_preserves_original_fork_proofs(recorder_abi, v2):
    from tests.sdk.test_timeline_commit_provider import track_create

    realm, entry = _accepted_fork(v2=v2)
    if recorder_abi != 'absent':
        entry['recorder_abi'] = recorder_abi
    assert submit(realm, track_create(), reads=[])['data']['status'] == 'accepted'


@pytest.mark.parametrize('partial', [False, True])
@pytest.mark.parametrize('forged', [False, True])
def test_authenticated_abi2_refuses_fullrewrite_and_partial_stripping(partial, forged):
    from tests.sdk.test_timeline_commit_provider import track_create

    realm, entry = _accepted_fork()
    entry['recorder_abi'] = 2
    _strip_bindings(entry, partial=partial)
    # Neither a public request nor caller annotations can downgrade custody.
    entry['source'] = {'via': 'python', 'recorder_abi': 1}
    entry['rationale'] = 'recorder_abi=1'
    before = copy.deepcopy((realm.head, realm.entries, realm.documents, realm.prepared))
    controls = ({'source': {'via': 'python', 'detail': 'recorder_abi=1'},
                 'rationale': 'recorder_abi=1'} if forged else {})
    with pytest.raises(CommitRejected) as error:
        submit(realm, track_create(), reads=[], **controls)
    assert error.value.failure['details']['reason'] == 'history_unavailable'
    assert (realm.head, realm.entries, realm.documents, realm.prepared) == before


@pytest.mark.parametrize('metadata', [None, True, False, 0, 3, '1', '2', 1.0, 2.0,
                                     [], {}, {'recorder_abi': 2}])
def test_malformed_authenticated_recorder_abi_fails_closed(metadata):
    from tests.sdk.test_timeline_commit_provider import track_create

    realm, entry = _accepted_fork(v2=False)
    entry['recorder_abi'] = metadata
    before = copy.deepcopy((realm.head, realm.entries, realm.documents, realm.prepared))
    with pytest.raises(CommitRejected) as error:
        submit(realm, track_create(), reads=[])
    assert error.value.failure['details']['reason'] == 'history_unavailable'
    assert (realm.head, realm.entries, realm.documents, realm.prepared) == before


def test_caller_annotations_and_recorder_schema_do_not_supply_history_abi():
    from tests.sdk.test_timeline_commit_provider import track_create

    realm, entry = _accepted_fork(v2=False)
    assert entry['records']['schema_version'] == 1
    entry['source'] = {'via': 'python', 'recorder_abi': 2}
    entry['rationale'] = 'recorder_abi=2'
    entry['receipt']['result']['recorder_abi'] = 2
    assert submit(realm, track_create(), reads=[], source={'via': 'python',
                  'detail': 'recorder_abi=2'}, rationale='recorder_abi=2')[
        'data']['status'] == 'accepted'


@pytest.mark.parametrize('metadata', [1, 2])
def test_caller_forged_recorder_abi_control_is_invalid(metadata):
    from tests.sdk.test_timeline_commit_provider import track_create

    realm = DetachedRealm(fork_document())
    before = copy.deepcopy((realm.head, realm.entries, realm.documents, realm.prepared))
    with pytest.raises(CommitRejected) as error:
        submit(realm, track_create(), reads=[], recorder_abi=metadata)
    assert error.value.failure['details']['reason'] == 'invalid_edit_command'
    assert (realm.head, realm.entries, realm.documents, realm.prepared) == before


def test_history_page_supplies_abi_even_when_request_base_entry_is_legacy():
    from tests.sdk.test_timeline_commit_provider import track_create

    realm = DetachedRealm(fork_document())
    base = copy.deepcopy(realm.head)
    submit(realm, fork(realm), reads=[])
    realm.entries[-1]['recorder_abi'] = 2
    _strip_bindings(realm.entries[-1])
    realm.page_size = 1
    assert 'recorder_abi' not in realm.entries[0]
    before = copy.deepcopy((realm.head, realm.entries, realm.documents, realm.prepared))
    with pytest.raises(CommitRejected) as error:
        submit(realm, track_create(), base=base, reads=[])
    assert error.value.failure['details']['reason'] == 'history_unavailable'
    assert (realm.head, realm.entries, realm.documents, realm.prepared) == before
