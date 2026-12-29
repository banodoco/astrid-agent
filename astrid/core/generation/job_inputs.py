"""Portable public entry inputs, separate from a prepared workflow's execution files."""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Mapping

SCHEMA = 'astrid.entry-inputs.v1'
MAX_BYTES = 16 * 1024**3
_FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)


def trusted_temp_path(path: Path) -> Path:
    """Canonicalize the trusted temp root of ``path``, leaving every child component as written.

    ``tempfile.gettempdir()`` is not canonical on macOS, where ``/var`` is a
    symlink to ``/private/var``: the strict "no component is a symlink" checks
    below would refuse every staging path the host itself chose. Only the
    trusted base is rewritten, so every component a caller could have smuggled
    stays exactly as written for those checks. The base is read per call, so
    the caller's own ``TMPDIR`` applies.
    """
    base = Path(os.path.abspath(tempfile.gettempdir()))
    absolute = Path(os.path.abspath(path))
    try:
        relative = absolute.relative_to(base)
    except ValueError:
        return path
    return base.resolve() / relative


def write_archive(path: Path, values: Mapping[str, Any], ports: list[dict[str, Any]]) -> Path:
    from astrid.core.generation.entries import _input_type

    files: dict[str, Path] = {}
    file_inputs: dict[str, str] = {}
    file_maps: dict[str, dict[str, str]] = {}
    inputs = dict(values)

    def regular_file(value):
        source = trusted_temp_path(Path(str(value)).expanduser().absolute())
        if any(parent.is_symlink() for parent in (source, *source.parents)) or not source.is_file():
            raise ValueError(f'entry input is not a regular file: {source}')
        return source

    def member(value):
        source = regular_file(value)
        name = f'files/{len(files)}{source.suffix}'
        files[name] = source
        return name

    for port in ports:
        name = port['name']
        if name not in inputs:
            continue
        kind = _input_type(port.get('type'))
        if kind == 'file':
            file_inputs[name] = member(inputs.pop(name))
        elif kind == 'file_map':
            value = inputs.pop(name)
            document_parent = None
            if isinstance(value, (str, Path)):
                document = regular_file(value)
                document_parent = document.parent
                value = json.loads(document.read_text(encoding="utf-8-sig"))
            if not isinstance(value, Mapping):
                raise ValueError(f'entry input {name!r} must be a file map')
            def map_member(item):
                source = Path(str(item)).expanduser()
                if document_parent is not None and not source.is_absolute():
                    source = document_parent / source
                return member(source)
            file_maps[name] = {key: map_member(item) for key, item in value.items()}
    if sum(source.stat().st_size for source in files.values()) > MAX_BYTES:
        raise ValueError('entry inputs archive is too large')
    # The same inputs give the same bytes: the archive's digest is part of the
    # request identity that recovery compares on resume.
    def entry(name: str) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(name, date_time=_FIXED_DATE_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = (stat.S_IFREG | 0o644) << 16
        return info

    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(entry('inputs.json'), json.dumps({'schema': SCHEMA, 'inputs': inputs,
                         'file_inputs': file_inputs, 'file_maps': file_maps}, allow_nan=False))
        for name, source in files.items():
            with source.open('rb') as reader, archive.open(entry(name), 'w', force_zip64=True) as writer:
                shutil.copyfileobj(reader, writer, 1024 * 1024)
    return path


def read_archive(path: Path, destination: Path, *,
                 map_file: Callable[[Path], str] = str) -> dict[str, Any]:
    """Validate all members before writing, then materialize only declared regular files."""
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        names = [item.filename for item in infos]
        if len(names) > 1024 or len(names) != len(set(names)) or 'inputs.json' not in names:
            raise ValueError('entry inputs archive contains duplicate or missing members')
        if sum(item.file_size for item in infos) > MAX_BYTES or archive.getinfo('inputs.json').file_size > 1024**2:
            raise ValueError('entry inputs archive is too large')
        payload = json.loads(archive.read('inputs.json'))
        if not isinstance(payload, dict) or payload.get('schema') != SCHEMA:
            raise ValueError('entry inputs archive has an invalid manifest')
        raw_inputs = payload.get('inputs')
        raw_file_inputs = payload.get('file_inputs')
        raw_file_maps = payload.get('file_maps')
        if (not isinstance(raw_inputs, dict) or not isinstance(raw_file_inputs, dict)
                or not isinstance(raw_file_maps, dict)):
            raise ValueError('entry inputs archive has an invalid manifest')
        if any(not isinstance(value, dict) for value in raw_file_maps.values()):
            raise ValueError('entry inputs archive has an invalid file map')
        inputs: dict[str, Any] = raw_inputs
        file_inputs: dict[str, Any] = raw_file_inputs
        file_maps: dict[str, dict[str, Any]] = raw_file_maps
        keys = [*inputs, *file_inputs, *file_maps]
        if len(keys) != len(set(keys)):
            raise ValueError('entry inputs archive has conflicting public inputs')
        members: list[str] = []
        for name in file_inputs.values():
            if (not isinstance(name, str) or not name.startswith('files/')
                    or len(Path(name).parts) != 2 or '..' in Path(name).parts
                    or name != Path(name).as_posix()):
                raise ValueError('entry inputs archive has an unsafe file reference')
            members.append(name)
        for mapping in file_maps.values():
            for name in mapping.values():
                if (not isinstance(name, str) or not name.startswith('files/')
                        or len(Path(name).parts) != 2 or '..' in Path(name).parts
                        or name != Path(name).as_posix()):
                    raise ValueError('entry inputs archive has an unsafe file reference')
                members.append(name)
        expected = {'inputs.json', *members}
        if set(names) != expected:
            raise ValueError('entry inputs archive contains undeclared members')
        if any(item.is_dir() or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG) for item in infos):
            raise ValueError('entry inputs archive members must be regular files')
        root = trusted_temp_path(destination.absolute())
        if any(parent.is_symlink() for parent in (root, *root.parents)):
            raise ValueError('entry inputs destination must not be a symlink')
        root.mkdir(parents=True, exist_ok=True)
        for name in set(members):
            target = root / name
            if any(parent.is_symlink() for parent in (target, target.parent)):
                raise ValueError('entry inputs destination must not be a symlink')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source, target.open('wb') as output:
                shutil.copyfileobj(source, output)
        mapped = {member: map_file(root / member) for member in set(members)}
        return {**inputs, **{name: mapped[member] for name, member in file_inputs.items()},
                **{name: {key: mapped[member] for key, member in mapping.items()}
                   for name, mapping in file_maps.items()}}
