"""Provider-side completion of Runtime's existing timeline preview."""
from __future__ import annotations

import copy


def prepared_records(plan, *, undo_of, restored_from):
    """Add v2 metadata to the existing authenticated recorder, when available."""
    records = {
        "schema_version": 1,
        "commands": copy.deepcopy(plan.records),
        "undo_of": copy.deepcopy(undo_of),
        "restored_from": copy.deepcopy(restored_from),
    }
    # These attributes are supplied by R1.  Keeping the fallback allows the
    # legacy provider ABI and its historical tests to remain unchanged until
    # the v2 schema is adopted by Runtime.
    for key in ("label", "steps", "merge_mode"):
        value = getattr(plan, key, None)
        if value is not None:
            records[key] = copy.deepcopy(value)
    return records


_PARENT_SCOPE = 'parent'
"""The one image and address space a batch that needs no proof may touch."""


def _parent_scoped(value):
    """Whether one reference names the parent timeline or something inside it."""
    return value == _PARENT_SCOPE or (isinstance(value, str) and value.startswith(_PARENT_SCOPE + '/'))


def _binds_only_the_parent(binding):
    """Whether one recorded binding proves the batch touched nothing but the parent.

    Any other image or address — ``shot-revision:``, ``internal-revision:``,
    ``occurrence:``, ``timeline`` — is a shot or internal-timeline dependency
    whose proof Runtime may require, in any command and in either phase.
    """
    if binding.get('key') == 'commit.materialization':
        return False
    return _parent_scoped(binding.get('physical_ref')) and _parent_scoped(binding.get('ref'))


def private_capture_is_unnecessary(prepared, base, replay_bindings):
    """Whether Runtime's no-capture validation must accept this exact batch.

    Runtime keeps a sequential proof mandatory only for the moved-head
    staged-alias case (``sequential_proof_required``): a binding that names a
    physical shot or internal revision outside the evaluated head's images. Only
    a batch that stays on the evaluated head and touches nothing but the parent
    — no staged dependency, replay binding, inverse or restore, and no shot,
    occurrence or internal-timeline binding in any command or phase — can never
    reach that case; carrying the original/landing execution would only repeat
    the whole closure into the retained history row.
    """
    if replay_bindings:
        return False
    if prepared['expected_head'] != base:
        return False
    records = prepared['records']
    if (records.get('undo_of') or records.get('undo_steps')
            or records.get('restored_from') is not None):
        return False
    return all(_binds_only_the_parent(binding)
               for record in records.get('commands') or ()
               for binding in record.get('bindings') or ())


def capture_sequential_execution(port, context, original, plan, replay_bindings, prepared):
    """Carry generated original/landing execution to the request-scoped port."""
    from ._command_state import CommandError
    from .commit import _digest

    boundaries = getattr(original, '_sequential_execution', [])
    if not boundaries:
        return
    base = {'revision_id': context['request']['base_revision_id'],
            'publication_id': context['request']['base_publication_id']}
    staged = [binding for record in original.records for binding in record['bindings']
              if binding.get('key') == 'commit.materialization']
    required = prepared['expected_head'] != base and any(
        source['successor'] == binding.get('physical_ref')
        and source['boundary']['command_ordinal'] < record['ordinal']
        for source in staged
        for record in original.records for binding in record['bindings']
        if binding.get('key') == 'commit.read' or binding.get('key', '').startswith('doc.patch:'))
    capture = getattr(port, 'capture_sequential_execution', None)
    if not callable(capture):
        if required:
            raise CommandError('Runtime port cannot authenticate original sequential execution',
                               kind='sequential_proof_unavailable')
        return
    if not required and private_capture_is_unnecessary(prepared, base, replay_bindings):
        return

    def source(value):
        if isinstance(value, str):
            return value
        step_id, previous, owner, owners = value
        return {'step_id': step_id, 'source': source(previous), 'owner': owner,
                'owners': copy.deepcopy(owners)}

    bindings = []
    for key, value in replay_bindings.items():
        if len(key) == 2:
            item = {'command_ordinal': key[0], 'kind': 'patch', 'change_ordinal': key[1]}
        else:
            ordinal, _, ref, path, phase = key
            def read_binding(executed):
                return next(binding for binding in executed.records[ordinal]['bindings']
                            if binding.get('key') == 'commit.read' and binding['ref'] == ref
                            and tuple(binding['path']) == path
                            and binding['boundary']['phase'] == phase)

            # Reads retain their complete execution captures. The replay map
            # indexes only physical turnover, including staged step outputs.
            if read_binding(original)['physical_ref'] == read_binding(plan)['physical_ref']:
                continue
            item = {'command_ordinal': ordinal, 'kind': 'read', 'ref': ref,
                    'path': list(path), 'phase': phase}
        bindings.append({**item, 'source': source(value)})

    def execution(executed, head):
        records = prepared_records(executed, undo_of=prepared['records']['undo_of'],
                                   restored_from=prepared['records']['restored_from'])
        records['undo_steps'] = copy.deepcopy(prepared['records']['undo_steps'])
        return {'evaluated_head': copy.deepcopy(head),
                'commands': copy.deepcopy(getattr(executed, '_sequential_execution', [])),
                'records': records}

    capture(copy.deepcopy({
        'schema_version': 1, 'context': context,
        'original': execution(original, base),
        'landing': execution(plan, prepared['expected_head']),
        'replay_bindings': bindings, 'prepared_digest': _digest(prepared),
    }))


_ENTITY_KINDS = {"clip", "track", "occurrence", "shot", "asset"}
_SCOPED_KINDS = {"clip", "track", "asset", "shot", "occurrence"}
_COLLECTION_PATHS = {"clips", "tracks", "occurrences", "items", "assets", "pools", "audio", "effects"}


def _entity_id(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith(("id:", "occurrence_id:")):
        return value.partition(":")[2] or None
    kind, sep, identity = value.rsplit("/", 1)[-1].partition(":")
    if sep and kind in _ENTITY_KINDS and identity:
        return identity
    return None


def _member_id(value):
    entity = _entity_id(value)
    if entity is not None:
        return entity
    if isinstance(value, str) and value and "/" not in value and ":" not in value:
        return value
    return None


def _scoped_entities(ref, path):
    result = []
    if isinstance(ref, str):
        kind, sep, identity = ref.rsplit("/", 1)[-1].partition(":")
        if sep and kind in _SCOPED_KINDS and identity:
            result.append(identity)
    for token in path or []:
        if isinstance(token, str) and token.startswith(("id:", "occurrence_id:")):
            identity = token.partition(":")[2]
            if identity and identity not in result:
                result.append(identity)
    return result


def _row_id(row):
    if isinstance(row, dict):
        for key in ("id", "item_id", "occurrence_id"):
            if isinstance(row.get(key), str) and row[key]:
                return row[key]
    return None


def _is_collection_path(path):
    if not path or not isinstance(path[-1], str) or path[-1] not in _COLLECTION_PATHS:
        return False
    return not any(isinstance(token, str) and token.startswith(("id:", "occurrence_id:"))
                   for token in path)


def _collection_changes(before, after):
    """Return (changed ids, attributable) for a whole-collection rewrite.

    Compares row identity, row content and row order.  ``attributable`` is
    False when rows cannot be keyed by id, so the caller must not let the
    write vanish.
    """
    if before == after:
        return [], True
    if not isinstance(before, list) or not isinstance(after, list):
        return [], False
    old_ids = [_row_id(row) for row in before]
    new_ids = [_row_id(row) for row in after]
    if (None in old_ids or None in new_ids
            or len(set(old_ids)) != len(old_ids) or len(set(new_ids)) != len(new_ids)):
        return [], False
    changed = [i for i in old_ids if i not in new_ids]
    changed.extend(i for i in new_ids if i not in old_ids)
    old_rows = dict(zip(old_ids, before))
    new_rows = dict(zip(new_ids, after))
    common_old = [i for i in old_ids if i in new_rows]
    common_new = [i for i in new_ids if i in old_rows]
    for position, identity in enumerate(common_new):
        if old_rows[identity] != new_rows[identity] or common_old[position] != identity:
            changed.append(identity)
    return changed, True


def _raw_site(ref, path):
    return "/".join(str(part) for part in [ref if isinstance(ref, str) else "?", *(path or [])])


def _state_value(state):
    if isinstance(state, dict) and state.get("state") == "present":
        return state.get("value")
    return []


def edit_scope(prepared):
    """Distinguish entities an edit writes from ones it only asserts about.

    Hard rule: a written entity is never reported as assertion-only and never
    vanishes.  Writes that cannot be attributed to an entity id are listed in
    ``unattributed`` (raw ref/path) and make ``complete`` false.  An empty
    ``targets`` with ``complete`` true means nothing was touched.
    """
    records = prepared.get("records") if isinstance(prepared, dict) else None
    if not isinstance(records, dict):
        return {"targets": [], "assertions": [], "unattributed": [], "complete": True}
    targets, assertions, unattributed = [], [], []

    def add(bucket, identity):
        if identity and identity not in bucket:
            bucket.append(identity)

    def collection(ref, path, before, after, presence_changed=False):
        changed, ok = _collection_changes(before, after)
        if presence_changed:
            # absent <-> present([]) changes no rows but is still a write.
            scalar(ref, path)
        for identity in changed:
            add(targets, identity)
        if not ok:
            add(unattributed, _raw_site(ref, path))

    def scalar(ref, path):
        found = _scoped_entities(ref, path)
        for identity in found:
            add(targets, identity)
        if not found:
            add(unattributed, _raw_site(ref, path))

    def add_change(change):
        if not isinstance(change, dict):
            return
        path = change.get("path") or []
        ref = change.get("ref")
        op = change.get("op")
        if isinstance(op, str) and op.startswith("list."):
            identity = change.get("id") if isinstance(change.get("id"), str) else None
            if identity:
                add(targets, identity)
                for member in change.get("order_before") or []:
                    add(assertions, _member_id(member))
            else:
                add(unattributed, _raw_site(ref, path))
            return
        if op == "set" and _is_collection_path(path):
            before = change.get("before")
            was_present = isinstance(before, dict) and before.get("state") == "present"
            collection(ref, path, _state_value(before), change.get("value"),
                       presence_changed=not was_present)
            return
        scalar(ref, path)

    def add_write(write):
        if not isinstance(write, dict):
            return
        path = write.get("path") or []
        if _is_collection_path(path):
            states = [(w.get("state") if isinstance(w, dict) else None)
                      for w in (write.get("before"), write.get("after"))]
            collection(write.get("ref"), path,
                       _state_value(write.get("before")), _state_value(write.get("after")),
                       presence_changed=states[0] != states[1])
            return
        scalar(write.get("ref"), path)

    def add_assertion_site(ref, path):
        for identity in _scoped_entities(ref, path):
            add(assertions, identity)

    for step in records.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for change in step.get("patch") or []:
            add_change(change)
        for dependency in step.get("dependencies") or []:
            if not isinstance(dependency, dict):
                continue
            if dependency.get("kind") == "collection":
                for member in [*(dependency.get("members") or []), *(dependency.get("order") or [])]:
                    add(assertions, _member_id(member))
            else:
                add_assertion_site(dependency.get("ref"), dependency.get("path") or [])
    for record in records.get("commands") or []:
        if not isinstance(record, dict):
            continue
        command = record.get("command") if isinstance(record.get("command"), dict) else {}
        for ref in [command.get("select"), *(command.get("resolved") or [])]:
            add(targets, _entity_id(ref))
        for ref in command.get("created") or []:
            add(targets, _entity_id(ref))
        for change in (command.get("args") or {}).get("changes") or []:
            add_change(change)
        for write in [*(record.get("writes") or []), *(record.get("derived_writes") or [])]:
            add_write(write)
        for read in record.get("reads") or []:
            if isinstance(read, dict):
                add_assertion_site(read.get("ref"), read.get("path") or [])
        for selection in record.get("selections") or []:
            if isinstance(selection, dict):
                for field in ("members", "order", "boundaries"):
                    for member in selection.get(field) or []:
                        add(assertions, _member_id(member))
    return {"targets": targets,
            "assertions": [identity for identity in assertions if identity not in targets],
            "unattributed": unattributed,
            "complete": not unattributed}


_SUMMARY_LIMIT = 8


def _capped(items):
    shown = ", ".join(items[:_SUMMARY_LIMIT])
    extra = len(items) - _SUMMARY_LIMIT
    return shown + (f" and {extra} more" if extra > 0 else "")


def scope_summary(scope):
    """Short human-readable preflight; the structured ``scope`` is the contract."""
    parts = []
    if scope.get("targets"):
        parts.append("This change touches exactly: " + _capped(scope["targets"]) + ".")
    if scope.get("unattributed"):
        parts.append("Also writes unattributed sites: " + _capped(scope["unattributed"]) + ".")
    if scope.get("assertions"):
        parts.append("Wider assertions only (not changed): " + _capped(scope["assertions"]) + ".")
    return " ".join(parts) or "This change touches no entities."


def complete_preview(result, prepared, request, evaluated_head):
    """Expose the landing head and authoritative v2 candidate metadata.

    The Runtime port remains the authority and performs all guarded preview
    validation.  This only projects metadata already sealed in ``prepared``;
    it never synthesizes a client-side candidate or writes durable state.
    """
    result = copy.deepcopy(result)
    data = result.get("data")
    if not isinstance(data, dict):
        return result
    data.setdefault("evaluated_head", copy.deepcopy(evaluated_head))
    data.setdefault("base_revision_id", request["base_revision_id"])
    data.setdefault("base_publication_id", request["base_publication_id"])
    records = prepared.get("records", {})
    for key in ("steps", "merge_mode", "label"):
        if key in records:
            data[key] = copy.deepcopy(records[key])
    scope = edit_scope(prepared)
    data.setdefault("scope", scope)
    data.setdefault("scope_summary", scope_summary(data["scope"]))
    base = {"revision_id": request["base_revision_id"],
            "publication_id": request["base_publication_id"]}
    data.setdefault("would_status", "accepted" if evaluated_head == base else "merged")
    result["receipt"] = None
    return result
