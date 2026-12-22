"""Plan 17 PG17-1: one author entry binds two explicit native implementations through pack metadata.

The ``generation.grouped_entries`` point is data-only. An author entry declares the
implementations it binds: each a stable implementation id, a qualified entry reference
and its input bindings. The fixture is a v3 pack outside the checkout, discovered
through ``ASTRID_PACKS_PATH`` exactly as an installed pack is, so the same ordinary
registry validation and entry discovery run here as in production.
"""
from __future__ import annotations

import json
import shutil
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
