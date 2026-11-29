"""Capture the App projection's saved provider inputs from one Runtime revision."""
from __future__ import annotations

import json
from pathlib import Path

if __package__:
    from . import journey_live_workspace as live
else:
    import journey_live_workspace as live


def export_provider_seed(client, project: str, timeline: str, output: Path) -> dict:
    """Read one published parent payload and reject a head change during capture."""
    output.unlink(missing_ok=True)
    output.with_name('revision.json').unlink(missing_ok=True)
    base = live.path('projects', project, 'timelines', timeline)
    head = client.request('GET', base)
    if not isinstance(head, dict):
        raise ValueError('timeline head is missing')
    revision_id, publication_id = head.get('head_revision_id'), head.get('head_publication_id')
    if not all(isinstance(x, str) and x for x in (project, timeline, revision_id, publication_id)):
        raise ValueError('timeline must have a published head')
    revision = live.read_composition_head(client, project, timeline, revision_id, publication_id)
    payload = revision['payload']
    # Preserve the actual immutable response even if the seed cannot be built.
    # A failed hosted projection otherwise loses the only evidence of its shape.
    output.with_name('revision.json').write_text(
        json.dumps(revision, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')
    config, registry = payload.get('config'), payload.get('registry')
    if (not isinstance(config, dict) or not isinstance(registry, dict)
            or not isinstance(registry.get('assets'), dict) or not isinstance(config.get('bundle'), dict)):
        raise ValueError('saved revision lacks config, registry.assets or config.bundle')
    final = client.request('GET', base)
    if not isinstance(final, dict) or (final.get('head_revision_id'), final.get('head_publication_id')) != (revision_id, publication_id):
        raise ValueError('timeline head changed during provider capture')
    seed = {'config': config, 'registry': registry, 'bundle': config['bundle']}
    output.write_text(json.dumps(seed, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')
    return {'project_id': project, 'timeline_id': timeline, 'revision_id': revision_id,
            'publication_id': publication_id, 'document_sha256': live.composition_digest(revision)}
