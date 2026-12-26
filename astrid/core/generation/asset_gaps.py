"""Shared read-only workflow asset diagnostics, before canonical approval."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def declared_model_specs(assets: Any, *, require_complete: bool = True,
                         incomplete: list[dict[str, Any]] | None = None):
    """Project canonical workflow declarations into the existing downloader type.

    Incomplete declarations grant no custody authority. Inventory composition
    may ignore them; provisioning a selected entry must report them instead.
    An explicit incomplete collector lets inspection report missing fields
    without granting those declarations custody authority. Invalid complete
    declarations still fail validation.
    """
    from .engine_contracts import EngineError, IntegrityError, ModelLockValidationError, ModelSpec
    from .model_downloader import _safe_relative, _validate_model

    if not isinstance(assets, (list, tuple)):
        raise ModelLockValidationError('entry model_assets must be a list')
    models = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise ModelLockValidationError('entry model_assets must contain objects')
        missing = [key for key in ('name', 'url', 'sha256', 'size_bytes')
                   if asset.get(key) is None or asset.get(key) == '']
        if missing:
            if incomplete is not None:
                incomplete.append({'name': asset.get('name'), 'subdir': asset.get('subdir'),
                                   'missing': missing})
                continue
            if require_complete:
                raise ModelLockValidationError(
                    f"Declared model {asset.get('name', '?')} is unavailable: missing {', '.join(missing)}")
            continue
        try:
            name = _safe_relative(asset['name'])
            subdir = asset.get('subdir', '')
            if not isinstance(subdir, str):
                raise ModelLockValidationError('declared model subdir must be a string')
            destination = f'{subdir}/{name}' if subdir not in ('', '.') else str(name)
            model = ModelSpec(asset['name'], None, None, None, asset['url'], destination,
                              asset['size_bytes'], asset['sha256'])
            _validate_model(model)
        except EngineError:
            if require_complete:
                raise
            # A non-provisionable, unselected declaration grants no authority.
            # The exact-root verifier will still reject any unlisted file.
            continue
        previous = models.get(destination)
        if previous is not None and previous != model:
            raise IntegrityError(f'conflicting entry model declarations: {destination}')
        models[destination] = model
    return tuple(models.values())


def align_argv(entry: str | None = None) -> list[str]:
    return ['astrid', 'generate', 'align', '--apply', '--consent', 'user_env',
            *(['--entry', entry] if entry else ['--all'])]


def attached_model_readiness(entry: str | None, placements, *, target=None) -> dict[str, Any]:
    """Readiness for an attached ComfyUI: the user places the file; Astrid installs nothing there."""
    issues, fixes = [], []
    for placement in placements:
        file, role, folder = placement['file'], placement.get('role'), placement.get('folder')
        where = (f"in {folder} on your ComfyUI" if folder
                 else f"in the models folder for {role} on your ComfyUI" if role else "on your ComfyUI")
        label = f'{file} (role {role})' if role else file
        if placement.get('matches'):
            action = f"Keep exactly one of {file} in {folder or 'the models folder for ' + str(role)} on your ComfyUI and remove the others, then retry."
            message = f'Ambiguous model for role {role}: more than one of {file} is present. {action}'
        else:
            action = f"Put {file} {where}, then retry."
            message = f'Missing model {label}. {action}'
        issues.append({'code': 'missing_model', 'severity': 'error',
                       'message': message,
                       'details': {'model': file, 'role': role, 'folder': folder}})
        fixes.append({'scope': 'attached_target', 'details': {'action': action}})
    return {'entry': {'id': entry, 'engine': 'comfyui'}, 'target': target,
            'status': 'blocked', 'issues': issues, 'fixes': fixes}


def _is_comfyui_core_repo(repo: str) -> bool:
    """A pack whose repository is ComfyUI itself ships with ComfyUI, not as a custom node."""
    lowered = repo.lower().rstrip('/')
    return 'github.com/' in lowered and lowered.endswith(('/comfyui', '/comfyui.git'))


def _locked_commit(lock: Any, pack: Any) -> str | None:
    """The commit the lock pins for this pack's repository, if the lock declares one."""
    from vibecomfy.node_packs import read_lockfile

    for entry in read_lockfile(lock):
        if entry.url == pack.repo and (entry.git_commit_sha or entry.commit):
            return entry.git_commit_sha or entry.commit
    return None


def _pack_install_commands(url: str, commit: str | None, custom_nodes: str | None):
    """Argv lists to clone a custom node pack (and check out its pinned commit), plus a paste-safe renderer.

    With no real custom_nodes folder, a placeholder stands in; its style follows sys.platform.
    """
    if custom_nodes is None:
        windows = sys.platform == 'win32'
        base = '<your ComfyUI folder>' + ('\\custom_nodes' if windows else '/custom_nodes')
    else:
        windows = '\\' in custom_nodes or bool(re.match(r'[A-Za-z]:', custom_nodes))
        base = custom_nodes
    sep = '\\' if windows else '/'
    folder = base.rstrip('\\/') + sep + url.rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
    commands = [['git', 'clone', url, folder]]
    if commit:
        commands.append(['git', '-C', folder, 'checkout', commit])
    render = subprocess.list2cmdline if windows else shlex.join
    return commands, render


PACK_AFTER = ('If the pack has a requirements.txt, install it with the Python your ComfyUI runs on, '
              'then restart ComfyUI and retry.')


def attached_asset_readiness(entry: str | None, *, nodes=(), models=(), lockfile_path=None, target=None,
                             custom_nodes: str | None = None) -> dict[str, Any]:
    """Readiness for an attached ComfyUI: the person fixes it on their ComfyUI; Astrid installs and restarts nothing there.

    A node no locked pack provides is part of ComfyUI itself. A node a locked custom pack provides
    names that pack, and its repository when the lock declares a URL. For such a pack Astrid only
    shows the commands; the person or their coding agent runs them.
    """
    from vibecomfy.node_packs import resolve_lockfile_path, resolve_node_packs

    lock = resolve_lockfile_path(lockfile_path)
    issues, fixes = [], []
    fixed_packs: set[str] = set()
    for name in nodes:
        packs = [pack for pack in resolve_node_packs({name}, lockfile_path=lock)
                 if not _is_comfyui_core_repo(pack.repo)]
        commands = None
        if packs:
            pack = packs[0]
            url = pack.repo if pack.repo.startswith(('http://', 'https://', 'git@')) else None
            where = f' ({url})' if url else ''
            action = (f"Install {pack.name}{where} in your ComfyUI's custom_nodes folder, "
                      "then restart ComfyUI yourself and retry.")
            details = {'node': name, 'pack': pack.name, 'repository': url}
            if url:
                argv, render = _pack_install_commands(url, _locked_commit(lock, pack), custom_nodes)
                action += f" Commands: {' ; '.join(render(cmd) for cmd in argv)}. {PACK_AFTER}"
                details.update(commands=argv, after=PACK_AFTER)
                commands = argv
            message = f'Your ComfyUI does not have {name}, which comes from the custom node pack {pack.name}. {action}'
        else:
            action = 'Update ComfyUI, then retry.'
            message = (f'Your ComfyUI does not have {name}, which is part of ComfyUI itself; '
                       'update ComfyUI, then retry.')
            details = {'node': name, 'pack': None, 'repository': None}
        issues.append({'code': 'missing_node_pack', 'severity': 'error', 'message': message, 'details': details})
        if commands is not None and pack.name in fixed_packs:
            continue  # one fix per pack: its commands are listed once
        if commands is not None:
            fixed_packs.add(pack.name)
            fixes.append({'scope': 'attached_target', 'details': {'action': action, 'commands': commands}})
        else:
            fixes.append({'scope': 'attached_target', 'details': {'action': action}})
    for name in models:
        action = 'Put the model file in its models folder on your ComfyUI yourself, then retry.'
        issues.append({'code': 'missing_model', 'severity': 'error',
                       'message': f'Missing model {name} on your ComfyUI. {action}',
                       'details': {'model': name}})
        fixes.append({'scope': 'attached_target', 'details': {'action': action}})
    return {'entry': {'id': entry, 'engine': 'comfyui'}, 'target': target,
            'status': 'blocked', 'issues': issues, 'fixes': fixes}


def attached_gap_refusal(*, url: str, workflow: Any, nodes, models, lockfile_path) -> dict[str, Any]:
    """The one message a missing ComfyUI node class or model file produces.

    Today's live preflight raises it before the prompt is queued; a prompt
    ComfyUI itself refuses is read into the same classes and files and raises
    the same message here, so submitting first is never worse.
    """
    from vibecomfy.node_packs import missing_packs_for_workflow, resolve_node_packs

    packs = list({pack.name: pack for pack in [
        *missing_packs_for_workflow(workflow, lockfile_path=lockfile_path)[0],
        *resolve_node_packs(set(nodes), lockfile_path=lockfile_path),
    ]}.values())
    titled = [name + "".join(f" (pack {pack.name})" for pack in packs if name in pack.classes)
              for name in nodes]
    gaps = [*([f"missing nodes: {', '.join(titled)}"] if titled else []),
            *([f"missing models: {', '.join(models)}"] if models else [])]
    readiness = attached_asset_readiness(
        getattr(workflow, 'metadata', {}).get('registry_id'),
        nodes=nodes, models=models, lockfile_path=lockfile_path,
    )
    return {
        'code': readiness['issues'][0]['code'],
        'readiness': readiness,
        'message': f"ComfyUI at {url}: {'; '.join(gaps)}. "
                   + ' '.join(issue['message'] for issue in readiness['issues'])
                   + ". See 'Missing nodes and models' in the VibeComfy skill (packs/vibecomfy/docs/SKILL.md).",
    }


def comfy_validation_gaps(payload: Any) -> tuple[list[str], list[str]]:
    """Read ComfyUI's own refusal of a prompt into the workflow's missing classes and files.

    ComfyUI answers a refused ``/prompt`` from ``validate_prompt``: a class it
    does not have is a top-level ``missing_node_type`` error naming it, and a
    loader value outside the files it can list is a ``value_not_in_list`` node
    error whose ``extra_info`` names the input and the value received. A partly
    valid graph reports the same node errors beside an accepted envelope. Both
    become the names the live preflight uses — a class type, and
    ``file (Class.input, node id)`` — so a refused submit refuses in the same
    words. Anything else reads as no gap, and the caller keeps ComfyUI's message.
    """
    from vibecomfy.schema.validate import _choice_scope

    if not isinstance(payload, Mapping):
        return [], []
    nodes: set[str] = set()
    models: list[str] = []
    error = payload.get('error')
    if isinstance(error, Mapping) and str(error.get('type') or '') == 'missing_node_type':
        extra = error.get('extra_info')
        class_type = extra.get('class_type') if isinstance(extra, Mapping) else None
        if isinstance(class_type, str) and class_type:
            nodes.add(class_type)
    node_errors = payload.get('node_errors')
    for node_id, detail in (node_errors.items() if isinstance(node_errors, Mapping) else ()):
        if not isinstance(detail, Mapping):
            continue
        class_type = str(detail.get('class_type') or '')
        failures = detail.get('errors')
        for failure in (failures if isinstance(failures, (list, tuple)) else ()):
            if not isinstance(failure, Mapping) or not class_type:
                continue
            kind = str(failure.get('type') or '')
            if kind == 'missing_node_type':
                nodes.add(class_type)
                continue
            if kind != 'value_not_in_list':
                continue
            extra = failure.get('extra_info')
            field = extra.get('input_name') if isinstance(extra, Mapping) else None
            value = extra.get('received_value') if isinstance(extra, Mapping) else None
            if (isinstance(field, str) and isinstance(value, str)
                    and _choice_scope(class_type, field, value) == 'environment_asset'):
                models.append(f'{value} ({class_type}.{field}, node {node_id})')
    return sorted(nodes), models


def asset_readiness(entry: str | None, *, nodes=(), models=(), target=None, placements=None) -> dict[str, Any]:
    if placements is not None:
        return attached_model_readiness(entry, placements, target=target)
    argv = align_argv(entry)
    issues = [
        {'code': 'missing_node_pack', 'severity': 'error',
         'message': f'Missing ComfyUI node {name}; install its locked node pack. Run: {shlex.join(argv)}',
         'details': {'node': name}}
        for name in nodes
    ] + [
        {'code': 'missing_model', 'severity': 'error',
         'message': f'Missing model {name}. Run: {shlex.join(argv)}',
         'details': {'model': name}}
        for name in models
    ]
    return {'entry': {'id': entry, 'engine': 'comfyui'}, 'target': target,
            'status': 'blocked', 'issues': issues,
            'fixes': [{'argv': argv, 'scope': 'user_env',
                       'details': {'action': 'Install missing locked assets on the managed target; unlocked assets require a manifest.'}}]}


def workflow_asset_gaps(workflow: Any, observed: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Use the same environment-asset choice scope as local-server preflight."""
    from vibecomfy.schema.validate import _choice_scope

    api = workflow.compile('api')
    nodes = sorted({n['class_type'] for n in api.values()} - observed.keys())
    models = set()
    for node in api.values():
        kind = node['class_type']
        groups = observed.get(kind, {}).get('input', {})
        for field, value in node.get('inputs', {}).items():
            raw = next((groups[group][field] for group in ('required', 'optional')
                        if field in groups.get(group, {})), None)
            choices = raw[0] if isinstance(raw, (list, tuple)) and raw else None
            if (isinstance(choices, (list, tuple)) and isinstance(value, str)
                    and value not in choices and _choice_scope(kind, field, value) == 'environment_asset'):
                models.add(f'{value} ({kind}.{field})')
    return nodes, sorted(models)


def require_workflow_assets(workflow: Any, observed: dict[str, Any], entry: str | None) -> None:
    from .preflight import GenerationReadinessError

    nodes, models = workflow_asset_gaps(workflow, observed)
    if nodes or models:
        raise GenerationReadinessError(asset_readiness(entry, nodes=nodes, models=models))


# --- Download a default's missing models into the person's own (same-machine) ComfyUI ---------

DOWNLOAD_MARGIN_BYTES = 1 << 30  # free space kept beyond the files: 1 GiB
MODEL_EXTENSIONS = ('.safetensors', '.ckpt', '.pt', '.pth', '.bin', '.gguf')  # what ComfyUI loads as models
_PROGRESS_STEP = 256 << 20  # bytes between progress lines
_PROGRESS_SECONDS = 15
_LOOPBACK = frozenset({'127.0.0.1', '::1', 'localhost'})


class AttachedDownloadRefused(Exception):
    """The download step declined; nothing was written, or only verified whole files were."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def canonical_folder(paths, key: str | None) -> str | None:
    """The folder whose last segment is the folder key, else the first path.

    ComfyUI lists the legacy `unet` and `clip` folders before `diffusion_models` and `text_encoders`.
    """
    candidates = [path for path in ([paths] if isinstance(paths, str) else paths or ())
                  if isinstance(path, str) and path]
    named = [path for path in candidates if path.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1] == key]
    return (named or candidates or [None])[0]


def _token_safe_source(url: str) -> bool:
    """VibeComfy fetch sends HF_TOKEN to whatever host it fetches: only Hugging Face over https is planned."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return parts.scheme == 'https' and parts.hostname == 'huggingface.co' and parts.username is None


def _size(count: int) -> str:
    return f'{count} bytes' if count < 1 << 20 else f'{count / (1 << 30):.2f} GiB ({count} bytes)'


def _default_sources(entry_id: str) -> dict[str, Any]:
    """Complete declarations only (URL, size, SHA-256): packaged locks and entry model_assets."""
    from .asset_alignment import catalog_manifests
    return {model.destination: model for manifest in catalog_manifests(entry_id)
            for mode in manifest['modes'] for model in mode['models']}


def _served_models(info: Any, declaration: Any) -> frozenset[str]:
    """The model files ComfyUI's own loader lists for this role: the server's list for its folder."""
    node = info.get(declaration.node_class, {}) if isinstance(info, dict) else {}
    inputs = node.get('input', {}) if isinstance(node, dict) else {}
    for group in ('required', 'optional'):
        fields = inputs.get(group, {}) if isinstance(inputs, dict) else {}
        if isinstance(fields, dict) and declaration.input in fields:
            field = fields[declaration.input]
            choices = field[0] if isinstance(field, (tuple, list)) and field else None
            names = choices if isinstance(choices, (tuple, list)) else ()
            return frozenset(name.replace('\\', '/') for name in names
                             if isinstance(name, str) and name.lower().endswith(MODEL_EXTENSIONS))
    return frozenset()


def _local_models(paths) -> frozenset[str]:
    """Model files present in any of the candidate folders the server reports (legacy and canonical alike)."""
    names = set()
    for path in paths:
        root = Path(path)
        if not root.is_dir():
            continue
        for found in root.rglob('*'):
            if found.is_file() and found.name.lower().endswith(MODEL_EXTENSIONS):
                names.add(found.relative_to(root).as_posix())
    return frozenset(names)


def _download_gaps(client, entry_id: str, mode: str):
    """Missing role files of the entry on the attached server, each with its server folder.

    Also returns the roles the server already lists (`present`): they are part of the plan's digest.
    """
    from astrid.core.model_catalog.registry import ModelRegistry

    from .backends.comfy_target import _COMFY_MODEL_FOLDERS, _resolve_roles

    _entry, mode_spec = ModelRegistry.load_default().get_by_mode(entry_id, mode)
    spec = mode_spec.backends.get('local')
    if spec is None or not spec.model_roles:
        raise AttachedDownloadRefused('no_model_roles', f'{entry_id}/{mode} declares no model files to download.')
    info = client.object_info()
    absent = sorted({role.node_class for role in spec.model_roles.values() if role.node_class not in info})
    if absent:
        guidance = ' '.join(issue['message'] for issue in
                            attached_asset_readiness(entry_id, nodes=absent)['issues'])
        raise AttachedDownloadRefused('missing_node', 'This ComfyUI lacks the node(s) ' + ', '.join(absent)
                                      + '. ' + guidance + ' Nothing was downloaded.')
    _resolved, failures = _resolve_roles(spec, info)
    try:
        listed = client.request_json('/internal/folder_paths', timeout=5, response_limit=64 * 1024)
    except Exception:  # noqa: BLE001 - a failed folder lookup only loses the folder
        listed = None
    folders = listed if isinstance(listed, dict) else {}
    gaps = []
    for role, matches in failures.items():
        if len(matches) > 1:
            continue  # ambiguous: the person keeps exactly one; nothing to download
        declaration = spec.model_roles[role]
        key = _COMFY_MODEL_FOLDERS.get((declaration.node_class, declaration.input))
        candidates = folders.get(key) if key else None
        paths = [p for p in ([candidates] if isinstance(candidates, str) else candidates or ())
                 if isinstance(p, str) and p]
        gaps.append({'role': role, 'key': key, 'names': list(declaration.names),
                     'folder': canonical_folder(folders.get(key) if key else None, key),
                     'served': _served_models(info, declaration), 'local': _local_models(paths)})
    present = []
    for role, name in _resolved.items():
        declaration = spec.model_roles[role]
        key = _COMFY_MODEL_FOLDERS.get((declaration.node_class, declaration.input))
        present.append({'role': role, 'key': key, 'name': name,
                        'folder': canonical_folder(folders.get(key) if key else None, key)})
    return gaps, present, spec, info


def _source_url(model) -> tuple[str | None, str]:
    """The URL to fetch a declared model from, or None with the reason no verified source is usable."""
    from .model_downloader import _validate_model

    if model is None:
        return None, 'no verified source is declared'
    try:
        url = model.url or _validate_model(model)[1]
    except Exception:  # noqa: BLE001 - an unusable declaration grants nothing
        return None, 'its declared source is not usable'
    if not _token_safe_source(url):
        return None, 'its source is not https://huggingface.co/, so Astrid will not fetch it'
    return url, ''


def download_peak_bytes(files, partial_bytes=None) -> int:
    """Additional space for completed files and the simultaneous part and staging copy."""
    partial_bytes = partial_bytes or {}
    completed = peak = 0
    for f in files:
        size = f['bytes']
        partial = min(size, max(0, partial_bytes.get((f['folder'], f['file']), 0)))
        peak = max(peak, completed + 2 * size - partial)
        # The retained part already occupied space at the start of the plan.
        completed += size - partial
    return peak


def plan_attached_model_download(client, entry_id: str, mode: str, *, sources=None) -> dict[str, Any]:
    """Read-only: what would be downloaded where. Writes nothing and asks the server only for reads.

    `files` are still missing; `present` are already listed by the server with a verified source. The
    digest covers both (name, URL, SHA-256, size, folder), so a partly finished run keeps the same digest.
    """
    from urllib.parse import urlsplit

    gaps, present, _spec, _info = _download_gaps(client, entry_id, mode)
    sources = _default_sources(entry_id) if sources is None else sources

    files, manual = [], []
    for gap in gaps:
        if gap['key'] and gap['folder'] and gap['served'] != gap['local']:
            # The server's list and this computer's folder disagree: it is not the folder on this computer.
            manual.append({'role': gap['role'], 'file': ' or '.join(gap['names']), 'folder': gap['folder'],
                           'reason': "the folder ComfyUI reports isn't the one on this computer"})
            continue
        model = next((sources[f"{gap['key']}/{name}"] for name in gap['names']
                      if gap['key'] and f"{gap['key']}/{name}" in sources
                      and '/' not in name and '\\' not in name), None)
        url, reason = _source_url(model)
        if url is None or not gap['folder']:
            manual.append({'role': gap['role'], 'file': ' or '.join(gap['names']), 'folder': gap['folder'],
                           'reason': reason or 'no verified source is declared'})
        else:
            files.append({'role': gap['role'], 'file': model.destination.rsplit('/', 1)[-1], 'folder': gap['folder'],
                          'url': url, 'bytes': model.bytes, 'sha256': model.sha256})
    present_files = []
    for row in present:
        if not row['key'] or not row['folder'] or '/' in row['name'] or '\\' in row['name']:
            continue
        model = sources.get(f"{row['key']}/{row['name']}")
        url, _reason = _source_url(model)
        if url is not None:
            present_files.append({'role': row['role'], 'file': row['name'], 'folder': row['folder'],
                                  'url': url, 'bytes': model.bytes, 'sha256': model.sha256})
    host = urlsplit(client.target.url).hostname
    if host not in _LOOPBACK:
        raise AttachedDownloadRefused('not_same_machine', 'This ComfyUI is not on this computer, so nothing is '
            'downloaded for it. ' + ' '.join(i['message'] for i in attached_model_readiness(
                entry_id, [{'role': g['role'], 'file': ' or '.join(g['names']), 'folder': g['folder']}
                           for g in gaps])['issues']))
    problems = [f['folder'] for f in files if not (os.path.isabs(f['folder']) and os.path.isdir(f['folder'])
                                                    and os.access(f['folder'], os.W_OK))]
    if problems:
        raise AttachedDownloadRefused('folder_not_writable', 'The folder ' + problems[0]
            + ' reported by your ComfyUI does not exist on this computer or is not writable; nothing was downloaded.')
    total = sum(f['bytes'] for f in files)
    devices, partials = {}, {}
    for f in files:
        devices.setdefault(os.stat(f['folder']).st_dev, []).append(f)
        part = Path(f['folder']) / f".{f['file']}.astrid-resume"
        try:
            metadata = part.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
            partials[(f['folder'], f['file'])] = min(metadata.st_size, f['bytes'])
    free, enough, peak = None, True, 0
    for group in devices.values():
        space = shutil.disk_usage(group[0]['folder']).free
        free = space if free is None else min(free, space)
        group_peak = download_peak_bytes(group, partials)
        peak += group_peak
        enough = enough and space >= group_peak + DOWNLOAD_MARGIN_BYTES
    wanted = sorted(({key: f[key] for key in ('file', 'folder', 'url', 'bytes', 'sha256')}
                     for f in [*files, *present_files]), key=lambda f: (f['folder'], f['file']))
    body = {'entry': entry_id, 'mode': mode, 'target': client.target.url, 'wanted': wanted, 'manual': manual}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'entry': entry_id, 'mode': mode, 'target': client.target.url, 'files': files, 'present': present_files,
            'manual': manual, 'total_bytes': total, 'margin_bytes': DOWNLOAD_MARGIN_BYTES, 'free_bytes': free,
            'peak_bytes': peak, 'partial_bytes': [{'file': f['file'], 'bytes': partials[(f['folder'], f['file'])]}
                for f in files if partials.get((f['folder'], f['file']), 0)],
            'space_ok': enough, 'plan_sha256': digest}


def render_attached_download_plan(plan: dict[str, Any]) -> str:
    if not plan['files'] and not plan['manual']:
        return f"Nothing is missing for {plan['entry']} {plan['mode']} on your ComfyUI at {plan['target']}; it is ready."
    lines = [f"Missing models for {plan['entry']}/{plan['mode']} on your ComfyUI at {plan['target']}:"]
    for f in plan['files']:
        lines.append(f"  {f['file']}  {_size(f['bytes'])}  -> {f['folder']}  (from {f['url']}, SHA-256 {f['sha256']})")
    for p in plan['present']:
        lines.append(f"  {p['file']}  already on your ComfyUI in {p['folder']}; not downloaded again")
    for m in plan['manual']:
        lines.append(f"  {m['file']}: {m.get('reason', 'no verified source is declared')}; put {m['file']} in "
                     f"{m['folder'] or 'the models folder for ' + str(m['role'])} yourself.")
    if not plan['files']:
        return '\n'.join(lines + ['Nothing can be downloaded.'])
    lines.append(f"Total: {_size(plan['total_bytes'])}; free space: {_size(plan['free_bytes'])}, "
                 f"and {_size(plan['margin_bytes'])} more is kept free as a margin.")
    lines.append(f"At its peak the download needs {_size(plan['peak_bytes'])} because a file being rebuilt "
                 "sits beside its partial copy.")
    if not plan['space_ok']:
        lines.append('Not enough free space for this download; free some space first.')
    lines.append('Nothing has been written. ComfyUI is not restarted and nothing else on it is changed.')
    lines.append(f"To download exactly this, run: astrid generate fetch-models {plan['entry']} {plan['mode']} "
                 f"--comfy-url {plan['target']} --apply {plan['plan_sha256']}")
    return '\n'.join(lines)


def _hard_links_supported(folder: Path) -> bool:
    """Probe with a tiny temporary file: FAT, exFAT and some network mounts cannot hard-link."""
    fd, name = tempfile.mkstemp(dir=folder, prefix='.astrid-link-probe-')
    os.close(fd)
    probe = Path(name)
    twin = probe.with_name(probe.name + '.twin')
    try:
        os.link(probe, twin)
        return True
    except OSError:
        return False
    finally:
        for path in (twin, probe):
            try:
                path.unlink()
            except OSError:
                pass


def _rename_noreplace(staged: Path, final: Path) -> None:
    """Same-volume atomic publication, or refuse without touching the destination."""
    if sys.platform == 'win32':
        # Windows os.rename (unlike os.replace) fails if the destination exists.
        os.rename(staged, final)
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(staged), os.fsencode(final)
    if sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(-100, source, -100, destination, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(source, destination, 0x00000004)  # RENAME_EXCL
    else:
        raise OSError(errno.ENOTSUP, 'Atomic no-replace publication is unavailable', str(final))
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(final))


def _publish(staged: Path, final: Path, *, hard_links: bool) -> None:
    """Publish only verified bytes, never clobber another file or expose a placeholder."""
    try:
        if hard_links:
            try:
                os.link(staged, final)
                return
            except OSError as exc:
                if exc.errno not in {errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV, errno.EMLINK}:
                    raise
        _rename_noreplace(staged, final)
    except FileExistsError as exc:
        raise AttachedDownloadRefused('file_exists', f'{final} appeared while downloading; left untouched.') from exc
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.ENOSYS, errno.EINVAL}:
            raise AttachedDownloadRefused('atomic_publish_unavailable',
                'This model folder cannot atomically publish without replacing files. '
                'Choose a model folder on a filesystem that supports hard links or exclusive rename.') from exc
        raise


def _say(line: str) -> None:
    """Progress goes to stderr, so `--json` keeps stdout to the result alone."""
    print(line, file=sys.stderr, flush=True)


def resume_summary(plan: dict[str, Any]) -> str | None:
    """Describe retained candidate bytes, not a completed checksum verification."""
    retained = sum(row['bytes'] for row in plan.get('partial_bytes', []))
    if retained:
        return (f"Picking up where we left off: {_size(retained)} of {_size(plan['total_bytes'])} done "
                "(retained partial bytes; verified before publication).")
    return None


def _progress(name: str, total: int, *, finished: int = 0, grand_total: int | None = None):
    """Per-file detail and a single cumulative counter, including each completed file."""
    state = {'shown': -1, 'at': time.monotonic()}

    def report(done: int) -> None:
        now = time.monotonic()
        if done > state['shown'] and (
                done == total or done - max(0, state['shown']) >= _PROGRESS_STEP
                or now - state['at'] >= _PROGRESS_SECONDS):
            state['shown'], state['at'] = done, now
            _say(f'  {name}: {_size(done)} of {_size(total)}')
            if grand_total is not None:
                _say(f'Downloading models: {_size(finished + done)} of {_size(grand_total)}')
    return report


def _disk_full(exc: BaseException) -> bool:
    """Retain ENOSPC even through the verified transfer's error wrapping."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _fetch_into_folder(item: dict[str, Any], http_client, *, progress=None) -> int:
    """One verified file via VibeComfy fetch, staged under a temp name in the same folder, then renamed.

    An interrupted transfer keeps its bytes in a `.<file>.astrid-resume` part, so the next run resumes it.
    Returns the byte offset this transfer resumed from.
    """
    from vibecomfy import fetch

    from .asset_alignment import fetch_verified

    folder = Path(item['folder']).resolve(strict=True)
    root, final = folder.parent, folder / item['file']
    part = folder / f".{item['file']}.astrid-resume"
    if part.is_symlink() or (part.exists() and (not part.is_file() or part.stat().st_nlink != 1)):
        raise AttachedDownloadRefused('unsafe_partial', f'{part} is not a plain partial download; it is left untouched.')
    # A unique staging name claimed exclusively (O_EXCL), so a file the person already has is never touched. The
    # empty claim is kept: fetch.download only reuses a non-empty destination and otherwise replaces it with its own
    # temp file, so the name stays this call's own until it is removed below.
    fd, claimed = tempfile.mkstemp(dir=folder, prefix='.' + item['file'] + '.', suffix='.astrid-partial')
    os.close(fd)
    staged = Path(claimed)
    entry = {'name': staged.name, 'subdir': folder.name, 'url': item['url'],
             'sha256': item['sha256'], 'size_bytes': item['bytes']}
    try:
        receipt = fetch._verification_receipt_path(staged, root=root)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    kept = [d for d in (receipt.parent, receipt.parent.parent) if d.exists()]
    try:
        resumed = fetch_verified(entry, staged, root=root, part=part, label=item['file'], client=http_client,
                                 progress=progress)
        _publish(staged, final, hard_links=item.get('hard_links', True))
    finally:
        staged.unlink(missing_ok=True)
        receipt.unlink(missing_ok=True)
        for directory in (receipt.parent, receipt.parent.parent):
            if directory not in kept:
                try:
                    directory.rmdir()
                except OSError:
                    pass
    return resumed


def _stopped(plan: dict[str, Any], done: list[dict[str, Any]], failed: dict[str, Any], exc: Exception) -> AttachedDownloadRefused:
    """Say truthfully what this run finished and what it did not, so the same digest can be confirmed again."""
    from astrid.core.contracts.errors import TLS_VERIFICATION_CODE, coerce_astrid_error

    from .engine_contracts import IntegrityError

    code = exc.code if isinstance(exc, AttachedDownloadRefused) else 'download_failed'
    structured = coerce_astrid_error(exc)
    if structured.code == TLS_VERIFICATION_CODE:
        code = TLS_VERIFICATION_CODE
        exc = structured
    finished = ', '.join(d['file'] for d in done) or 'none (no file was published)'
    rest = ', '.join(f['file'] for f in plan['files'][plan['files'].index(failed) + 1:]) or 'none'
    part = Path(failed['folder']) / f".{failed['file']}.astrid-resume"
    kept = (' Its partial download is kept; the next run resumes it if the server honors Range, '
            'and checks the complete checksum.') if part.is_file() and not part.is_symlink() else ''
    remedy = 'Run the same command again to fetch only what is missing.'
    detail = str(exc)
    if _disk_full(exc):
        code = 'disk_full'
        detail = f'Disk space ran out ({exc})'
        remedy = 'Free disk space first. ' + remedy
    elif isinstance(exc, IntegrityError):
        code = 'checksum_mismatch'
        detail = f"{failed['file']} did not match its locked size or checksum and was refused ({exc})"
        if not part.exists():
            detail += '; its partial copy was removed'
    elif code == 'download_failed' and kept:
        detail = f'Download interrupted ({exc})'
    return AttachedDownloadRefused(code, f"Stopped at {failed['file']}: {detail}.{kept} Finished in this run: {finished}. "
        f"Not downloaded: {rest}. {remedy}")


def _verify_confirmed_present(item: dict[str, Any]) -> dict[str, Any]:
    """Verify one file ComfyUI lists against its digest-bound local declaration."""
    path = Path(item['folder']) / item['file']
    if not path.is_file():
        if path.is_symlink() and not path.exists():
            raise AttachedDownloadRefused('present_file_missing',
                f"{item['file']} is listed by ComfyUI but is missing from {path}; no files were downloaded.")
        if not os.path.lexists(path):
            raise AttachedDownloadRefused('present_file_missing',
                f"{item['file']} is listed by ComfyUI but is missing from {path}; no files were downloaded.")
        raise AttachedDownloadRefused('present_file_unreadable',
            f"{item['file']} is listed by ComfyUI but is not a regular file at {path}; no files were downloaded.")
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open('rb') as stream:
            while block := stream.read(8 << 20):
                size += len(block)
                digest.update(block)
    except FileNotFoundError as exc:
        raise AttachedDownloadRefused('present_file_missing',
            f"{item['file']} is listed by ComfyUI but is missing from {path}; no files were downloaded.") from exc
    except OSError as exc:
        raise AttachedDownloadRefused('present_file_unreadable',
            f"{item['file']} is listed by ComfyUI but could not be verified at {path}: {exc}; "
            "no files were downloaded.") from exc
    actual_sha = digest.hexdigest()
    if size != item['bytes'] or actual_sha != item['sha256']:
        raise AttachedDownloadRefused('present_file_mismatch',
            f"{item['file']} is listed by ComfyUI but does not match the confirmed file at {path} "
            f"(expected {item['bytes']} bytes and SHA-256 {item['sha256']}; found {size} bytes and "
            f"SHA-256 {actual_sha}); no files were downloaded.")
    return {'file': item['file'], 'folder': item['folder'], 'bytes': size, 'sha256': actual_sha}


def _compute_gate(client, plan, *, compute_request=None) -> None:
    """Require a fresh selected compute witness for a managed setup route.

    A legacy person-owned attachment is not a managed install. For a managed
    route we never treat a saved executable, a responding URL, or a cached pass
    as permission to start bulk transfer. The workflow owner must supply the
    actual operator/dtype request; F owns native listener/engine binding and E
    owns its numerical probe. Until those are available this gate is closed.
    """
    from . import gpu_environment, preflight, settings, targets

    def stop(code, message):
        raise AttachedDownloadRefused(code, message + ' Nothing was downloaded.')

    def unknown(message):
        stop('compute_unknown', message + ' Resolve the selected workflow CUDA device and required operations, '
             'then recheck the same target with astrid generate targets --json.')

    try:
        record = targets.read_target()
    except (OSError, ValueError, RuntimeError):
        unknown('The saved target could not be verified; repair its selection first.')
    matching = record is not None and record.endpoint == plan['target']
    managed = (getattr(client.target, 'kind', None) == 'managed'
               or (matching and (record.owner == 'astrid' or record.facts.get('installed_by') == 'astrid')))
    if not managed and compute_request is None:
        return
    if not matching or not record.python or not record.root:
        unknown('The selected target interpreter and root are not verified.')
    if record.owner != 'human':
        unknown('Native compute binding for this managed engine is not yet established.')
    if not isinstance(compute_request, dict) or (compute_request.get('entry'), compute_request.get('mode')) != (
            plan['entry'], plan['mode']):
        unknown('No exact compute request is available for this selected workflow.')
    device = compute_request.get('device')
    backend = compute_request.get('backend')
    operations = compute_request.get('required_operations')
    request, reason, message = gpu_environment._compute_request(record.python, device, backend, operations)
    if request is None:
        unknown(message)
    try:
        placement = settings.placement_default()
        if placement.get('kind') != 'attached' or placement.get('endpoint') != plan['target']:
            unknown('The selected Runtime placement does not match the confirmed target.')
        inspect = getattr(preflight, 'inspect_existing_selection', None)
        observe = getattr(preflight, 'observe_compute_rung', None)
        if not callable(inspect) or not callable(observe):
            unknown('Selected compute observation is not available in this build.')
        selection = targets.TargetSelection(record, 'global', True)
        selection, ladder, _installation, _choices = inspect(selection)
        if not selection.bound or selection.record != record:
            unknown('The selected target changed during inspection.')
        ladder = observe(ladder, selection, device=device, backend=backend,
                         required_operations=operations)
        first_stop = preflight.ladder_stop(ladder)
        if targets.read_target() != record or settings.placement_default() != placement:
            unknown('The selected target or placement changed during compute observation.')
        rung = next(row for row in ladder['rungs'] if row['rung'] == 'computes')
    except AttachedDownloadRefused:
        raise
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, StopIteration):
        unknown('The selected compute evidence could not be verified.')
    evidence = rung.get('observation') or {}
    if first_stop is not None:
        if first_stop.get('rung') == 'computes' and rung.get('state') == 'failed':
            stop('compute_failed', ' '.join(str(value) for value in (
                rung.get('message') or evidence.get('message') or 'Required compute failed.',
                evidence.get('works') or 'Repair the selected environment and recheck compute.') if value))
        unknown(first_stop.get('message') or 'Required compute has not been established.')
    if (ladder.get('through') != 'computes' or rung.get('state') != 'observed'
            or evidence.get('schema') != gpu_environment.COMPUTE_SCHEMA or evidence.get('ok') is not True
            or evidence.get('requested_interpreter') != request['interpreter']
            or evidence.get('device') != device or evidence.get('backend') != backend
            or evidence.get('required_operations') != request['required_operations']
            or any(evidence.get('operations', {}).get(op) is not True for op in operations)):
        unknown('No positive compute receipt matches the selected workflow and interpreter.')


def apply_attached_model_download(client, entry_id: str, mode: str, *, plan_sha256, sources=None,
                                  http_client=None, compute_request=None) -> dict[str, Any]:
    """Download exactly the plan whose digest was confirmed; re-checks everything before the first write."""
    if not isinstance(plan_sha256, str) or not re.fullmatch('[0-9a-f]{64}', plan_sha256):
        raise AttachedDownloadRefused('confirmation_required', 'Run without --apply to see the plan, then pass its '
                                      'plan digest to --apply. Nothing was written.')
    plan = plan_attached_model_download(client, entry_id, mode, sources=sources)
    if plan['plan_sha256'] != plan_sha256:
        raise AttachedDownloadRefused('plan_changed', 'The plan changed since it was shown (files, sources or folders); '
                                      'review the new plan and confirm it. Nothing was written.')
    verified_present = [_verify_confirmed_present(item) for item in plan['present']]
    if not plan['files']:
        if verified_present and not plan['manual']:
            return {'downloaded': [], 'present': [item['file'] for item in verified_present],
                    'done': verified_present, 'total_bytes': 0, 'restarted': False,
                    'next_step': 'All requested model files are present and verified. Nothing needed downloading.'}
        raise AttachedDownloadRefused('nothing_to_download', 'Nothing in the plan can be downloaded.')
    if not plan['space_ok']:
        raise AttachedDownloadRefused('insufficient_space',
            f"Not enough free space: {_size(plan['free_bytes'])} free, need {_size(plan['peak_bytes'])} at its peak plus a "
            f"margin of {_size(plan['margin_bytes'])}. Nothing was written.")
    for f in plan['files']:
        if os.path.lexists(os.path.join(f['folder'], f['file'])):
            raise AttachedDownloadRefused('file_exists', f"{f['file']} already exists in {f['folder']}; it is never "
                                          'overwritten. Nothing was written.')
    _compute_gate(client, plan, compute_request=compute_request)
    # Recheck after potentially slow compute and before any write-capable
    # filesystem probe; digest and capacity are still the original authority.
    checked = plan_attached_model_download(client, entry_id, mode, sources=sources)
    if checked['plan_sha256'] != plan_sha256:
        raise AttachedDownloadRefused('plan_changed', 'The plan changed during compute; review it again. Nothing was written.')
    if not checked['space_ok']:
        raise AttachedDownloadRefused('insufficient_space', 'Not enough free space after the compute check. Nothing was written.')
    if checked['files'] != plan['files'] or checked['present'] != plan['present']:
        raise AttachedDownloadRefused('plan_changed', 'The files changed during compute; review the plan again. Nothing was written.')
    plan = checked
    links = {}
    for f in plan['files']:
        if f['folder'] not in links:
            links[f['folder']] = _hard_links_supported(Path(f['folder']))
        f['hard_links'] = links[f['folder']]
    done = []
    finished = 0
    if summary := resume_summary(plan):
        _say(summary)
    for f in plan['files']:
        _say(f"Downloading {f['file']} ({_size(f['bytes'])}) -> {f['folder']}")
        progress = _progress(f['file'], f['bytes'], finished=finished, grand_total=plan['total_bytes'])
        try:
            resumed = _fetch_into_folder(f, http_client, progress=progress)
        except Exception as exc:  # noqa: BLE001 - every failure is reported with what finished before it
            raise _stopped(plan, done, f, exc) from exc
        progress(f['bytes'])
        finished += f['bytes']
        done.append({'file': f['file'], 'folder': f['folder'], 'bytes': f['bytes'], 'resumed_from_bytes': resumed})
        suffix = f', resumed from {_size(resumed)}' if resumed else ''
        _say(f"Downloaded {f['file']} ({_size(f['bytes'])}{suffix})")
    return {'downloaded': done, 'present': [p['file'] for p in verified_present],
            'done': [*verified_present, *done], 'total_bytes': plan['total_bytes'],
            'restarted': False,
            'next_step': 'No restart needed: ComfyUI re-reads a model folder when its modification time changes, so '
                         'the new files appear on its next /object_info request (refresh the node definitions in an '
                         'open ComfyUI page, or reload it).'}


def main(args) -> int:
    from .backends.comfy_target import ComfyTarget, ComfyTargetClient

    try:
        client = ComfyTargetClient(ComfyTarget(args.comfy_url, 'attached'))
        if args.apply:
            result = apply_attached_model_download(client, args.entry, args.mode, plan_sha256=args.apply)
            text = '\n'.join([*(f"Downloaded {d['file']} -> {d['folder']}" for d in result['downloaded']),
                              result['next_step']])
        else:
            result = plan_attached_model_download(client, args.entry, args.mode)
            text = render_attached_download_plan(result)
    except (AttachedDownloadRefused, ValueError, OSError, KeyError, RuntimeError) as exc:
        print(json.dumps({'error': {'code': getattr(exc, 'code', 'download_failed'), 'message': str(exc)}},
                         sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True) if args.json else text)
    return 0
