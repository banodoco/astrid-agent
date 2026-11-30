"""Replay Row 4 writer and App provider mutations through the native witnesses.

Run from the repository root with the Row 4 environment and network isolation:
python -m tests.editing_conformance.app_open.mutation_matrix --output matrix.json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import asdict, dataclass
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import traceback

import pytest

from astrid.sdk.timeline import commands, store
from tests import conftest
from tests.editing_conformance import test_agent_writes_open_in_app as harness


# Preserve the original covered census even if a row is later downgraded.
BASELINE_COVERED = (
    'doc.patch', 'text-binding.set', 'timeline.duplicate',
    'timeline.restructure', 'clip.anchor', 'occurrence.create',
    'clip.move', 'placement.move', 'occurrence.delete',
    'placement.create', 'placement.unplace', 'shot.pool',
    'occurrence.duplicate', 'occurrence.fork', 'occurrence.place-shared',
    'clip.delete', 'occurrence.add-media', 'occurrence.swap-media',
    'clip.swap-media', 'clip.set', 'clip.set-element',
    'clip.add', 'clip.trim', 'clip.split',
    'shot.set', 'clip.set-params', 'clip.add-media',
    'clip.duplicate-media', 'timeline.inverse', 'timeline.restore',
)
COPY_TARGETS = {
    'timeline.duplicate': 'copy-A', 'occurrence.duplicate': 'copy-shot',
    'occurrence.fork': 'fork-shot',
}
NEW_PLACEMENTS = {'occurrence.create': 'fixture-born-occ', 'occurrence.place-shared': 'shared-occ'}
CHILD_MEDIA = {
    'occurrence.add-media', 'occurrence.swap-media', 'placement.create',
    'placement.unplace', 'shot.pool',
}
NEW_PARENT_CLIPS = {
    'clip.add': 'extra-image', 'clip.add-media': 'extra-video',
    'clip.duplicate-media': 'video-copy',
}
WRITER_MUTATIONS = (
    'no-op', 'drop-shot-and-placement', 'empty-copy', 'remove-all-placements',
    'missing-registry', 'dangling-alias', 'dangling-generation', 'missing-transcript',
    'wrong-start', 'wrong-to', 'wrong-hold', 'wrong-anchor-position',
)
PROVIDER_UNREPRESENTABLE = {
    'drop-shot-and-placement': 'individual provider seeds omit shot and placement topology',
    'remove-all-placements': 'individual provider seeds omit placement topology',
    'missing-transcript': 'provider seeds omit source_mapping and pinned documents',
}



@dataclass(frozen=True)
class Cell:
    operation: str
    stage: str
    mutation: str
    status: str
    reason: str = ''


def parent_clip_lists(parent):
    config_clips = parent.get('config', {}).get('clips', [])
    actual = parent.get('clips') or config_clips
    return actual, config_clips


def writer_holders(bundle):
    yield 'provider.json', bundle['parent'], parent_clip_lists(bundle['parent'])[0]
    for shot_id, shot in bundle['shots'].items():
        child = shot['internal_timeline']
        yield f'child-{shot_id}.json', child, child['clips']


def provider_holders(seeds):
    for name, seed in seeds.items():
        yield name, seed, seed['config']['clips']


def mutate_media(operation, mutation, holders):
    # Prefer the edited clip/selection. Use a retained fixture clip when the
    # operation does not change media or has no field of the requested kind.
    preferred = NEW_PARENT_CLIPS.get(operation, 'video')
    if operation in CHILD_MEDIA:
        preferred = 'placed-image'
    preferred_alias = 'replacement-image' if operation == 'occurrence.swap-media' else preferred
    if operation == 'clip.swap-media':
        preferred_alias = 'replacement-video'
    if operation == 'clip.duplicate-media':
        preferred_alias = 'replacement-video'
    entries = [
        (name, asset, value, holder['registry']['assets'])
        for name, holder, _ in holders
        for asset, value in holder.get('registry', {}).get('assets', {}).items()
    ]
    clips = [(name, clip) for name, _, rows in holders for clip in rows]
    if mutation == 'dangling-generation':
        options = [row for row in entries if 'generationId' in row[2]]
        if not options:
            return None, 'fixture has no generation-bearing registry entry'
        name, _, entry, _ = min(options, key=lambda row: row[1] != preferred_alias)
        entry['generationId'] = 'nonexistent-generation'
        return name, ''
    if mutation == 'missing-registry':
        references = {(name, clip.get('asset')) for name, clip in clips}
        options = [row for row in entries if row[:2] in references]
        if not options:
            return None, 'fixture has no registry entry referenced by a clip'
        name, alias, _, registry = min(options, key=lambda row: row[1] != preferred_alias)
        del registry[alias]
        return name, ''
    if mutation == 'dangling-alias':
        field, options = 'asset', [item for item in clips if item[1].get('asset')]
    else:
        field = {'wrong-start': 'at', 'wrong-to': 'to', 'wrong-hold': 'hold',
                 'wrong-anchor-position': 'at'}[mutation]
        options = [item for item in clips if isinstance(item[1].get(field), (int, float))]
        if mutation == 'wrong-anchor-position':
            # N7 is intentionally scoped to clips carrying a pinned word anchor.
            # Authored word expressions (for example `on`, `until`, or `for`)
            # are not the target of this mutation characterization.
            options = [
                item for item in options
                if isinstance(item[1].get('app', {}).get('astrid', {}).get('word_anchors'), dict)
                and bool(item[1]['app']['astrid']['word_anchors'])
            ]
    if not options:
        return None, f'fixture has no applicable clip field {field}'
    name, clip = min(options, key=lambda item: item[1]['id'] != preferred)
    if mutation == 'dangling-alias':
        clip[field] = 'nonexistent-asset'
    elif mutation == 'wrong-anchor-position':
        clip[field] += 1
    elif mutation == 'wrong-start':
        clip[field] += 0.25
    else:
        left = (clip.get('from') or 0) if field == 'to' else 0
        clip[field] = (clip[field] + left) / 2
    return name, ''


def mutate_writer(operation, mutation, baseline, original):
    bundle = deepcopy(baseline)
    if mutation == 'no-op':
        return deepcopy(original), ''
    if mutation == 'drop-shot-and-placement':
        if not bundle['placements']:
            return None, 'writer produced no placements'
        target = bundle['placements'][-1]['shot_id']
        del bundle['shots'][target]
        bundle['placements'] = [row for row in bundle['placements'] if row['shot_id'] != target]
    elif mutation == 'empty-copy':
        target = COPY_TARGETS.get(operation)
        if target is None:
            return None, 'operation does not create a copied child; restructure chapters are derived'
        bundle['shots'][target]['internal_timeline']['clips'].clear()
    elif mutation == 'remove-all-placements':
        if not bundle['placements']:
            return None, 'writer produced no placements'
        bundle['placements'].clear()
    elif mutation == 'missing-transcript':
        documents = bundle.get('source_mapping', {}).get('pinned_documents', [])
        remaining = [row for row in documents if row['document'].get('kind') != 'media.transcript']
        if len(remaining) == len(documents):
            return None, 'fixture carries no pinned transcript document'
        bundle['source_mapping']['pinned_documents'] = remaining
    elif mutation == 'wrong-start' and operation in NEW_PLACEMENTS:
        placement = next(row for row in bundle['placements']
                         if row['occurrence_id'] == NEW_PLACEMENTS[operation])
        placement['placement']['start_ms'] = 0
    else:
        name, reason = mutate_media(operation, mutation, list(writer_holders(bundle)))
        if name is None:
            return None, reason
        # The serializer consumes the effective parent clips. Keep its mirror
        # consistent so the intended corruption reaches the witness.
        if name == 'provider.json' and mutation.startswith(('wrong-', 'dangling-alias')):
            parent = bundle['parent']
            actual, mirror = parent_clip_lists(parent)
            if mirror and actual is not mirror:
                parent['config']['clips'] = deepcopy(actual)
    return bundle, ''


def original_provider(original, seeds, command, copy_source=None):
    """Find one complete pre-edit seed whose corresponding App input changed."""
    operation, args = command['op'], command['args']
    candidates = []
    if operation in ('occurrence.duplicate', 'occurrence.fork'):
        occurrence_id = command['select'].removeprefix('occurrence:')
        source_id = next(row['shot_id'] for row in original['placements']
                         if row['occurrence_id'] == occurrence_id)
        copies = {source_id: args['shot_id']}
        copy_source = original
    elif operation == 'timeline.duplicate':
        copies = args['shots']
    else:
        copies = {}

    for source_id, target_id in copies.items():
        child = copy_source['shots'][source_id]['internal_timeline']
        candidates.append((f'child-{target_id}.json', child, child['registry']))

    source = copy_source if operation == 'timeline.duplicate' else original
    parent = source['parent']
    clips, _ = parent_clip_lists(parent)
    config = {**parent.get('config', {}), 'clips': clips}
    parents = ('provider.json', 'provider-parent.json')
    candidates.extend((name, config, parent['registry']) for name in parents if name in seeds)
    for shot_id, shot in original['shots'].items():
        child = shot['internal_timeline']
        names = [f'child-{shot_id}.json', f'provider-{shot_id}.json']
        if shot_id == 'A':
            names.append('child-provider.json')
        candidates.extend((name, child, child['registry']) for name in names if name in seeds)
    for name, cfg, registry in candidates:
        if cfg.get('bundle') is None:
            continue
        seed = {'config': cfg, 'registry': registry, 'bundle': cfg['bundle']}
        # The mapped comparison excludes serializer-derived clip annotations.
        # Do not count an annotation-only difference as an applicable no-op.
        def compared_seed(value):
            value = deepcopy(value)
            for clip in value['config'].get('clips', []):
                clip.pop('_timeline', None)
            return value
        if compared_seed(seed) != compared_seed(seeds[name]):
            return (name, seed), ''
    if copies:
        return None, 'saved App seeds match their source seeds; the copy IDs live outside provider inputs'
    return None, 'operation has no changed App seed with a complete pre-edit counterpart'


def run_operation(operation, workspace, runner=subprocess.run):
    cells = []
    observed = {}
    seeds = {}
    opened = {}
    media = {}
    app_open = harness.open_bundle
    real_execute = commands.execute
    restructure = operation == 'timeline.restructure'
    test = harness.test_native_restructure_saved_app_loader if restructure else harness.test_native_three_media_saved_loader

    def execute(original, calls, *args, **kwargs):
        caller = sys._getframe(1)
        direct = caller.f_code is test.__code__ and calls[0]['op'] == operation
        before = deepcopy(original) if direct else None
        copy_source = deepcopy(caller.f_locals['source_bundle']) if direct and operation == 'timeline.duplicate' else None
        plan = real_execute(original, calls, *args, **kwargs)
        if direct:
            observed.update(original=before, bundle=deepcopy(plan.bundle),
                            command=deepcopy(calls[0]), copy_source=copy_source)
            if writer is not None:
                plan.bundle.clear()
                plan.bundle.update(deepcopy(writer))
                applied.append('writer')
        return plan

    def run(argv, *args, **kwargs):
        if 'astrid_runtime' in argv or Path(argv[0]).name == 'astrid-runtime':
            raise RuntimeError('the offline mutation matrix must not start Runtime')
        if argv[0] != 'ffmpeg':
            return runner(argv, *args, **kwargs)
        key = tuple(argv)
        if key not in media or not Path(argv[-1]).exists():
            media[key] = runner(argv, *args, **kwargs)
        return media[key]

    def open_bundle(path, draft=None):
        data = json.loads(path.read_text())
        name = path.name
        if provider is not None and name == provider[0] and not applied:
            data = provider[1]
            path.write_text(json.dumps(data))
            applied.append('provider')
        elif (name == 'provider.json' or name == 'child-provider.json'
              or name.startswith(('child-', 'provider-'))):
            seeds[name] = data
        key = (path.name, json.dumps(data, sort_keys=True), Path(draft).read_bytes() if draft is not None else None)
        if key not in opened:
            opened[key] = app_open(path, draft) if draft is not None else app_open(path)
        return opened[key]

    writer = provider = None
    applied = []

    def call():
        # These are the same isolated state and input registries as an ordinary
        # App-lane pytest case. Retain fixture media separately for App caching.
        with (TemporaryDirectory(prefix='state-', dir=workspace) as state,
              pytest.MonkeyPatch.context() as patch,
              redirect_stdout(StringIO()),
              contextmanager(conftest._sandboxed_home_and_projects.__wrapped__)(Path(state), patch),
              contextmanager(conftest.generation_settings_store.__wrapped__)(),
              contextmanager(conftest._editing_motion_pack.__wrapped__)(
                  SimpleNamespace(path=Path(harness.__file__)), patch)):
            harness.network_and_preflight.__wrapped__(patch)
            patch.setattr(commands, 'execute', execute)
            # A dangling alias has no offline source duration. Draft reflow
            # otherwise consults Runtime when registry metadata is absent.
            patch.setattr(store, 'media_seconds', lambda *args, **kwargs: None)
            patch.setattr(harness, 'open_bundle', open_bundle)
            patch.setattr(subprocess, 'run', run)
            if restructure:
                test(workspace)
            else:
                test(operation, workspace, patch)

    try:
        call()
        original, bundle = observed['original'], observed['bundle']
    except (Exception, pytest.fail.Exception, pytest.skip.Exception) as exc:
        return [Cell(operation, 'baseline', 'unmutated', 'error', repr(exc))]
    baseline_seeds = deepcopy(seeds)

    def score(stage, mutation):
        try:
            call()
        except (Exception, pytest.fail.Exception, pytest.skip.Exception) as exc:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            detail = f'{Path(frame.filename).name}:{frame.lineno}: {type(exc).__name__} {exc}'
            source = Path(frame.filename)
            witness = source == Path(harness.__file__) or source.name == 'expectations.py'
            if applied and witness and isinstance(exc, AssertionError):
                return Cell(operation, stage, mutation, 'rejected', detail)
            return Cell(operation, stage, mutation, 'error', detail)
        if not applied:
            return Cell(operation, stage, mutation, 'error', 'mutation did not reach witness')
        return Cell(operation, stage, mutation, 'accepted', 'mutated witness passed')

    for mutation in WRITER_MUTATIONS:
        writer, reason = mutate_writer(operation, mutation, bundle, original)
        applied.clear()
        if writer is None:
            cells.append(Cell(operation, 'writer', mutation, 'n/a', reason))
        elif writer == bundle:
            cells.append(Cell(operation, 'writer', mutation, 'error', 'mutation did not change output'))
        else:
            cells.append(score('writer', mutation))
    writer = None

    for mutation in WRITER_MUTATIONS:
        applied.clear()
        if mutation in PROVIDER_UNREPRESENTABLE:
            cells.append(Cell(operation, 'provider', mutation, 'n/a',
                              PROVIDER_UNREPRESENTABLE[mutation]))
            continue
        if mutation == 'no-op':
            provider, reason = original_provider(
                original, baseline_seeds, observed['command'], observed['copy_source'])
        elif mutation == 'empty-copy':
            target = COPY_TARGETS.get(operation)
            if target is None:
                cells.append(Cell(operation, 'provider', mutation, 'n/a',
                                  'operation does not create a copied child; restructure chapters are derived'))
                continue
            name = f'child-{target}.json'
            if name not in baseline_seeds:
                cells.append(Cell(operation, 'provider', mutation, 'error',
                                  f'copied child provider seed was not captured: {name}'))
                continue
            seed = deepcopy(baseline_seeds[name])
            seed['config']['clips'].clear()
            provider = (name, seed)
            reason = ''
        else:
            changed = deepcopy(baseline_seeds)
            name, reason = mutate_media(operation, mutation, list(provider_holders(changed)))
            provider = (name, changed[name]) if name is not None else None
        if provider is None:
            cells.append(Cell(operation, 'provider', mutation, 'n/a', reason))
        elif provider[1] == baseline_seeds[provider[0]]:
            cells.append(Cell(operation, 'provider', mutation, 'error', 'mutation did not change seed'))
        else:
            cells.append(score('provider', mutation))
    return cells


def operation_results(operation):
    with TemporaryDirectory(prefix='row4-matrix-') as path:
        return run_operation(operation, Path(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--operation', choices=BASELINE_COVERED, action='append')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    operations = tuple(dict.fromkeys(args.operation or BASELINE_COVERED))
    cells = []
    # Persist completed operations even if another operation is slow or the
    # run is interrupted. A partial file never implies that omitted cells ran.
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(operation_results, operation) for operation in operations]
        for future in as_completed(futures):
            results = future.result()
            cells.extend(results)
            report = sorted(cells, key=lambda cell: operations.index(cell.operation))
            pending_output = args.output.with_suffix(args.output.suffix + '.tmp')
            pending_output.write_text(json.dumps([asdict(row) for row in report], indent=2) + '\n')
            pending_output.replace(args.output)
            print(results[0].operation, ', '.join(
                f'{status}={sum(row.status == status for row in results)}'
                for status in ('rejected', 'n/a', 'accepted', 'error')
            ), flush=True)
    return int(any(row.status not in {'rejected', 'n/a'} for row in cells))


if __name__ == '__main__':
    raise SystemExit(main())
