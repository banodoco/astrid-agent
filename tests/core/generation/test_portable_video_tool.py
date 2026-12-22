"""Plan 17 PG17-1: one author entry binds two explicit native implementations through pack metadata.

The ``generation.grouped_entries`` point is data-only. An author entry declares the
implementations it binds: each a stable implementation id, a qualified entry reference
and its input bindings. The fixture is a v3 pack outside the checkout, discovered
through ``ASTRID_PACKS_PATH`` exactly as an installed pack is, so the same ordinary
registry validation and entry discovery run here as in production.
"""
from __future__ import annotations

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
def pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(registry_module, 'disabled_ids', lambda: frozenset())
    monkeypatch.setenv('ASTRID_PACKS_PATH', str(tmp_path / 'packs'))
    return tmp_path / 'packs'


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
