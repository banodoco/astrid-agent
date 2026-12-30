"""Plan 17 PG17-1: one author entry binds two explicit native implementations through pack metadata.

The ``generation.grouped_entries`` point is data-only. An author entry declares the
implementations it binds: each a stable implementation id, a qualified entry reference
and its input bindings. The fixture is a v3 pack outside the checkout, discovered
through ``ASTRID_PACKS_PATH`` exactly as an installed pack is, so the same ordinary
registry validation and entry discovery run here as in production.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation import entries

PACK_MANIFEST = """schema_version: 3
id: short_video_pack
name: Short Video Pack
version: 1.0.0
pack_api: "2.0"
status: active
domain: generation
stability: experimental
support: community
visibility: visible
permissions:
  - id: project_files
    reason: Reads and writes generated video files.
keywords: [short-video]
description: Test-only pack that binds one author entry to two native implementations.
documentation:
  kind: skill
  path: docs/SKILL.md
"""

# The ComfyUI implementation: an ordinary vibecomfy.workflows contribution that declares
# its own ports, so the author entry resolves without loading a workflow graph.
WORKFLOW_CONTRIBUTION = """api: 1
summary: A ComfyUI text-to-video tool that declares its own ports.
example: astrid generate video --entry short_video --prompt p
effects: none
ready_root: ../../workflows
entries:
  - id: short_video
    kind: video
    modes: [t2v]
    bundle: short_video
    needs: []
    inputs:
      - {name: prompt, type: string, required: true}
      - {name: seed, type: integer, required: false}
      - {name: frames, type: integer, required: false}
    binds: {}
    defaults: {}
"""

# One author entry, two explicit native implementations: the ComfyUI contribution above
# and Plan 12 W4's public native entry wan2gp.generate_video.
GROUPED = """api: 1
summary: One author entry that binds a ComfyUI and a native Wan2GP implementation.
example: astrid generate describe --entry short_video
effects: none
entries:
  - id: short_video
    kind: video
    modes: [t2v]
    inputs:
      - {name: prompt, type: string, required: true}
      - {name: seed, type: integer, required: false}
      - {name: frames, type: integer, required: false}
    implementations:
      - id: comfyui
        entry: short_video
        inputs: {prompt: prompt, seed: seed, frames: frames}
      - id: wan2gp
        entry: wan2gp.generate_video
        inputs: {prompt: prompt, seed: seed, frames: frames}
"""

DUPLICATE_ID = GROUPED.replace("      - id: wan2gp\n", "      - id: comfyui\n")
DUPLICATE_TARGET = GROUPED.replace("        entry: wan2gp.generate_video\n", "        entry: short_video\n")
UNRESOLVED_TARGET = GROUPED.replace("        entry: wan2gp.generate_video\n", "        entry: missing.tool\n")
MISMATCHED_INPUT = GROUPED.replace(
    "entry: wan2gp.generate_video\n        inputs: {prompt: prompt, seed: seed, frames: frames}",
    "entry: wan2gp.generate_video\n        inputs: {prompt: prompt, seed: model, frames: frames}")


def _write_pack(root: Path, *, grouped: str) -> Path:
    pack = root / 'short_video_pack'
    (pack / 'docs').mkdir(parents=True, exist_ok=True)
    (pack / 'docs' / 'SKILL.md').write_text('# Short Video Pack\n', encoding='utf-8')
    (pack / 'pack.yaml').write_text(PACK_MANIFEST, encoding='utf-8')
    workflows = pack / 'extensions' / 'vibecomfy.workflows'
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / 'short_video.yaml').write_text(WORKFLOW_CONTRIBUTION, encoding='utf-8')
    grouped_dir = pack / 'extensions' / 'generation.grouped_entries'
    grouped_dir.mkdir(parents=True, exist_ok=True)
    (grouped_dir / 'tools.yaml').write_text(grouped, encoding='utf-8')
    return pack


@pytest.fixture
def pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(registry_module, 'disabled_ids', lambda: frozenset())
    monkeypatch.setenv('ASTRID_PACKS_PATH', str(tmp_path / 'packs'))
    # One discovery scope per test: the pack projections are read once, and again only when a pack changes.
    from astrid.core.pack.discovery import pack_discovery_scope
    with pack_discovery_scope():
        yield tmp_path / 'packs'


def test_two_explicit_bindings(pack: Path) -> None:
    _write_pack(pack, grouped=GROUPED)
    registry = ExtensionRegistry().load()

    # The v3 contribution passes ordinary registry validation, and every prior manifest
    # (the built-in workflow and defaults contributions) still validates unchanged.
    contribution = registry.resolve('generation.grouped_entries', 'tools')
    assert contribution.pack == 'short_video_pack'
    assert registry.problems() == []
    assert {'h3_av.h3', 'generation.transcription'} <= {
        c.id for c in registry.contributions('vibecomfy.workflows')}
    assert {'generation.builtin'} <= {c.id for c in registry.contributions('generation.defaults')}

    rows = entries.grouped_entries(registry=registry)
    assert [(row['id'], row['contribution']) for row in rows] == [('short_video', 'short_video_pack.tools')]

    resolved = entries.resolve_grouped_entry('short_video', registry=registry)
    assert resolved['kind'] == 'video' and resolved['modes'] == ['t2v']
    assert [(port['name'], port['type']) for port in resolved['inputs']] == [
        ('prompt', 'string'), ('seed', 'integer'), ('frames', 'integer')]

    by_id = {implementation['id']: implementation for implementation in resolved['implementations']}
    assert set(by_id) == {'comfyui', 'wan2gp'}
    assert by_id['comfyui']['entry'] == 'short_video'
    assert by_id['comfyui']['engine'] == 'comfyui'
    assert by_id['comfyui']['bindings'] == {'prompt': 'prompt', 'seed': 'seed', 'frames': 'frames'}
    assert by_id['wan2gp']['entry'] == 'wan2gp.generate_video'
    assert by_id['wan2gp']['engine'] == 'wan2gp'
    assert by_id['wan2gp']['bindings'] == {'prompt': 'prompt', 'seed': 'seed', 'frames': 'frames'}


@pytest.mark.parametrize('grouped, match', [
    (DUPLICATE_ID, 'repeats implementation'),
    (DUPLICATE_TARGET, 'binds target'),
    (UNRESOLVED_TARGET, 'cannot resolve target'),
    (MISMATCHED_INPUT, 'binds'),
])
def test_invalid_binding_refused(pack: Path, grouped: str, match: str) -> None:
    _write_pack(pack, grouped=grouped)
    registry = ExtensionRegistry().load()
    with pytest.raises(ValueError, match=match):
        entries.resolve_grouped_entry('short_video', registry=registry)


def test_refusal_carries_a_fix(pack: Path) -> None:
    """A refusal that names a broken binding also names the fix, not only the reason (R1.6).

    An unresolved target and a mismatched binding surface from ``build_selection``; an unsupported
    mode surfaces from ``_selection_mode``. Each is a ``generation_selection_conflict`` that must
    carry actionable advice, which the raw refusal exposes as ``fix``.
    """
    for grouped, mode in ((UNRESOLVED_TARGET, 't2v'), (MISMATCHED_INPUT, 't2v'), (GROUPED, 'bogus')):
        _write_pack(pack, grouped=grouped)
        registry = ExtensionRegistry().load()
        row = entries.grouped_rows_for('short_video', registry=registry)[0]
        with pytest.raises(Exception) as refusal:
            entries.build_selection(row, mode=mode, registry=registry)
        assert refusal.value.code == 'generation_selection_conflict'
        assert refusal.value.fix.strip()


# --- Plan 17 PG17-2: one selection in list, describe, dry run and submission -------------------------

PORTS = """    inputs:
      - {name: prompt, type: string, required: true}
      - {name: seed, type: integer, required: false}
      - {name: frames, type: integer, required: false}
"""


def _pack_manifest(pack_id: str) -> str:
    return PACK_MANIFEST.replace('id: short_video_pack', f'id: {pack_id}').replace(
        'name: Short Video Pack', f'name: {pack_id}')


def _workflows(*ids: str) -> str:
    head = WORKFLOW_CONTRIBUTION.split('entries:')[0]
    rows = ''.join(f"  - id: {name}\n    kind: video\n    modes: [t2v]\n    bundle: {name}\n    needs: []\n{PORTS}"
                   "    binds: {}\n    defaults: {}\n" for name in ids)
    return head + 'entries:\n' + rows


def _tool(tool: str, *implementations: tuple[str, str]) -> str:
    rows = ''.join(f"      - id: {name}\n        entry: {target}\n"
                   "        inputs: {prompt: prompt, seed: seed, frames: frames}\n"
                   for name, target in implementations)
    return ("api: 1\nsummary: A portable tool.\nexample: astrid generate describe --entry " + tool + "\n"
            f"effects: none\nentries:\n  - id: {tool}\n    kind: video\n    modes: [t2v]\n{PORTS}"
            "    implementations:\n" + rows)


def _defaults(tool: str, priority: int) -> str:
    return ("api: 1\nsummary: Offers a default.\nexample: astrid generate defaults\neffects: none\n"
            f"defaults:\n  - {{kind: video, mode: t2v, entry: {tool}, priority: {priority}}}\n")


def _write_extension(pack: Path, point: str, name: str, text: str) -> Path:
    folder = pack / 'extensions' / point
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f'{name}.yaml').write_text(text, encoding='utf-8')
    return folder / f'{name}.yaml'


def _write_owner(root: Path, pack_id: str, *, workflow: str, tool: str = 'portable_video',
                 second: tuple[str, str] | None = None, default: int | None = None) -> Path:
    """One enabled pack: a ComfyUI workflow, a tool that binds it beside Wan2GP, and maybe a default."""
    pack = root / pack_id
    (pack / 'docs').mkdir(parents=True, exist_ok=True)
    (pack / 'docs' / 'SKILL.md').write_text(f'# {pack_id}\n', encoding='utf-8')
    (pack / 'pack.yaml').write_text(_pack_manifest(pack_id), encoding='utf-8')
    workflows = [workflow] + ([second[1]] if second else [])
    _write_extension(pack, 'vibecomfy.workflows', 'workflows', _workflows(*workflows))
    implementations = [('comfyui', workflow), second or ('wan2gp', 'wan2gp.generate_video')]
    _write_extension(pack, 'generation.grouped_entries', 'tools', _tool(tool, *implementations))
    if default is not None:
        _write_extension(pack, 'generation.defaults', 'defaults', _defaults(tool, default))
    return pack


class Provider:
    """Counts every way a request could reach a provider; a dry run and a refusal must leave it at zero."""

    def __init__(self) -> None:
        self.targets: list[dict] = []
        self.invocations = 0

    @property
    def live(self) -> int:
        return sum(1 for call in self.targets if not call['dry_run']) + self.invocations


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    from astrid.sdk.generation import GenerationFacade
    spy = Provider()

    def target(self, **kwargs):
        spy.targets.append(kwargs)
        selection = kwargs.get('_selection')
        return {'dry_run': kwargs['dry_run'], 'entry': {'model': kwargs['model'], 'mode': kwargs['mode'],
                                                       **({'selection': dict(selection)} if selection else {})},
                'inputs': dict(kwargs['inputs'])}

    def invoked(*args, **kwargs):
        spy.invocations += 1
        raise AssertionError('a provider was invoked')

    monkeypatch.setattr(GenerationFacade, '_generate_on_target', target)
    monkeypatch.setattr(GenerationFacade, 'workflow', invoked)
    monkeypatch.setattr(GenerationFacade, '_invoke', invoked)
    return spy


def _sdk_dry_run(**options):
    from astrid.sdk.generation import generate
    return generate.video(prompt='a boat', seed=3, frames=17, dry_run=True, **options)


def _cli_dry_run(capsys, *argv: str):
    from astrid.core.generation import cli
    capsys.readouterr()
    assert cli.main(['video', *argv, '--prompt', 'a boat', '--seed', '3', '--input', 'frames=17',
                     '--dry-run', '--json']) == 0
    return json.loads(capsys.readouterr().out)


def _code(exc: pytest.ExceptionInfo) -> str:
    return exc.value.to_envelope()['issues'][0]['code']


def _list_row(monkeypatch: pytest.MonkeyPatch, pack_id: str, tool: str = 'portable_video') -> dict:
    from astrid.core.generation import listing
    monkeypatch.setattr(listing, '_targets', lambda: [])
    return next(row for row in listing.generation_rows('video')
                if row['source'] == 'grouped-entry' and row['id'] == tool and row['pack'] == pack_id)


def _describe_cli(capsys, *argv: str) -> dict:
    from astrid.core.generation import cli
    capsys.readouterr()
    assert cli.main(['describe', *argv, '--json']) == 0
    return json.loads(capsys.readouterr().out)


def _submit(**options):
    from astrid.sdk.generation import generate
    return generate.video(prompt='a boat', seed=3, frames=17, placement='auto', **options)


@pytest.mark.timeout(600)  # each case reads the pack tree on every surface: about 90s on a cold runner
@pytest.mark.parametrize('case', ['explicit', 'named', 'pin', 'default'])
def test_public_selection_agrees(case: str, pack: Path, provider: Provider, monkeypatch, capsys) -> None:
    """List, describe, the dry run and the submission name one tool, owner and implementation.

    The CLI and the SDK are compared for an explicit choice, a user pin and a pack default. The owner
    a pin names survives the submission when a second enabled pack offers the same short id.
    """
    from astrid.core.generation import defaults
    _write_owner(pack, 'pack_a', workflow='comfy_a', default=99 if case == 'default' else None)
    owner, request = 'pack_a', {'entry': 'portable_video'}
    if case == 'named':
        request = {'entry': 'portable_video@comfyui'}
    elif case == 'pin':
        _write_owner(pack, 'pack_b', workflow='comfy_b')
        defaults.set_default('video', 't2v', 'portable_video', pack='pack_b')
        owner, request = 'pack_b', {}
    elif case == 'default':
        request = {}
    argv = ['--entry', request['entry']] if request else []
    entry_target = {'pack_a': 'comfy_a', 'pack_b': 'comfy_b'}[owner]

    row = _list_row(monkeypatch, owner)
    described = _describe_cli(capsys, '--entry', 'portable_video')
    assert described == generate_describe('portable_video')
    sdk = _sdk_dry_run(**request)
    cli_result = _cli_dry_run(capsys, *argv)
    expected = row['selection']
    for seen in (described['selection'], sdk['entry']['selection'], cli_result['entry']['selection']):
        assert seen['digest'] == expected['digest']
        assert (seen['pack'], seen['implementation'], seen['entry'], seen['engine']) == (
            owner, 'comfyui', entry_target, 'comfyui')
    assert sdk['entry']['selection'] == cli_result['entry']['selection']
    assert sdk['entry']['selection']['source'] == {
        'explicit': 'explicit', 'named': 'explicit', 'pin': 'user pin', 'default': 'pack default'}[case]
    assert [item['id'] for item in described['implementations'] if item['selected']] == ['comfyui']
    # The dry run bound the request to the implementation's own entry and ports, and spent nothing.
    assert sdk['entry']['model'] == entry_target
    assert sdk['inputs'] == {'prompt': 'a boat', 'seed': 3, 'frames': 17}
    assert provider.live == 0

    # Submission lands on the same implementation, and refuses once what it previewed has changed.
    submitted = _submit(expect_selection=expected['digest'], **request)
    assert submitted['entry']['selection'] == sdk['entry']['selection']
    assert provider.live == 1 and provider.targets[-1]['model'] == entry_target


def generate_describe(entry: str) -> dict:
    from astrid.sdk.generation import generate
    return generate.describe(entry)


@pytest.mark.timeout(900)
def test_refusal_before_spend(pack: Path, provider: Provider, capsys) -> None:
    """Every invalid or stale request refuses before a provider is contacted; a dry run never contacts one."""
    from astrid.core.generation import cli, defaults
    _write_owner(pack, 'pack_a', workflow='comfy_a')
    second = _write_owner(pack, 'pack_b', workflow='comfy_b')

    # Two enabled owners offer one short id and nothing pins either: ambiguous, never the first.
    with pytest.raises(Exception) as ambiguous:
        _sdk_dry_run(entry='portable_video')
    assert _code(ambiguous) == 'generation_selection_ambiguous'
    assert 'pack_a' in str(ambiguous.value) and 'pack_b' in str(ambiguous.value)
    capsys.readouterr()
    assert cli.main(['video', '--entry', 'portable_video', '--prompt', 'p', '--dry-run', '--json']) != 0
    assert provider.targets == [] and provider.live == 0

    # The pin keeps its qualified owner through the submission.
    defaults.set_default('video', 't2v', 'portable_video', pack='pack_b')
    preview = _sdk_dry_run(entry='portable_video')
    digest = preview['entry']['selection']['digest']
    assert preview['entry']['selection']['pack'] == 'pack_b'
    assert provider.live == 0
    assert _submit(entry='portable_video', expect_selection=digest)['entry']['selection']['pack'] == 'pack_b'
    provider.targets.clear()

    # A mutation after the preview invalidates it before any provider: the pin moves to the other owner.
    defaults.set_default('video', 't2v', 'portable_video', pack='pack_a')
    with pytest.raises(Exception) as stale:
        _submit(entry='portable_video', expect_selection=digest)
    assert _code(stale) == 'generation_selection_stale'
    # So does a changed binding in the owner's own manifest, which changes the manifest digest.
    defaults.set_default('video', 't2v', 'portable_video', pack='pack_b')
    pinned = _sdk_dry_run(entry='portable_video')['entry']['selection']['digest']
    provider.targets.clear()  # only the refusals below are counted
    path = second / 'extensions' / 'generation.grouped_entries' / 'tools.yaml'
    path.write_text(path.read_text(encoding='utf-8').replace('{prompt: prompt, seed: seed, frames: frames}',
                                                              '{prompt: prompt, frames: frames}', 1),
                    encoding='utf-8')
    with pytest.raises(Exception) as changed:
        _submit(entry='portable_video', expect_selection=pinned)
    assert _code(changed) == 'generation_selection_stale'
    assert provider.targets == [] and provider.live == 0

    # A named implementation must resolve exactly, and an engine never switches it.
    with pytest.raises(Exception) as unknown:
        _sdk_dry_run(entry='portable_video@nope')
    assert _code(unknown) == 'generation_selection_unknown'
    with pytest.raises(Exception) as conflict:
        _sdk_dry_run(entry='portable_video@comfyui', engine='wan2gp')
    assert _code(conflict) == 'generation_selection_conflict'
    # Wan2GP is unqualified until Plan 34: the existing submission path refuses it, unchanged.
    with pytest.raises(Exception) as unqualified:
        _sdk_dry_run(entry='portable_video@wan2gp')
    assert _code(unqualified) == 'generation_route_unqualified'
    # An undeclared input and a mistyped one are refused against the tool's own interface.
    from astrid.sdk.generation import generate
    for bad in ({'colour': 'red'}, {'frames': 'many'}):
        with pytest.raises(Exception) as invalid:
            generate.video(entry='portable_video', prompt='p', dry_run=True, **bad)
        assert _code(invalid) == 'input_rejected'
    # A preview digest cannot guard a request that selects no grouped tool.
    with pytest.raises(Exception) as unrelated:
        generate.video(entry='wan2gp.generate_video', prompt='p', dry_run=True, expect_selection=digest)
    assert _code(unrelated) == 'input_rejected'
    assert provider.targets == [] and provider.live == 0

    # Remove the pinned owner: nothing falls back to the other pack or to a default.
    import shutil
    shutil.rmtree(second)
    for request in ({'entry': 'portable_video'}, {}):
        with pytest.raises(Exception) as removed:
            _sdk_dry_run(**request)
        assert _code(removed) in {'generation_selection_stale', 'generation_settings_invalid'}
    assert provider.targets == [] and provider.live == 0


def test_frame_count_bounds_are_refused(pack: Path, provider: Provider) -> None:
    """A tool that declares frame-count bounds refuses 0, a negative count and an over-max count."""
    from astrid.packs.wan2gp.src.compiler import compile_from_inputs
    from astrid.sdk.generation import generate
    _write_owner(pack, 'pack_a', workflow='comfy_a')
    tools = pack / 'pack_a' / 'extensions' / 'generation.grouped_entries' / 'tools.yaml'
    tools.write_text(tools.read_text(encoding='utf-8').replace(
        '- {name: frames, type: integer, required: false}',
        '- {name: frames, type: integer, required: false, min: 1, max: 257}'), encoding='utf-8')
    registry = ExtensionRegistry().load()
    assert registry.problems() == []

    # The bound belongs to the tool's own declaration, so both implementations read it from one place.
    row = next(row for row in entries.grouped_entries(registry=registry) if row['id'] == 'portable_video')
    assert [port for port in row['inputs'] if port['name'] == 'frames'] == [
        {'name': 'frames', 'type': 'integer', 'required': False, 'min': 1, 'max': 257}]
    selection = entries.select_grouped('portable_video', kind='video', mode='t2v', registry=registry)
    assert entries.validate_grouped_inputs(
        selection, {'prompt': 'p', 'seed': 3, 'frames': 17}, registry=registry)['frames'] == 17

    for bad in (0, -5, 300):
        with pytest.raises(ValueError, match='frames'):
            entries.validate_grouped_inputs(selection, {'prompt': 'p', 'seed': 3, 'frames': bad},
                                            registry=registry)
        with pytest.raises(Exception) as refused:  # the request refuses before any provider is contacted
            generate.video(entry='portable_video', prompt='p', seed=3, frames=bad, dry_run=True)
        assert _code(refused) == 'input_rejected'
        assert 'frames' in str(refused.value)

    # The native compiler the tool binds refuses a non-positive count reached directly.
    for bad in (0, -5):
        with pytest.raises(ValueError, match='positive integer'):
            compile_from_inputs({'prompt': 'p', 'frames': bad})
    assert provider.targets == [] and provider.live == 0


@pytest.mark.timeout(300)
def test_several_qualifying_implementations_are_returned_before_charging(pack: Path, provider: Provider, capsys) -> None:
    _write_owner(pack, 'pack_a', workflow='comfy_a', second=('hq', 'comfy_hq'))
    with pytest.raises(Exception) as several:
        _sdk_dry_run(entry='portable_video')
    assert _code(several) == 'generation_selection_ambiguous'
    assert 'portable_video@comfyui' in str(several.value) and 'portable_video@hq' in str(several.value)
    described = _describe_cli(capsys, '--entry', 'portable_video')
    assert described['selection'] is None
    assert described['selection_error']['choices'] == ['portable_video@comfyui', 'portable_video@hq']
    assert provider.targets == [] and provider.live == 0
    # Naming one resolves it; both are then explicit and exact.
    for name, target in (('comfyui', 'comfy_a'), ('hq', 'comfy_hq')):
        chosen = _sdk_dry_run(entry=f'portable_video@{name}')
        assert chosen['entry']['model'] == target and chosen['entry']['selection']['implementation'] == name
    assert provider.live == 0


def test_two_owners_of_one_short_id_are_both_kept(pack: Path) -> None:
    """A second pack's entry with the same id is not dropped: the id is ambiguous until an owner is named."""
    from astrid.core.generation import entries
    _write_owner(pack, 'pack_a', workflow='shared')
    _write_owner(pack, 'pack_b', workflow='shared', tool='other_tool')
    rows = [row for row in entries.user_entries() if row['id'] == 'shared']
    assert sorted(entries.entry_owner(row) for row in rows) == ['pack_a', 'pack_b']
    with pytest.raises(ValueError, match='ambiguous'):
        entries.find_entry('shared')
    assert entries.entry_owner(entries.find_entry('shared', owner='pack_b')) == 'pack_b'


def test_pinned_pack_after_outputs_hook_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two packs share an entry id: the job's qualified owner picks that pack's own after_outputs hook."""
    import importlib

    run = importlib.import_module('astrid.packs.vibecomfy.actions.run.run')
    ran: list[str] = []

    def hook(owner: str):
        def finish(out, inputs, files, outputs, *, execution_context=None):
            ran.append(owner)
            return outputs
        return finish

    rows = [{'id': 'shared', 'hooks_declared': True, 'contribution': f'{owner}.workflows'}
            for owner in ('pack_a', 'pack_b')]
    monkeypatch.setattr(entries, 'user_entries', lambda: rows)
    monkeypatch.setattr(entries, 'entry_hooks',
                        lambda row: {'after_outputs': hook(entries.entry_owner(row))})
    outputs = [tmp_path / 'output.mp4']
    run._after_outputs(json.dumps({'entry': 'shared', 'owner': 'pack_b', 'job_dir': str(tmp_path)}))(outputs)
    run._after_outputs(json.dumps({'entry': 'shared', 'owner': 'pack_a', 'job_dir': str(tmp_path)}))(outputs)
    assert ran == ['pack_b', 'pack_a']


# --- Plan 17 PG17-3: an independent author's portable pack, discovered as an installed pack -----------
#
# The pack under ``tests/fixtures/portable_generation/short_video`` was authored by a separate author
# (``timeline-format-17-PG17-3-1``) from the frozen guide ``docs/packs/workflows-point.md`` at commit
# 28e226f75fcb32897ea7b2c02f66ee4c738fc4b0 (PG17-2). It has no undeclared prerequisites: it uses only
# the public ``vibecomfy.workflows``, ``generation.grouped_entries`` and ``generation.defaults`` points
# and Plan 12 W4's public ``wan2gp.generate_video`` entry. See its ``PROVENANCE.md``.
#
# These tests copy the authored pack into a clean root outside the checkout and load it through ordinary
# discovery, exactly as an installed pack. Each copy resolves both bindings and, once removed, restores
# the original defaults.

FIXTURE_PACK = Path(__file__).resolve().parents[2] / 'fixtures' / 'portable_generation' / 'short_video'


@pytest.fixture
def external_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A clean pack root outside the checkout; the authored pack is copied in as an installed pack."""
    monkeypatch.setattr(registry_module, 'disabled_ids', lambda: frozenset())
    root = tmp_path / 'packs'
    root.mkdir()
    monkeypatch.setenv('ASTRID_PACKS_PATH', str(root))
    from astrid.core.pack.discovery import pack_discovery_scope
    with pack_discovery_scope():
        yield root


def _install_authored_pack(root: Path, name: str) -> Path:
    """Copy the authored pack into ``root`` as ``name``, renaming its declared id to match the folder."""
    pack = root / name
    shutil.copytree(FIXTURE_PACK, pack)
    manifest = pack / 'pack.yaml'
    manifest.write_text(manifest.read_text(encoding='utf-8').replace(
        'id: short_video_pack', f'id: {name}'), encoding='utf-8')
    return pack


def _both_bindings_resolve(registry: ExtensionRegistry, pack_id: str) -> None:
    """The tool resolves one owner and two implementations, each with its declared input bindings."""
    resolved = entries.resolve_grouped_entry('short_video', registry=registry)
    assert (resolved['id'], resolved['pack'], resolved['kind'], resolved['modes']) == (
        'short_video', pack_id, 'video', ['t2v'])
    by_id = {item['id']: item for item in resolved['implementations']}
    assert set(by_id) == {'comfyui', 'wan2gp'}
    assert (by_id['comfyui']['entry'], by_id['comfyui']['engine']) == ('short_video_comfy', 'comfyui')
    assert by_id['comfyui']['bindings'] == {'prompt': 'prompt', 'seed': 'seed', 'frames': 'frames'}
    assert (by_id['wan2gp']['entry'], by_id['wan2gp']['engine']) == ('wan2gp.generate_video', 'wan2gp')
    assert by_id['wan2gp']['bindings'] == {'prompt': 'prompt', 'seed': 'seed', 'frames': 'frames'}


def _discover_resolve_and_remove(root: Path, name: str, pack_id: str) -> None:
    """Install the authored pack, discover and resolve it, then remove it and check the defaults."""
    from astrid.core.generation import defaults
    original = {(c.pack, c.entry, c.kind, c.mode, c.priority) for c in defaults.pack_candidates()}
    assert entries.grouped_entries() == []  # the clean root offers no grouped tool before the copy

    pack = _install_authored_pack(root, name)
    registry = ExtensionRegistry().load()
    assert registry.problems() == []
    assert [(row['id'], row['pack']) for row in entries.grouped_entries(registry=registry)] == [
        ('short_video', pack_id)]
    _both_bindings_resolve(registry, pack_id)

    # While installed, the pack offers the tool as the video.t2v default; the guide's selection order
    # (explicit entry, then user pin, then pack default) resolves it with no pin.
    offered = {(c.pack, c.entry, c.kind, c.mode, c.priority) for c in defaults.pack_candidates(registry)}
    assert (pack_id, 'short_video', 'video', 't2v', 50) in offered
    chosen = defaults.resolve('video', 't2v', pins={}, candidates=defaults.pack_candidates(registry),
                              entries=defaults.known_entries(registry))
    assert (chosen.entry, chosen.pack, chosen.source) == ('short_video', pack_id, 'pack default')

    # Removing the pack restores the original defaults: no tool, no candidate, no default.
    shutil.rmtree(pack)
    registry = ExtensionRegistry().load()
    assert entries.grouped_entries(registry=registry) == []
    assert {(c.pack, c.entry, c.kind, c.mode, c.priority)
            for c in defaults.pack_candidates(registry)} == original
    restored = defaults.resolve('video', 't2v', pins={}, candidates=defaults.pack_candidates(registry),
                                entries=defaults.known_entries(registry))
    assert restored.entry is None


def test_external_pack_from_guide(external_root: Path) -> None:
    """The authored pack, copied to a clean root, is discovered and resolves both bindings."""
    _discover_resolve_and_remove(external_root, 'short_video_pack', 'short_video_pack')


def test_renamed_copy_discovered(external_root: Path) -> None:
    """A renamed copy is discovered the same way: the pack is portable, not tied to its folder name."""
    _discover_resolve_and_remove(external_root, 'portable_short_video', 'portable_short_video')


# --- Plan 17 PG17-4: both routes settle through CPU doubles ---------------------------------------------
#
# The untouched PG17-3 pack is installed as an ordinary pack and one request is settled per implementation.
# Real: pack discovery and validation, grouped selection and input binding, placement admission, availability,
# producer evidence validation, output typing and upload, Runtime settlement and the project association of
# each registered output. Doubled: the engines (ComfyUI, Wan2GP: they write bytes and make no model call) and
# the Runtime transport (``client.invoke_result`` for ComfyUI, the in-process Runtime for both).
#
# The wan2gp route cannot be submitted through ``generate.video``: the shipped declaration refuses it as
# unqualified and, qualified, ``GenerationFacade._resolve_public_entry`` refuses every action-backed entry
# ("requires a Runtime-admitted parent"). The Wan job is therefore settled through the host
# (``GenericPackHost.run_task``) with the task inputs the selection normalised; the two refusals are asserted.
#
# The authored ComfyUI graph at ``workflows/short_video/workflow.json`` is a bare ComfyUI API graph, the
# shape the pinned VibeComfy loader accepts directly (R1.4); the settlement loads it through
# ``production_engine.load_workflow_path`` with no test-side patch.

_DIGEST = 'sha256:' + '3' * 64
_WAN_CAPABILITY = 'wan2gp.generate_video'
_PACK = 'short_video_pack'
_REQUEST = {'prompt': 'a boat', 'seed': 3, 'frames': 17}
# The project the request names (R1.8). The Runtime holds exactly this one: the transport hands the
# request's name on, the Runtime resolves it, and the settlement's association is read back from the
# Runtime's own record rather than from a name this file chose for its fixture.
_REQUEST_PROJECT = 'comfy'


def _ensure_pack(root: Path) -> None:
    if not (root / _PACK).exists():
        _install_authored_pack(root, _PACK)


# --- Plan 17 review R1.1: a preview seals the bundle it was made against --------------------------------------


@pytest.mark.timeout(600)
def test_mutation_of_bound_graph_after_preview_is_refused(external_root: Path, provider: Provider) -> None:
    """R1.1: the digest seals the bound ``vibecomfy.workflows`` bundle, so an edit after the preview refuses.

    The selected implementation's target is a workflow contribution whose graph and manifest are files an
    author can edit between the dry run and the submission. Both are folded into the digest, so a submission
    that hands back the previewed digest refuses as ``generation_selection_stale`` naming the binding that
    changed: the edited graph is never loaded and no provider is contacted.
    """
    _ensure_pack(external_root)
    pack = external_root / _PACK
    graph = pack / 'workflows' / 'short_video' / 'workflow.json'
    manifest = pack / 'extensions' / 'vibecomfy.workflows' / 'short_video.yaml'

    preview = _sdk_dry_run(entry='short_video')
    selection = preview['entry']['selection']
    assert (selection['implementation'], selection['entry']) == ('comfyui', 'short_video_comfy')
    digest = selection['digest']

    # The bound graph changes under the preview: the digest moves with its exact content.
    graph.write_text(graph.read_text(encoding='utf-8').replace(
        'wan2.1_t2v_1.3B_fp16.safetensors', 'wan2.1_t2v_14B_fp16.safetensors'), encoding='utf-8')
    after = _sdk_dry_run(entry='short_video')['entry']['selection']
    assert after['digest'] != digest
    assert after['bundle']['graph'] == 'sha256:' + hashlib.sha256(graph.read_bytes()).hexdigest()

    provider.targets.clear()  # only the refusals below are counted
    with pytest.raises(Exception) as changed_graph:
        _submit(entry='short_video', expect_selection=digest)
    assert _code(changed_graph) == 'generation_selection_stale'
    assert 'short_video_comfy' in str(changed_graph.value)
    assert provider.targets == [] and provider.live == 0

    # The manifest that declares the bundle is sealed as well: even a comment-only edit refuses.
    manifest.write_text(manifest.read_text(encoding='utf-8') + '# reviewed after the preview\n',
                        encoding='utf-8')
    with pytest.raises(Exception) as changed_manifest:
        _submit(entry='short_video', expect_selection=digest)
    assert _code(changed_manifest) == 'generation_selection_stale'
    assert provider.targets == [] and provider.live == 0


# --- Plan 17 review R1.2: grouped selection offers only admitted contributions -------------------------------


@pytest.mark.timeout(600)
def test_disabled_hookless_contribution_is_unavailable_to_selection(
        external_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R1.2: a disabled hookless ``vibecomfy.workflows`` contribution is unavailable to grouped selection.

    The authored pack's ComfyUI contribution declares no hook, so entry discovery reads its thin YAML
    itself: the raw reader, not the registry, decided what selection could offer. While the contribution
    is admitted both bindings resolve; once ``[extensions] disable`` names it the registry refuses it,
    so its entry is not offered and the grouped tool cannot resolve that implementation. The disable is
    scoped to the contribution: the pack's own grouped declaration is still offered.
    """
    _ensure_pack(external_root)
    _both_bindings_resolve(ExtensionRegistry().load(), _PACK)

    disabled = f'{_PACK}.short_video'  # ``<pack>.<manifest stem>``, the id ``[extensions] disable`` names
    monkeypatch.setattr(registry_module, 'disabled_ids', lambda: frozenset({disabled}))
    registry = ExtensionRegistry().load()

    assert disabled in {problem.id for problem in registry.problems()}
    assert disabled not in {item.id for item in registry.contributions('vibecomfy.workflows')}
    offered = [row for row in entries.user_entries() if row.get('contribution') == disabled]
    assert offered == []
    assert entries.find_entry('short_video_comfy') is None
    assert [row['id'] for row in entries.grouped_entries(registry=registry)] == ['short_video']
    with pytest.raises(ValueError,
                       match="implementation 'comfyui' cannot resolve target 'short_video_comfy'"):
        entries.resolve_grouped_entry('short_video', registry=registry)


def _comfy_runtime(tmp_path: Path, project: str):
    """A real in-process Runtime and host shim (as ``test_vibecomfy_multi_output_publication``).

    ``project`` is the name the request carries: the Runtime holds exactly that project, so an attempt
    is admitted into the project the request named and a name the Runtime does not hold is refused.
    """
    from types import SimpleNamespace

    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from runtime_protocol.service import RuntimeService
    from runtime_protocol.store import RealmStore

    realm = tmp_path / 'realm'
    RealmStore.initialize(realm).close()
    service = RuntimeService(realm)
    service.create_project({'slug': project, 'name': project}, idempotency_key='project')
    service.register_capability({'capability_id': 'vibecomfy.run', 'definition_digest': _DIGEST})

    class Generated:
        def health(self):
            return service.health()

        def get_task(self, task_id):
            task = service.task(task_id)['task']
            return {**task, 'version': int(task['attempt']) + 1}

        def settle_attempt(self, attempt_id, body, *, idempotency_key):
            return service.settle_attempt(attempt_id, body, idempotency_key=idempotency_key)

        def fail_attempt(self, attempt_id, *, idempotency_key, **body):
            return service.fail_attempt(attempt_id, body, idempotency_key=idempotency_key)

        def cancel_task(self, task_id, *, idempotency_key, **body):
            return service.cancel_task_canonical(task_id, body, idempotency_key=idempotency_key)

    protocol = RuntimeProtocolClient.__new__(RuntimeProtocolClient)
    protocol.generated = Generated()
    protocol._attempt_runtime_epochs = {}
    host = GenericPackHost.__new__(GenericPackHost)
    host.client = protocol
    record = SimpleNamespace(definition=SimpleNamespace(outputs=[
        SimpleNamespace(name='vibecomfy_run', artifact_type=None),
        SimpleNamespace(name='result_manifest', artifact_type=None)]))

    def new_job(project_id: str):
        """Admit and claim one attempt at the last moment: a Runtime lease and executor are short lived."""
        key = uuid.uuid4().hex
        service.register_executor({'executor_id': 'cpu-worker', 'capabilities': ['vibecomfy.run']},
                                  idempotency_key=f'worker-{key}')
        created = service.create_task({'capability_id': 'vibecomfy.run', 'capability_digest': _DIGEST,
                                       'project': project_id, 'spec': {}, 'idempotency_key': f'task-{key}'})
        attempt = service.claim_next({'executor_id': 'cpu-worker', 'capability_ids': ['vibecomfy.run'],
                                      'runtime_epoch': service.health()['runtime_epoch']},
                                     idempotency_key=f'claim-{key}')
        assert 'attempt_id' in attempt, f'Runtime refused the claim: {attempt}'
        protocol._attempt_runtime_epochs = {attempt['attempt_id']: attempt['runtime_epoch']}
        return created['task']['id'], created['run']['id'], attempt

    return SimpleNamespace(service=service, protocol=protocol, host=host, record=record, new_job=new_job)


def _comfy_producer(tmp_path: Path, *, task_id: str, attempt_id: str):
    """The ComfyUI compute double: write the engine video and the neutral producer envelope."""
    data = b'ASTRID-VIDEO-BYTES-0123456789'
    producer = tmp_path / 'comfy_producer'
    (producer / 'outputs').mkdir(parents=True, exist_ok=True)
    video = producer / 'outputs' / 'short_video.mp4'
    video.write_bytes(data)
    payload = {
        'schema_version': 1, 'kind': 'managed-generation-result.v1',
        'inputs': {'values': dict(_REQUEST)},
        'outputs': [{'producer_output_id': 'engine:video:0', 'output_port': 'vibecomfy_run', 'ordinal': 0,
                     'path': 'outputs/short_video.mp4', 'media_type': 'video/mp4', 'bytes': len(data),
                     'sha256': hashlib.sha256(data).hexdigest()}],
        'created': '2026-09-21T12:00:00Z', 'warnings': [],
        'task_id': task_id, 'attempt_id': attempt_id, 'producer_run_id': 'producer-comfy-1',
        'outcomes': {'execution': {'status': 'succeeded'}, 'retrieval': {'status': 'succeeded'},
                     'verification': {'status': 'succeeded'}, 'publication': {'status': 'not_started'}},
        'evidence': {'producer': {'engine': {'name': 'comfyui-cpu-double'}},
                     'transport': {'location': {'opaque': True}}},
    }
    envelope = producer / 'managed-generation-result.json'
    envelope.write_text(json.dumps(payload), encoding='utf-8')
    return producer, video, envelope, payload


def _settle_comfyui(external_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, fail: bool,
                    project: str = _REQUEST_PROJECT, runtime_project: str | None = None) -> dict:
    """Submit ``short_video@comfyui`` through ``generate.video`` and settle it on a real in-process Runtime.

    ``project`` is the name the request carries (R1.8) and the Runtime holds it, so the transport hands the
    name on, the Runtime resolves it, and the reported association is read back from the Runtime's own record
    of the registered output rather than from a name this file picked for its fixture. ``runtime_project``
    overrides the project the Runtime holds, so a request can be pointed at a project the Runtime does not
    hold. ``fallback_calls`` counts this run's reaches of the other implementation's engine.
    """
    from types import SimpleNamespace

    from astrid.core._shared.result_manifest import harvest_staged_outputs
    from astrid.core.execution import generic_host
    from astrid.core.generation import preflight
    from astrid.packs.vibecomfy.actions.run.run import _materialize_managed_generation_result
    from astrid.sdk.generation import generate
    from astrid.sdk.results import InvocationResult

    _ensure_pack(external_root)
    # A managed ComfyUI is "installed": the compute double stands in for it.
    monkeypatch.setattr(preflight, '_registered_managed_engine', lambda: {'owner': 'astrid'})
    monkeypatch.setattr(preflight, '_comfyui_runtime_available', lambda: True)
    # The other implementation's engine is the fallback this route must never reach: counting that
    # boundary reports what the run did instead of a literal zero (R1.8).
    fallback = []

    def _other_engine(*args, **kwargs):
        fallback.append((args, kwargs))
        raise AssertionError('the ComfyUI route reached the Wan2GP engine')

    monkeypatch.setattr(generic_host, '_ManagedWanChildAdapter', _other_engine)

    runtime = _comfy_runtime(tmp_path, runtime_project or project)
    service, protocol, host = runtime.service, runtime.protocol, runtime.host
    compute = {'calls': 0, 'native': None}
    settled: dict = {}
    spool = tmp_path / 'spool'

    def import_file(*, project, path, **kwargs):
        data = Path(path).read_bytes()
        digest = 'sha256:' + hashlib.sha256(data).hexdigest()
        return SimpleNamespace(ok=True, data={'object_id': digest, 'digest': digest, 'sha256': digest[7:],
                                              'bytes': len(data), 'filename': Path(path).name})

    def invoke_result(capability_id, **kwargs):
        # Selection, admission and binding already ran in ``generate.video``; this is the transport.
        inputs = kwargs.get('inputs') or {}
        # The transport carries the request's project name; the Runtime resolves it, so a name it does
        # not hold is refused here rather than this double quietly settling in a project of its own.
        requested = service.get_project(kwargs.get('project'))
        compute['calls'] += 1
        compute['native'] = json.loads(inputs.get('workflow_inputs') or '{}')
        settled['selection'] = dict(((inputs.get('generation_intent') or {}).get('metadata') or {})
                                    .get('selection') or {})
        task_id, run_id, attempt = runtime.new_job(requested['id'])
        if fail:
            protocol.fail(task_id, attempt['lease_id'], 'producer failed',
                          attempt_id=attempt['attempt_id'], fence=attempt['fence'])
            settled['associations'] = service.managed_outputs(task_id)
            return InvocationResult('vibecomfy.run', 'executor', 'command', False, kernel_task_id=task_id,
                                    error={'code': 'generation_failed', 'message': 'producer failed'},
                                    raw_result={'task': {'task_id': task_id, 'state': 'failed'}})
        producer, video, envelope, payload = _comfy_producer(
            tmp_path, task_id=task_id, attempt_id=attempt['attempt_id'])
        manifest = _materialize_managed_generation_result(
            spool, SimpleNamespace(outputs=(video,), managed_generation_result_path=envelope,
                                   managed_generation_result=payload),
            task_identity=task_id, attempt_identity=attempt['attempt_id'],
            workflow_path=tmp_path / 'unwrapped_api.json')
        row = next(item for item in manifest['outputs'] if item.get('role') == 'result')
        raw = str(row.get('sha256') or row.get('content_hash') or '')
        settled['manifest_digest'] = raw if raw.startswith('sha256:') else 'sha256:' + raw
        shutil.rmtree(producer, ignore_errors=True)  # the producer's staging is gone before the comparison
        descriptors = harvest_staged_outputs(spool)
        host._validate_producer_evidence(descriptors, output_root=spool, task_id=task_id,
                                         attempt_id=attempt['attempt_id'], successful=True)
        typed = host._typed_outputs(runtime.record, descriptors, spool)
        outputs = host._upload_outputs(
            typed, project_id=requested['id'], run_id=run_id, task_id=task_id,
            attempt_id=attempt['attempt_id'], lease_id=attempt['lease_id'], fence=attempt['fence'],
            runtime_epoch=attempt['runtime_epoch'])
        manifest_row = next(item for item in outputs if item.get('name') == 'result_manifest')
        protocol.settle(task_id, attempt['lease_id'],
                        result={'manifest_ref': {'object_id': manifest_row['digest'],
                                                 'size': manifest_row['size']}},
                        outputs=outputs, effect=None, attempt_id=attempt['attempt_id'], fence=attempt['fence'])
        associations = service.managed_outputs(task_id)
        settled['associations'] = associations
        generation = {
            'image_paths': [str(spool / 'outputs' / 'short_video.mp4')], 'seed_used': 3,
            'model_actual': 'short_video_comfy',
            'manifest': {'outputs': [{k: item[k] for k in ('output_port', 'role', 'ordinal', 'digest',
                                                           'filename', 'media_type', 'size') if k in item}
                                     for item in outputs]}}
        return InvocationResult('vibecomfy.run', 'executor', 'command', True, kernel_task_id=task_id,
                                kernel_attempt_id=attempt['attempt_id'],
                                raw_result={'task': {'task_id': task_id,
                                                     'result': {'result_manifest': manifest_row,
                                                                'outputs': associations}},
                                            'managed_outputs': associations,
                                            'payload': {'generation_result': generation}})

    client = SimpleNamespace(media=SimpleNamespace(import_file=import_file), invoke_result=invoke_result)
    error = None
    try:
        # The request names the project; the transport hands that name to the Runtime, which resolves it.
        generate.video(entry='short_video@comfyui', **_REQUEST, placement='managed', client=client,
                       project=project)
    except Exception as exc:  # noqa: BLE001 - the helper reports what the caller saw
        assert fail, f'the successful job was refused: {exc!r}'
        error = type(exc).__name__ + ': ' + str(exc)
    registered = [
        {'filename': row.get('filename'), 'media_type': row.get('media_type'),
         'digest': row.get('digest') or row.get('object_id'), 'role': row.get('role'),
         'output_port': row.get('output_port') or row.get('name'), 'ordinal': row.get('ordinal')}
        for row in settled.get('associations') or []
        if row.get('role') != 'auxiliary'
        and ((row.get('output_port') or row.get('name')) == 'vibecomfy_run'
             or str(row.get('media_type') or '').startswith('video/'))]
    associations = settled.get('associations') or []
    # The Runtime's own record of the registered output names its project; nothing here is taken from
    # this double's setup, so a job admitted elsewhere would report that project instead (R1.8).
    registered_project = (service.get_project(associations[0]['project_id'])['slug']
                          if associations else None)
    service.close()
    return {'selection': settled.get('selection'), 'sent_inputs': compute['native'],
            'provider_calls': compute['calls'], 'registered': registered,
            'project': registered_project,
            'manifest_digest': settled.get('manifest_digest'),
            'published_digest': registered[0]['digest'] if registered else None,
            'error': error, 'fallback_calls': len(fallback)}



def _wan_video_fixture() -> Path:
    """A real mp4 from the checkout: the bytes the doubled engine hands back."""
    from astrid.core.foundation.paths import REPO_ROOT
    return Path(REPO_ROOT) / 'tests' / 'fixtures' / 'reshape' / 'hype_regression' / 'main.mp4'


def _wan_capability_root(root: Path) -> Path:
    """Declare the public wan entry as a host capability; its `command` is never executed."""
    root.mkdir(parents=True, exist_ok=True)
    (root / 'executor.yaml').write_text(json.dumps({
        'schema_version': 1, 'id': _WAN_CAPABILITY, 'name': 'Wan2GP Generate Video',
        'kind': 'external', 'version': '0.1.0',
        'command': {'argv': ['{python_exec}', '-c', 'pass']},
        'outputs': [
            {'name': 'generated_videos', 'type': 'file', 'artifact_type': 'video/clip'},
            {'name': 'video_manifest', 'type': 'file', 'path_template': '{out}/manifest.json'},
        ],
        'metadata': {'output_result_manifest': True, 'resource_keys': ['cpu'],
                     'estimated_scratch_bytes': 1},
    }), encoding='utf-8')
    return root


def _wan_session_admission(tmp_path: Path) -> dict:
    """The explicit wan_session admission the host demands; the checkout is inert here."""
    checkout = tmp_path / 'wan-checkout'
    (checkout / 'shared').mkdir(parents=True)
    (checkout / 'shared' / 'api.py').write_text(
        '# upstream Wan2GP api surface; never executed because the engine is doubled\n',
        encoding='utf-8')
    config = tmp_path / 'wan-config.json'
    config.write_text('{}', encoding='utf-8')
    interpreter = tmp_path / 'wan-python'
    interpreter.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    owner = tmp_path / 'wan-owner'
    owner.mkdir()
    return {'root': str(checkout), 'config_path': str(config), 'python': str(interpreter),
            'owner_dir': str(owner), 'source_digest': 'sha256:' + '1' * 64,
            'config_digest': 'sha256:' + '2' * 64,
            'readiness_timeout': 30.0, 'release_timeout': 30.0}


def _settle_wan2gp(external_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *,
                   fail: bool) -> dict:
    """Settle one `short_video@wan2gp` job through the real host path; shared contract dict."""
    from astrid.core.execution import generic_host
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.packs.vibecomfy import production_engine
    from astrid.packs.wan2gp.src.driver import snapshot_native_outputs
    from astrid.sdk.generation import generate
    from tests.core.generation.availability_fixtures import declare_wan_actions_unqualified
    from tests.test_generic_host import FakeRuntime

    _ensure_pack(external_root)
    registry = ExtensionRegistry().load()
    assert registry.problems() == []
    selection = entries.select_grouped('short_video@wan2gp', kind='video', mode='t2v',
                                       registry=registry)
    tool_inputs = entries.validate_grouped_inputs(
        selection, {'prompt': 'a boat', 'seed': 3, 'frames': 17}, registry=registry)

    # The ComfyUI engine's graph loader counts a fallback: no wan refusal may reach it.
    fallback = []
    monkeypatch.setattr(production_engine, 'load_workflow_path',
                        lambda *args, **kwargs: fallback.append(args))

    def _facade_refusal():
        """The coded refusal generate.video raises for the wan implementation, with its message."""
        try:
            generate.video(entry='short_video@wan2gp', prompt='a boat', seed=3, frames=17,
                           dry_run=True)
        except Exception as exc:  # the coded refusal is the observable here
            return getattr(exc, 'code', None) or type(exc).__name__, str(exc)
        return None, None

    facade_refusal, facade_refusal_message = _facade_refusal()   # shipped: unqualified
    declare_wan_actions_unqualified(monkeypatch, {_WAN_CAPABILITY: {'available': True}})
    facade_refusal_qualified, facade_refusal_qualified_message = _facade_refusal()
    fallback_calls = len(fallback)

    calls = []

    class _WanChildDouble:
        """Compute double: real bytes out, no Wan2GP engine and no child process."""

        def __init__(self, *, spec, binding, readiness_timeout=30.0, release_timeout=30.0, **_):
            self.spec = spec
            self.binding = binding
            self.spool = Path(spec['root']) / 'spool'

        def start(self):
            self.spool.mkdir(parents=True, exist_ok=True)

        def observe(self, *, binding=None):
            return {'ok': binding is None or binding.identity_key == self.binding.identity_key}

        def fence(self, *, reason, **_):
            return {'ok': True, 'fenced': True, 'reason': reason}

        def release(self, *, reason, **_):
            return {'ok': True, 'released': True, 'reason': reason}

        @staticmethod
        def identity(token):
            return {'token_id': token.token_id, 'invocation_id': token.invocation_id,
                    'session_id': token.session_id, 'generation': token.generation,
                    'binding_identity': list(token.binding_identity)}

        def invoke(self, token, settings, *, timeout=None, cancelled=None, progress_path=None, **_):
            settings = json.loads(json.dumps(dict(settings), default=str))
            calls.append(settings)
            evidence = {**self.identity(token), 'process_id': os.getpid(), 'birth':
                        self.binding.process_birth_id, 'source_root': str(self.spool),
                        'native_job_id': None, 'events': [], 'output_snapshots': None,
                        'native_error': None, 'returncode': 1 if fail else 0, 'terminal': not fail}
            if fail:
                evidence['result'] = {'success': False, 'errors': ['native kernel panicked'],
                                      'generated_files': []}
                evidence['native_error'] = 'native kernel panicked'
                return evidence
            produced = self.spool / 'clip.mp4'
            shutil.copyfile(_wan_video_fixture(), produced)
            evidence['result'] = {'success': True, 'errors': [], 'generated_files': [str(produced)]}
            evidence['native_job_id'] = 'native-1'
            evidence['output_snapshots'] = snapshot_native_outputs([str(produced)], self.spool)
            return evidence

    monkeypatch.setattr(generic_host, '_ManagedWanChildAdapter', _WanChildDouble)

    class _WanRuntime(FakeRuntime):
        """FakeRuntime with the full output-provenance signature the host passes."""

        def __init__(self):
            super().__init__()
            self.uploads = []

        def upload_object(self, path, *, project_id, media_type, filename=None, run_id=None,
                          task_id=None, attempt_id=None, lease_id=None, fence=None,
                          output_key=None, output_port=None, runtime_epoch=None):
            self.uploads.append({'project_id': project_id, 'run_id': run_id, 'task_id': task_id,
                                 'attempt_id': attempt_id, 'lease_id': lease_id, 'fence': fence,
                                 'output_key': output_key, 'output_port': output_port,
                                 'runtime_epoch': runtime_epoch, 'media_type': media_type,
                                 'filename': filename})
            return super().upload_object(Path(path), project_id=project_id, media_type=media_type,
                                         filename=filename)

    runtime = _WanRuntime()
    host = GenericPackHost(pack_roots=[_wan_capability_root(tmp_path / 'wan-packs')],
                           client=runtime, attempt_base=tmp_path / 'attempts')
    host.discover()
    task = {'task': {'id': 'wan-task', 'capability': _WAN_CAPABILITY, 'project_id': 'demo-project',
                     'attempt_id': 'wan-attempt', 'fence': 1, 'run_id': 'demo-run',
                     'runtime_epoch': 1, 'wan_session': _wan_session_admission(tmp_path),
                     'spec': {'spec': {'inputs': tool_inputs}}}}
    runtime.tasks['wan-task'] = task
    raised = None
    try:
        host.run_task(task, lease_token='lease-1')
    except Exception as exc:  # the failure is recorded with the Runtime, then re-raised
        raised = exc
    finally:
        host.shutdown()

    payload = runtime.settlements[0][2] if runtime.settlements else {}
    rows = [row for row in payload.get('outputs', []) if row.get('role') != 'log']
    mapping = (payload.get('result') or {}).get('wan_mapping') or {}
    manifest_results = [row for row in (mapping.get('manifest') or {}).get('outputs', [])
                        if row.get('role') == 'result']
    failure = runtime.failures[0][3] if runtime.failures else {}
    failure_code = ((failure.get('result') or {}).get('host_failure') or {}).get('code')
    staging = mapping.get('output_root')
    return {
        'selection': {key: selection[key] for key in
                      ('tool', 'pack', 'implementation', 'entry', 'engine', 'digest', 'bindings')},
        'sent_inputs': calls[0] if calls else {},
        'provider_calls': len(calls),
        'registered': [{'filename': row.get('filename'), 'media_type': row.get('media_type'),
                        'digest': row.get('digest'),
                        'output_port': row.get('output_port', row.get('name')),
                        'role': row.get('role'), 'ordinal': row.get('ordinal')} for row in rows],
        'project': payload.get('project_id') or next(
            (item['project_id'] for item in runtime.uploads), None),
        'manifest_digest': manifest_results[0].get('content_hash') if manifest_results else None,
        'published_digest': ('sha256:' + rows[0]['digest']) if rows and rows[0].get('digest') else None,
        'staging_removed': bool(staging) and not Path(staging).exists(),
        'error': failure_code or (None if raised is None
                                 else (getattr(raised, 'code', None) or type(raised).__name__)),
        'error_message': None if raised is None else str(raised),
        'facade_refusal': facade_refusal,
        'facade_refusal_message': facade_refusal_message,
        'facade_refusal_qualified': facade_refusal_qualified,
        'facade_refusal_qualified_message': facade_refusal_qualified_message,
        'fallback_calls': fallback_calls,
    }


@pytest.mark.timeout(1200)  # two engines, a real in-process Runtime each: about 5 minutes on a cold runner
@pytest.mark.parametrize('fail', [False, True], ids=['success', 'failure'])
def test_two_route_settlement(fail: bool, external_root: Path, monkeypatch: pytest.MonkeyPatch,
                              tmp_path: Path) -> None:
    """One request settles on each implementation of the untouched PG17-3 pack; a failed job registers nothing.

    Per route: one selection naming the tool, owner, implementation and engine; the request preserved under the
    engine's own port names; exactly one provider run; and on success exactly one registered video of the
    declared type in the job's project whose published digest equals the producer manifest's, compared after
    the producer's staging is gone. On failure nothing is registered and the other route is never tried. This
    proves simulated execution only: no pixels are compared and no GPU, network or model is used.
    """
    for route in ('comfyui', 'wan2gp'):
        (tmp_path / route).mkdir()
    with monkeypatch.context() as patch:
        comfy = _settle_comfyui(external_root, patch, tmp_path / 'comfyui', fail=fail)
    with monkeypatch.context() as patch:
        wan = _settle_wan2gp(external_root, patch, tmp_path / 'wan2gp', fail=fail)

    # One selection per route, each naming the tool, owner, implementation and engine it ran.
    assert (comfy['selection']['tool'], comfy['selection']['implementation'], comfy['selection']['engine']) == (
        'short_video', 'comfyui', 'comfyui')
    assert (wan['selection']['tool'], wan['selection']['pack'], wan['selection']['implementation'],
            wan['selection']['engine'], wan['selection']['entry']) == (
        'short_video', _PACK, 'wan2gp', 'wan2gp', 'wan2gp.generate_video')
    assert wan['selection']['bindings'] == {'prompt': 'prompt', 'seed': 'seed', 'frames': 'frames'}

    # The request reaches each engine unchanged, under that engine's own names.
    assert comfy['sent_inputs'] == _REQUEST
    assert {key: wan['sent_inputs'][key] for key in ('prompt', 'seed', 'video_length')} == {
        'prompt': 'a boat', 'seed': 3, 'video_length': 17}

    # Each provider ran once, and neither route reached the other implementation's engine: the ComfyUI
    # half counts Wan2GP-engine reaches, the Wan half ComfyUI graph loads, both observed from this run.
    assert (comfy['provider_calls'], wan['provider_calls']) == (1, 1)
    assert (comfy['fallback_calls'], wan['fallback_calls']) == (0, 0)
    # The Wan route is not submittable through the facade today: unqualified, then action-backed.
    assert wan['facade_refusal'] == 'generation_route_unqualified'
    assert wan['facade_refusal_qualified'] == 'CapabilityPreconditionError'
    assert 'Runtime-admitted parent' in wan['facade_refusal_qualified_message']

    if fail:
        for route in (comfy, wan):
            assert route['registered'] == []
            assert route['published_digest'] is None
            assert route['error']
        assert 'producer failed' in comfy['error']
        assert wan['error'] == 'executor_failed'
        return

    assert comfy['error'] is None and wan['error'] is None
    # Each route reports the project the Runtime recorded for its output: the request's own for ComfyUI,
    # the host task's for the Wan job.
    for route, port, project in ((comfy, 'vibecomfy_run', _REQUEST_PROJECT),
                                 (wan, 'generated_videos', 'demo-project')):
        (video,) = route['registered']
        assert (video['media_type'], video['output_port'], video['role'], video['ordinal']) == (
            'video/mp4', port, 'result', 0)
        assert route['project'] == project
        assert route['manifest_digest'] and route['published_digest']
        assert route['manifest_digest'] == route['published_digest']
    assert wan['staging_removed']


# --- Plan 17 review R1.8: the ComfyUI settlement reports the run, not its own literals -----------------------
#
# ``_settle_comfyui`` used to hand back two of its own literals: ``fallback_calls`` was a constant zero and
# the project was the name its Runtime fixture had chosen, while the request named ``demo`` — a project that
# fixture did not hold either. Both values are observed now: the association is the Runtime's own record of
# the registered output, resolved from the name the transport carried out of the request, and the fallback
# count is taken from the other implementation's engine boundary during this run.


@pytest.mark.timeout(900)  # a real in-process Runtime per case: about a minute each on a cold runner
@pytest.mark.parametrize('requested', ['comfy', 'renders'])
def test_comfyui_settlement_derives_from_request(requested: str, external_root: Path,
                                                 monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """R1.8: the values this settlement reports are the run's, and the project follows the request.

    Each request names its own project, and the Runtime holds only that one, so the reported association can
    only be the project the Runtime recorded for the job its transport admitted: the request's name travels
    through the transport into the Runtime's resolution, and nothing here is echoed from this file's fixture.
    The fallback count is this run's reaches of the other implementation's engine. A request naming a project
    the Runtime does not hold registers nothing, so the doubled transport settles where the request points or
    not at all.
    """
    (tmp_path / requested).mkdir()
    with monkeypatch.context() as patch:
        settled = _settle_comfyui(external_root, patch, tmp_path / requested, fail=False,
                                  project=requested)
    assert settled['error'] is None
    assert settled['provider_calls'] == 1
    assert settled['project'] == requested
    assert settled['fallback_calls'] == 0
    assert [row['media_type'] for row in settled['registered']] == ['video/mp4']

    # The Runtime holds one project and this request names another: the name is resolved where the run is
    # admitted, so nothing is registered and no association is reported. A double that settled in a project
    # of its own regardless of the request would register one here.
    with monkeypatch.context() as patch:
        refused = _settle_comfyui(external_root, patch, tmp_path / 'unheld', fail=True,
                                  project='never-registered', runtime_project=requested)
    assert refused['error']
    assert refused['provider_calls'] == 0
    assert refused['registered'] == [] and refused['project'] is None


# --- Plan 17 R1.3: an explicit selector is never captured by a tool that shares its id ---------------
#
# ``_own_tool`` refuses when the id an explicit ``entry=``/``model=`` names already belongs to another
# namespace: a catalog model or a ready template as much as a saved, contributed or action entry.
# Without that check a pack tool declaring ``wan-2.2`` answers ``model="wan-2.2"``, and a request that
# named another entry is silently redirected to the tool.


@pytest.mark.timeout(600)
def test_grouped_tool_does_not_capture_explicit_model_or_entry(pack: Path, provider: Provider) -> None:
    """A tool id that already names a catalog model or a ready template never answers for it.

    Both selectors refuse with the collision named, before any provider is contacted, and a tool id
    that names nothing else still resolves through the documented order.
    """
    from astrid.core.generation import entries

    catalog_id, template_id = 'wan-2.2', 'video/basic_video_enhance'
    _write_owner(pack, 'pack_a', workflow='comfy_a', tool=catalog_id)
    _write_owner(pack, 'pack_b', workflow='comfy_b', tool=template_id)
    # Each id genuinely names another entry, and each pack genuinely offers a tool under that id.
    discovery = entries._EntryDiscovery()
    assert catalog_id in {model.id for model in discovery.registry.list_all(include_closed=True)}
    assert template_id in entries._ready_ids()
    assert [row['pack'] for row in entries.grouped_rows_for(catalog_id)] == ['pack_a']
    assert [row['pack'] for row in entries.grouped_rows_for(template_id)] == ['pack_b']

    for request, named in (({'model': catalog_id}, catalog_id), ({'entry': template_id}, template_id)):
        with pytest.raises(Exception) as collision:
            _sdk_dry_run(**request)
        assert _code(collision) == 'generation_selection_ambiguous'
        assert named in str(collision.value)
    assert provider.targets == [] and provider.live == 0

    # A tool id that names nothing else still resolves through the documented order, so the refusal
    # above is the collision and not the tool.
    _write_owner(pack, 'pack_c', workflow='comfy_c')
    chosen = _sdk_dry_run(entry='portable_video')
    assert chosen['entry']['model'] == 'comfy_c'
    assert chosen['entry']['selection']['pack'] == 'pack_c'
    assert provider.live == 0


# --- Plan 17 review R1.9: the selection record names the model, not only the entry -------------------
#
# ``build_selection`` named the tool, owner, implementation, entry, engine, mode and bindings, but no
# model. For the native implementation the entry is an action id (``wan2gp.generate_video``), so the
# record could not say which model a run would use, while the plan's Proof contract asks for the exact
# model and engine. Each implementation now carries the model its resolved target declares; the record
# travels unchanged through ``list``, ``describe``, the dry run and the submission, and a dry run
# reports that model as its own ``model`` rather than the entry it was reached by.


@pytest.mark.timeout(300)
def test_selection_record_names_the_model(pack: Path, provider: Provider) -> None:
    """The record names the resolved model beside the entry, and the dry run reports that model.

    The native implementation is reached by an action entry and runs the model that entry declares
    (``wan-2.2``); the ComfyUI implementation runs the workflow entry it binds. Both are named, so a
    reader of the record never has to know that one implementation's entry id is not its model.
    """
    _write_owner(pack, 'pack_a', workflow='comfy_a')
    registry = ExtensionRegistry().load()

    resolved = entries.resolve_grouped_entry('portable_video', registry=registry)
    by_id = {item['id']: item for item in resolved['implementations']}
    # A workflow entry is its own model identity: the entry it is reached by.
    assert (by_id['comfyui']['entry'], by_id['comfyui']['engine'], by_id['comfyui']['model']) == (
        'comfy_a', 'comfyui', 'comfy_a')
    # A native entry's id is an action, so its model is the one that entry declares, not its id.
    assert (by_id['wan2gp']['entry'], by_id['wan2gp']['engine']) == ('wan2gp.generate_video', 'wan2gp')
    assert by_id['wan2gp']['model'] == 'wan-2.2'

    # Every request that selects one implementation carries that implementation's model.
    for selector, entry_id, engine_name, model in (
            ('portable_video', 'comfy_a', 'comfyui', 'comfy_a'),
            ('portable_video@comfyui', 'comfy_a', 'comfyui', 'comfy_a'),
            ('portable_video@wan2gp', 'wan2gp.generate_video', 'wan2gp', 'wan-2.2')):
        chosen = entries.select_grouped(selector, kind='video', mode='t2v', registry=registry)
        assert (chosen['entry'], chosen['engine'], chosen['model']) == (entry_id, engine_name, model)

    # The dry run carries the record and reports its model: the implementation's own entry, not the
    # tool the request named.
    preview = _sdk_dry_run(entry='portable_video')
    record = preview['entry']['selection']
    assert (record['tool'], record['implementation'], record['entry'], record['model']) == (
        'portable_video', 'comfyui', 'comfy_a', 'comfy_a')
    assert preview['entry']['model'] == record['model']
    assert preview['inputs'] == {'prompt': 'a boat', 'seed': 3, 'frames': 17}
    assert provider.live == 0
