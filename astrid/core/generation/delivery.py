"""Deliver settled generation media to the CLI caller, independent of target."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlencode

# The hosted App: the origin the installers open (installer/backend.py) and the one the README names.
HOSTED_APP_ORIGIN = 'https://astrid.haus'


def open_url_for(project: str) -> str:
    """The one link that opens a project's gallery in the hosted App; the project id is its only parameter."""
    return f'{HOSTED_APP_ORIGIN}/tools/video-editor?{urlencode({"project": project})}'


def admitted_project(payload: Any, *, explicit: str | None = None, client: Any = None) -> str | None:
    """The project an admitted generation runs in: the Runtime's own id, then the caller's, then the selection."""
    project = payload.get('project_id') if isinstance(payload, Mapping) else None
    if isinstance(project, str) and project.strip():
        return project
    if explicit:
        return explicit
    if client is None:
        return None
    from astrid.sdk.exceptions import CapabilityInvocationError
    from astrid.sdk.invocation import _runtime_selected_project
    try:
        return _runtime_selected_project(client)
    except CapabilityInvocationError:
        # The generation is already admitted; a client that cannot name its selection gets no link.
        return None


def _normalized_digest(value: Any) -> str:
    digest = str(value or '').removeprefix('sha256:').lower()
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('generation output has no valid sha256 digest')
    return digest


def destination_lines(payload: Any) -> list[str]:
    """The ``destination`` result block as plain lines; empty when the request named none.

    ``placed`` reports the clip and revision; ``failed`` reports the reason and
    the exact ``generate land`` line that retries only the timeline step.
    """
    block = payload.get('destination') if isinstance(payload, Mapping) else None
    if not isinstance(block, Mapping):
        return []
    variant = block.get('variant') if isinstance(block.get('variant'), Mapping) else {}
    timeline = block.get('timeline') if isinstance(block.get('timeline'), Mapping) else {}
    lines = []
    generation_id, variant_id = variant.get('generation_id'), variant.get('variant_id')
    if generation_id or variant_id:
        role = 'main result' if variant.get('primary') == 'promote' else 'variant'
        lines.append(f"destination: saved generation {generation_id}, variant {variant_id} ({role})")
    status = timeline.get('status')
    if status == 'placed':
        lines.append(f"destination: placed clip {timeline.get('clip_id')} "
                     f"on timeline revision {timeline.get('revision_id')}")
    elif status == 'failed':
        lines.append(f"destination: timeline placement failed ({timeline.get('reason')})")
        if timeline.get('retry'):
            lines.append(f"retry: {timeline['retry']}")
    return lines


def destination_failed(result: Any) -> bool:
    """Whether a settled generation kept its result but could not place it on the timeline."""
    payload = result.to_dict() if hasattr(result, 'to_dict') else result
    block = payload.get('destination') if isinstance(payload, Mapping) else None
    timeline = block.get('timeline') if isinstance(block, Mapping) else None
    return isinstance(timeline, Mapping) and timeline.get('status') == 'failed'


def print_destination(result: Any, *, output: Any = None) -> bool:
    """Print a settled generation's ``destination`` block; return whether its timeline step failed."""
    payload = result.to_dict() if hasattr(result, 'to_dict') else result
    if output is not None:
        for line in destination_lines(payload):
            print(line, file=output)
    return destination_failed(payload)


def deliver_generation(result: Any, *, client: Any, out: str | Path | None,
                       project: str | None = None, output: Any = None) -> Any:
    """Return JSON with verified caller-local paths; never expose worker paths.

    SDK results retain durable Runtime references. Only this synchronous CLI
    boundary adds a local export, while its Runtime connection is still open.
    When *output* is given, the result's ``destination`` block is printed there.
    """
    if getattr(result, 'ok', True) is False:
        return result
    payload = result.to_dict() if hasattr(result, 'to_dict') else result
    if output is not None:
        for line in destination_lines(payload):
            print(line, file=output)
    if not isinstance(payload, dict):
        return payload
    manifest = payload.get('manifest') or {}
    rows = manifest.get('outputs', []) if isinstance(manifest, Mapping) else []
    rows = [row for row in rows if isinstance(row, Mapping)
            and row.get('role', 'result') == 'result']
    managed = bool(payload.get('manifest_ref') or any(row.get('object_id') for row in rows))
    if not managed:
        # Older in-process providers already return caller-local media. Route
        # their files through the same export path when an export is requested.
        from .backends.base import GenerationResult
        if not isinstance(result, GenerationResult):
            return payload
        if not rows:
            rows = [{'path': path} for path in payload.get('image_paths', [])]
    try:
        return _deliver(payload, rows, client=client, out=out, managed=managed, project=project)
    except Exception as exc:
        from .preflight import generation_error
        raise generation_error(
            ValueError(f'Generation completed, but local output delivery failed: {exc}'),
            code='output_delivery_failed', task_id=payload.get('task_id'),
            details={'manifest_ref': payload.get('manifest_ref')},
        ) from exc


def _result_rows(outputs):
    """Manifest rows that are deliverable results; other roles are never delivered."""
    return [row for row in outputs if isinstance(row, Mapping)
            and row.get('role', 'result') == 'result']


def _deliver(payload, rows, *, client, out, managed, project):
    from astrid.sdk.media_open import DEFAULT_MATERIALIZE_BYTES, _materialize

    destination = Path(out).expanduser().absolute() if out is not None else None
    file_destination = destination is not None and not destination.is_dir() and bool(destination.suffix)
    root = (destination.parent if file_destination else destination) if destination else (
        Path.cwd() / 'outputs' / str(payload.get('task_id') or uuid.uuid4().hex))
    root.mkdir(parents=True, exist_ok=True)
    project = next((row['project_id'] for row in rows if row.get('project_id')), project)
    if managed and project is None:
        from astrid.sdk.generation import _resolve_invoke_project
        _, project = _resolve_invoke_project(client=client, out=out, project=None, project_root=None)
    paths = []
    with TemporaryDirectory(prefix='.astrid-delivery-', dir=root) as scratch:
        def open_verified(reference, digest, *, size=None, slot):
            # Reuse the product's scoped resolver, integrity checks and view
            # path, including for the immutable producer manifest. Opening the
            # bytes is the job's only pass over them: the identity the boundary
            # reports is the digest it established at that read, never one
            # recomputed here.
            opened = client.media.open(project, reference, materialize=True,
                cache_root=Path(scratch) / slot, preview_bytes=0,
                max_bytes=size if isinstance(size, int) and size > 0 else DEFAULT_MATERIALIZE_BYTES)
            if not opened.ok:
                raise ValueError(opened.error.message)
            path = Path(opened.data['local_path'])
            if _normalized_digest(opened.data.get('content_identity')) != digest:
                raise ValueError(f'sha256 mismatch for Runtime object {reference}')
            if size is not None and opened.data.get('size_bytes') != size:
                raise ValueError(f'byte count mismatch for Runtime object {reference}')
            return path

        sealed_outputs = None
        if payload.get('manifest_ref'):
            reference = payload['manifest_ref']
            manifest_path = open_verified(reference, _normalized_digest(reference), slot='manifest')
            sealed = json.loads(manifest_path.read_bytes())
            sealed_outputs = sealed.get('outputs')
            if not isinstance(sealed_outputs, list):
                raise ValueError('generation manifest has no output inventory')
            if not rows:
                rows = _result_rows(sealed_outputs)
        if not rows:
            raise ValueError('completed generation has no deliverable media')

        staged = []
        used = set()
        for index, row in enumerate(rows):
            reference = row.get('object_id') or row.get('digest')
            digest_value = row.get('digest') or row.get('sha256') or row.get('content_hash') or reference
            digest = _normalized_digest(digest_value) if digest_value else None
            size = row.get('size', row.get('bytes'))
            if managed:
                digest = _normalized_digest(digest_value)
                if sealed_outputs is not None and not any(
                    isinstance(item, Mapping)
                    and _normalized_digest(item.get('sha256') or item.get('digest') or item.get('content_hash') or item.get('object_id')) == digest
                    and item.get('bytes', item.get('size')) == size
                    for item in sealed_outputs
                ):
                    raise ValueError('Runtime output is absent from the generation manifest')
                temporary = open_verified(reference or 'sha256:' + digest, digest,
                                          size=size, slot=str(index))
            else:
                source = Path(row['path'])
                data = source.read_bytes()
                local_digest = hashlib.sha256(data).hexdigest()
                if digest and local_digest != digest:
                    raise ValueError('sha256 mismatch for local generation output')
                local_path, _ = _materialize(data, digest=local_digest, filename=source.name,
                    media_type=row.get('media_type', 'application/octet-stream'),
                    cache_root=Path(scratch) / str(index))
                temporary = Path(local_path)
            name = Path(str(row.get('filename') or row.get('path') or temporary.name)).name
            if name in {'', '.', '..'}:
                name = f'output-{index}'
            if file_destination:
                suffix = Path(name).suffix or destination.suffix
                path = destination if index == 0 else destination.with_name(
                    f'{destination.stem}-{index + 1}{suffix}')
            else:
                path = root / name
                while path in used:
                    path = path.with_name(f'{index + 1}-{path.name}')
            used.add(path)
            staged.append((temporary, path))
            paths.append(str(path))
        # No requested file is replaced until every object passes verification.
        for temporary, path in staged:
            os.replace(temporary, path)
    result = {**payload, 'image_paths': paths, 'run_dir': str(root)}
    if project:
        result['open_url'] = open_url_for(project)
    return result
