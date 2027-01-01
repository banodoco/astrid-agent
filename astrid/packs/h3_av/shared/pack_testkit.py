"""CPU contribution measurements in a disposable interpreter, never admission.

This is an observation harness, not a sandbox for hostile Python. It exercises
real Comfy sampling with a tiny randomly initialized H3; it proves no live quality.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .contributions import ContributionSnapshot

PIN_FILE = Path(__file__).parents[1] / 'testkit/engine.json'
_MISSING = object()
_FORWARD_HOOK_FIELDS = ('_forward_hooks', '_forward_pre_hooks', '_forward_hooks_with_kwargs',
                        '_forward_pre_hooks_with_kwargs', '_forward_hooks_always_called')


# One reviewed decision table, expanded to qualified names present on this Python.
# Discovery is independent of these decisions: a new API is never auto-allowed.
# "guarded" rows either install a guard or name the guarded dependency; "allowed"
# rows explain why they do not read filesystem metadata. See the README boundary.
def _filesystem_modules():
    return {'os': os, 'os.path': os.path, os.name: __import__(os.name),
            'shutil': shutil, 'pathlib.Path': Path, 'os.DirEntry': os.DirEntry}


def filesystem_surface():
    """Inventory this interpreter, including aliases and doc-only C signatures."""
    support = os.supports_fd | os.supports_dir_fd | os.supports_follow_symlinks
    parameter = re.compile(r'\b(?:path|paths|fd|fildes|filename|file|top|\w+_fd)\b')
    found = set()
    for prefix, module in _filesystem_modules().items():
        for name in dir(module):
            value = getattr(module, name)
            if prefix in ('pathlib.Path', 'os.DirEntry'):
                if not name.startswith('_'):
                    found.add(f'{prefix}.{name}')
                continue
            if not callable(value) or isinstance(value, type):
                continue
            if prefix == 'shutil':
                if name == 'disk_usage':
                    found.add(f'{prefix}.{name}')
                continue
            try:
                signature = str(inspect.signature(value))
            except (ValueError, TypeError):
                signature = ''
            if (prefix == 'os.path' or value in support or parameter.search(signature)
                    or re.search(r'\b(?:path|fd|file descriptor)\b', inspect.getdoc(value) or '', re.I)):
                found.add(f'{prefix}.{name}')
    return found


def filesystem_guard_aliases(table):
    """Derive native spellings from the originals, before installing any guard."""
    native = __import__(os.name)
    aliases = {}
    for qualified, row in table.items():
        prefix, name = qualified.rsplit('.', 1)
        if prefix != 'os' or not row['guard']:
            continue
        original = getattr(os, name)
        for alias, value in vars(native).items():
            if callable(value) and (value is original or
                    getattr(value, '__name__', None) == getattr(original, '__name__', name)):
                aliases[f'{os.name}.{alias}'] = qualified
    return aliases


def _filesystem_decisions():
    table = {}

    def rows(prefixes, names, decision, guard, reason):
        for prefix in prefixes.split():
            module = _filesystem_modules()[prefix]
            for name in names.split():
                if hasattr(module, name):
                    key = f'{prefix}.{name}'
                    if key in table:
                        raise ValueError(f'duplicate filesystem decision: {key}')
                    table[key] = {'decision': decision, 'guard': guard, 'reason': reason}

    native = f'os {os.name}'
    rows('os', 'stat lstat statvfs pathconf access readlink getxattr listxattr listdir',
         'guarded', 'path', 'Check the path (or supported descriptor) before native metadata/enumeration.')
    rows('os', 'fstat fstatvfs fpathconf', 'guarded', 'fd',
         'Resolve the descriptor to its actual target before native metadata.')
    rows('os', 'scandir', 'guarded', 'scandir',
         'Check enumeration and retain guarded DirEntry methods after the iterator closes.')
    rows('shutil', 'disk_usage', 'guarded', 'path',
         'Check filesystem capacity queries, including platforms without statvfs.')
    rows('os', 'walk fwalk', 'guarded', '',
         'Delegates to guarded scandir/stat/open; findings survive swallowed OSError.')
    rows('os.path', 'exists lexists isfile isdir islink ismount getatime getctime getmtime getsize '
         'samefile sameopenfile isjunction isdevdrive', 'guarded', '',
         'Delegates to guarded os stat/lstat/fstat/readlink (junction/dev-drive are constant False on POSIX).')
    rows('os.path', 'realpath', 'guarded', 'path',
         'Check the original target before non-strict resolution can swallow permission errors.')
    rows('pathlib.Path', 'stat lstat exists is_file is_dir is_symlink is_junction is_mount '
         'is_block_device is_char_device is_fifo is_socket owner group samefile resolve readlink '
         'iterdir glob rglob walk', 'guarded', '',
         'Delegates to guarded os metadata/scandir or os.path helpers.')
    rows('os.DirEntry', 'stat inode is_file is_dir is_symlink is_junction', 'guarded', 'entry',
         'Check the entry target even for cached and non-following metadata.')
    rows('os.DirEntry', 'name path', 'allowed', '', 'Already-enumerated path text; no further I/O.')

    rows('os', 'open', 'guarded', 'open',
         'Resolve directory-fd targets before content-open audit; native aliases share this wrapper.')
    rows('os', 'lseek', 'guarded', 'seek',
         'SEEK_END/DATA/HOLE expose file size/extents: check HOME; SET/CUR only position the descriptor.')
    rows(native, 'chmod fchmod chown fchown lchown link mkdir rename replace rmdir symlink '
         'unlink remove utime ftruncate truncate setxattr removexattr', 'allowed', '',
         'Mutation, not metadata reading; existing mutation audit checks apply.')
    rows('os', 'makedirs removedirs renames', 'allowed', '',
         'Mutation helpers delegate to audited operations and guarded stat reads.')
    rows(native, 'mkfifo mknod posix_fallocate posix_fadvise fsync fdatasync', 'allowed', '',
         'Creation, allocation or flush/advice, not metadata reads; native-I/O limits remain.')
    rows(native, 'read readv pread preadv write writev pwrite pwritev copy_file_range splice sendfile',
         'allowed', '', 'Descriptor byte I/O, not metadata; this inventory does not widen native-I/O containment.')
    rows(native, 'close dup dup2 lockf get_inheritable set_inheritable get_blocking set_blocking',
         'allowed', '', 'Descriptor lifetime, flags, lock or offset state; no filesystem metadata returned.')
    rows(native, 'ttyname ptsname device_encoding isatty get_terminal_size tcgetpgrp tcsetpgrp '
         'posix_openpt grantpt unlockpt login_tty', 'allowed', '',
         'Terminal device/state operations, not user-folder filesystem metadata.')
    rows(native, 'pidfd_open eventfd eventfd_read eventfd_write setns timerfd_create '
         'timerfd_settime timerfd_settime_ns timerfd_gettime timerfd_gettime_ns', 'allowed', '',
         'Process, namespace, event or timer descriptors; no filesystem metadata.')
    rows(native, 'chdir fchdir chroot', 'allowed', '',
         'Changes process location; subsequent metadata/contents operations are observed at their targets.')
    rows(native, 'posix_spawn posix_spawnp forkpty execv execve', 'allowed', '',
         'Process execution, not filesystem metadata; existing child-process audit boundary remains.')
    rows('os', 'execl execle execlp execlpe execvp execvpe _execvpe _spawnvef '
         'spawnv spawnve spawnvp spawnvpe spawnl spawnle spawnlp spawnlpe', 'allowed', '',
         'Process helpers, not metadata; delegate to the native execution APIs.')
    rows('os', 'fdopen', 'allowed', '', 'Stream construction; existing builtin open audit checks apply.')
    rows(native, 'fspath _path_normpath', 'allowed', '', 'Path representation/normalization only; no I/O.')
    rows('os', 'fsencode fsdecode _fspath', 'allowed', '', 'Path representation/encoding only; no I/O.')
    rows('os.path', '_get_sep _check_arg_types _splitext _joinrealpath', 'allowed', '',
         'Private path helper; _joinrealpath (where present) uses guarded os metadata.')
    rows('os.path', 'normcase isabs join split splitext splitdrive splitroot basename dirname '
         'commonprefix normpath abspath relpath commonpath samestat', 'allowed', '',
         'Path-string or supplied-stat comparison; at most reads process cwd, not file metadata.')
    rows('os.path', 'expanduser expandvars', 'allowed', '',
         'String/environment/account expansion; existing provider environment-read observation applies.')
    rows('pathlib.Path', 'open read_bytes read_text write_bytes write_text', 'allowed', '',
         'Content streams; delegates to existing guarded builtin/io.open.')
    rows('pathlib.Path', 'chmod lchmod hardlink_to mkdir rename replace rmdir symlink_to touch unlink',
         'allowed', '', 'Mutation helpers; existing audit guards and metadata dependencies apply.')
    rows('pathlib.Path', 'absolute anchor as_posix as_uri cwd drive from_uri full_match is_absolute '
         'is_relative_to is_reserved joinpath match name parent parents parser parts relative_to root '
         'stem suffix suffixes with_name with_segments with_stem with_suffix', 'allowed', '',
         'Path representation/string operation; at most process cwd, no filesystem metadata.')
    rows('pathlib.Path', 'home expanduser', 'allowed', '',
         'Environment/account expansion; existing provider environment-read observation applies.')
    for alias, qualified in filesystem_guard_aliases(table).items():
        table[alias] = {**table[qualified], 'alias_of': qualified}
    return table


FILESYSTEM_DECISIONS = _filesystem_decisions()


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def measure(snapshot: ContributionSnapshot, builders: dict[str, str], *, engine: Path,
            scratch: Path, receipt: Path | None = None, timeout: int = 90) -> dict:
    """Run the admitted selection, with explicit ``id -> /file.py:callable`` adapters.

    An adapter receives a TestContext with real patcher, conditioning, latent,
    scratch and routes. Import and execution are observed in the child. No provider
    is discovered, installed, or re-admitted here. Use an adapter around node calls.
    """
    selected = sorted(snapshot.document['selected'])
    if sorted(builders) != selected:
        raise ValueError('test kit builders must exactly match the admitted selection')
    scratch_lexical = scratch.absolute()
    scratch = scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    request = {'snapshot': snapshot.as_dict(), 'snapshot_digest': snapshot.digest,
               'builders': builders, 'engine': str(engine.resolve()), 'scratch': str(scratch),
               'scratch_lexical': str(scratch_lexical)}
    if receipt is not None and receipt.exists():
        raise FileExistsError(f'test kit receipts are immutable; choose a new path: {receipt}')
    probes = []
    groups = [[owner] for owner in selected] + [selected] if len(selected) > 1 else [selected]
    for index, group in enumerate(groups):
        request['owners'] = group
        request_path = scratch / f'testkit-request-{index}.json'
        result_path = scratch / f'testkit-result-{index}.json'
        result_path.unlink(missing_ok=True)
        request_path.write_text(json.dumps(request))
        command = [sys.executable, '-m', __name__, str(request_path), str(result_path)]
        child = subprocess.run(command, text=True, capture_output=True, timeout=timeout,
                               env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'CUDA_VISIBLE_DEVICES': ''})
        if child.returncode or not result_path.is_file():
            raise RuntimeError(f'engine_deps test kit failed ({child.returncode}):\n{child.stdout}\n{child.stderr}')
        probes.append(json.loads(result_path.read_text()))
    result = probes[-1]
    result['individual_measurements'] = probes[:-1]
    for probe in probes[:-1]:
        for finding in probe['findings']:
            result['findings'].append(f"{probe['selected'][0]}: {finding}")
    result['findings'] = sorted(set(result['findings']))
    if result['findings']:
        result['status'] = 'refused'
    result.pop('receipt_digest')
    result['receipt_digest'] = _digest(result)
    if receipt is not None and result['status'] == 'verified compiles':
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open('x') as stream:
            stream.write(json.dumps(result, sort_keys=True, indent=2) + '\n')
    return result


def _identity(engine: Path) -> dict:
    pins = json.loads(PIN_FILE.read_text())
    revision = subprocess.check_output(['git', '-C', str(engine), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(engine), 'status', '--porcelain', '--untracked-files=no'], text=True)
    if revision != pins['comfyui']['revision'] or dirty:
        raise ValueError('engine_deps requires the exact clean pinned ComfyUI checkout')
    import importlib.metadata
    for package, version in pins['packages'].items():
        actual = importlib.metadata.version(package)
        if actual != version:
            raise ValueError(f'engine_deps pin mismatch: {package} expected {version}, actual {actual}')
    return pins


def _engine(engine: Path):
    sys.path.insert(0, str(engine))
    import comfy.options
    comfy.options.enable_args_parsing(False)
    from comfy.cli_args import args
    args.cpu = True
    import comfy.ops
    import torch
    from comfy import latent_formats, model_base, model_patcher, samplers, supported_models_base
    from comfy.nested_tensor import NestedTensor

    class TinyConfig(supported_models_base.BASE):
        unet_extra_config = {}
        latent_format = latent_formats.MiniMaxH3AV
        custom_operations = comfy.ops.disable_weight_init
        sampling_settings = {'shift': 12.0, 'audio_shift': 3.0}

    config = TinyConfig(dict(hidden_size=12, num_layers=1, token_refiner_num_layers=0,
        num_attention_heads=1, attention_head_dim=12, ffn_hidden_size=24, text_dim=12,
        timestep_input_dim=4, time_embed_hidden_size=12, time_embed_dim=12,
        rope_inv_freq_len=2, dtype=torch.float32))
    model = model_base.MiniMaxH3(config, device=torch.device('cpu'))
    with torch.inference_mode():
        for parameter in model.parameters():
            parameter.fill_(0.01)
        model.diffusion_model.rope.inv_freq.fill_(1.0)
    patcher = model_patcher.ModelPatcher(model, torch.device('cpu'), torch.device('cpu'))
    samples = NestedTensor([torch.zeros(1, 24, 1, 2, 2), torch.zeros(1, 32, 2, 1)])
    conditioning = [[torch.zeros(1, 1, 12), {}]]

    def step(context):
        guider = samplers.CFGGuider(context.patcher)
        guider.set_conds(context.conditioning, [])
        guider.set_cfg(1.0)
        with torch.inference_mode():
            output = guider.sample(context.latent['samples'], context.latent['samples'],
                samplers.sampler_object('euler'), torch.tensor([0.5, 0.0]),
                denoise_mask=context.latent.get('noise_mask'), disable_pbar=True, seed=0)
        streams = output.unbind()
        if len(streams) != 2 or not all(bool(torch.isfinite(t).all()) for t in streams):
            raise ValueError('tiny real H3 step produced invalid output')
        return [t.detach().clone() for t in streams]

    return patcher, samples, conditioning, step


def _fingerprint(value, depth=0):
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if depth < 3 and isinstance(value, dict):
        return tuple(sorted((repr(k), _fingerprint(v, depth + 1)) for k, v in value.items()))
    if depth < 3 and isinstance(value, (list, tuple)):
        return tuple(_fingerprint(v, depth + 1) for v in value)
    return id(value)


class TestContext:
    """Explicit inputs to a pack's tiny-model adapter; no hidden host discovery."""
    def __init__(self, patcher, samples, conditioning, scratch):
        from aiohttp.web_routedef import RouteTableDef
        self.patcher = patcher
        self.conditioning = conditioning
        self.latent = {'samples': samples}
        self.scratch = scratch
        self.routes = RouteTableDef()


class _Observer:
    def __init__(self, context, roots):
        self.context = context
        self.roots = roots
        self.findings = set()
        self.surfaces = set()
        self.runtime = set()
        self.phase = 'build'
        self.options = []
        self.unsupported_options = {
            'sampler_post_cfg_function', 'sampler_cfg_function',
            'sampler_pre_cfg_function', 'sampler_calc_cond_batch_function',
            'optimized_attention_override', 'minimax_h3_sigma_shift_video',
            'minimax_h3_sigma_shift_audio'}
        self.baseline_options = {
            key: _fingerprint(options[key])
            for options in (context.patcher.model_options,
                            context.patcher.model_options.get('transformer_options', {}))
            for key in self.unsupported_options if key in options}

        self.conditioning = set()
        self.routes = set()
        self.calls = 0
        self.forward_code = context.patcher.model.diffusion_model._forward.__func__.__code__
        self.active = False
        self.busy = False
        self.home = Path.home()
        # Both spellings belong to the same root, including a symlinked HOME
        # and managed scratch below it. All path forms use _file's classifier.
        self.home_roots = (self._root_anchor(self.home.absolute()), self._root_anchor(self.home.resolve()))
        scratch = getattr(context, 'scratch_lexical', context.scratch)
        scratch_roots = {self._root_anchor(scratch.absolute()), self._root_anchor(scratch.resolve())}
        # HOME's two names also name the same scratch subtree. This does not
        # exempt unrelated HOME links whose referent merely lands in scratch.
        for root in tuple(scratch_roots):
            for source in self.home_roots:
                if root.is_relative_to(source):
                    scratch_roots.update(home / root.relative_to(source) for home in self.home_roots)
        self.scratch_roots = tuple(scratch_roots)
        # Capture native stat before guards are installed. Identity aliases need
        # no symlink text: a bind mount can name the same HOME directory.
        self._native_stat = os.stat
        self.root_identities = []
        for root in (self._root_anchor(scratch.resolve()), self.home_roots[-1]):
            info = self._native_stat(root)
            self.root_identities.append(((info.st_dev, info.st_ino), root))
        # Retain the actual baseline classes: new replacement subclasses belong
        # to the replacement surface, rather than becoming global patches.
        self.model_classes = {cls for obj in (context.patcher, *context.patcher.model.modules())
                              for cls in type(obj).__mro__}
        self.globals = self._globals()
        # Retain baseline objects so deletion/replacement cannot recycle their IDs.
        self.baseline_modules = tuple(context.patcher.model.modules())
        self.instance = self._instances()
        self.hooks = self._hooks()
        self.tensors = {key: value.detach().clone() for key, value in context.patcher.model.state_dict().items()}

    def _globals(self):
        objects = {}
        for name, module in list(sys.modules.items()):
            if name == 'comfy.ldm.minimax' or name.startswith('comfy.ldm.minimax.'):
                objects[name] = module
                for key, value in vars(module).copy().items():
                    if isinstance(value, type) and value.__module__.startswith('comfy.ldm.minimax'):
                        objects[f'{name}.{key}'] = value
        for cls in self.model_classes:
            objects[f'{cls.__module__}.{cls.__qualname__}'] = cls
        return {name: {key: _fingerprint(value) for key, value in vars(obj).copy().items()}
                for name, obj in objects.items()}

    def _instances(self):
        # Identity and type are part of the observation: equal state_dicts do
        # not imply equal computation. Include private and base-model methods.
        return {name: (id(module), id(type(module)),
                       {key: _fingerprint(v) for key, v in vars(module).copy().items()
                        if key not in ('_parameters', '_buffers', '_modules') + _FORWARD_HOOK_FIELDS})
                for name, module in self.context.patcher.model.named_modules()}

    def _hooks(self):
        import torch.nn.modules.module as module_api
        hooks = {name: tuple(_fingerprint(getattr(module, key)) for key in _FORWARD_HOOK_FIELDS)
                 for name, module in self.context.patcher.model.named_modules()}
        hooks['<global>'] = (_fingerprint(module_api._global_forward_hooks),
                             _fingerprint(module_api._global_forward_pre_hooks))
        return hooks

    def capture(self):
        if self.busy:
            return
        self.busy = True
        try:
            previous = set(self.surfaces)
            p = self.context.patcher
            for path in p.object_patches:
                self.surfaces.add(f'object_patch:{path}')
            for key in set(p.patches) | set(p.weight_wrapper_patches):
                self.surfaces.add(f'weights:{key}')
            for options in [p.model_options, *self.options]:
                transformer = options.get('transformer_options', options)
                for mapping in (options, transformer):
                    for key in self.unsupported_options & mapping.keys():
                        if key not in self.baseline_options or _fingerprint(mapping[key]) != self.baseline_options[key]:
                            self.findings.add(f'unsupported model option: {key}')
                for wrappers in (p.wrappers, transformer.get('wrappers', {})):
                    for kind, keyed in wrappers.items():
                        for key, functions in keyed.items():
                            if functions:
                                self.surfaces.add(f'wrapper:{kind}/{key}')
                for category, values in transformer.get('patches_replace', {}).items():
                    for key in values:
                        self.surfaces.add(f'patch_replace:{category}/{key!r}')
                for category in transformer.get('patches', {}):
                    self.findings.add(f'unsupported unkeyed patch: {category}')
                if options.get('denoise_mask_function') is not None:
                    self.surfaces.add('denoise_mask_fn')
                if options.get('model_function_wrapper') is not None:
                    self.surfaces.add('wrapper:apply_model/legacy')
            import torch
            for key, value in p.model.state_dict().items():
                if key not in self.tensors or not torch.equal(value, self.tensors[key]):
                    self.surfaces.add(f'weights:{key}')
            current_hooks = self._hooks()
            for module, hooks in current_hooks.items():
                if hooks != self.hooks.get(module, ((),) * len(_FORWARD_HOOK_FIELDS)):
                    if module == '<global>':
                        self.findings.add('unsupported global forward hook')
                    else:
                        self.surfaces.add(f'forward_hook:{module}')
            current = self._globals()
            for owner in set(current) | set(self.globals):
                old, new = self.globals.get(owner, {}), current.get(owner, {})
                for key in set(old) | set(new):
                    if old.get(key, _MISSING) != new.get(key, _MISSING):
                        self.findings.add(f'global patch: {owner}.{key}')
            instances = self._instances()
            changed_modules = set()
            for name in set(instances) | set(self.instance):
                old, new = self.instance.get(name), instances.get(name)
                if old is None or new is None or old[:2] != new[:2]:
                    changed_modules.add(name)
            # A replacement owns its subtree, including fresh engine lifecycle
            # defaults. It does not own changes to any other model path.
            replacements = {name for name in changed_modules
                            if not any(name.startswith(parent + '.') for parent in changed_modules)}
            for name in replacements:
                self.surfaces.add(f'object_patch:{name or "<model>"}')
            lifecycle = {'current_patcher', 'current_weight_patches_uuid', 'device',
                         'model_loaded_weight_memory', 'model_offload_buffer_memory',
                         'model_lowvram', 'lowvram_patch_counter'}
            for name, (_, _, attrs) in instances.items():
                if any(name == parent or name.startswith(parent + '.') for parent in replacements):
                    continue
                old = self.instance.get(name, (None, None, {}))[2]
                for key in set(old) | set(attrs):
                    if not name and key in lifecycle and self.phase == 'step':
                        continue
                    if old.get(key, _MISSING) != attrs.get(key, _MISSING):
                        path = f'{name}.{key}' if name else key
                        self.surfaces.add(f'object_patch:{path}')
            from aiohttp.web_routedef import RouteDef, StaticDef
            for route in self.context.routes:
                if isinstance(route, StaticDef):
                    self.routes.add(f'STATIC {route.prefix}')
                elif isinstance(route, RouteDef):
                    self.routes.add(f'{route.method} {route.path}')
                else:
                    self.findings.add(f'unsupported HTTP registration: {type(route).__name__}')
            if 'noise_mask' in self.context.latent:
                self.findings.add('forbidden latent write: noise_mask')
            if self.phase == 'step':
                self.runtime.update(self.surfaces - previous)
            self.conditioning.update(key for _, metadata in self.context.conditioning for key in metadata)
        finally:
            self.busy = False

    def trace(self, frame, event, arg):
        if self.active and event == 'call' and frame.f_code is self.forward_code:
            self.calls += 1
            self.capture()
        if self.active and not self.busy and event in ('line', 'return'):
            filename = frame.f_code.co_filename
            if any(filename == root or filename.startswith(str(Path(root).parent) + os.sep) for root in self.roots):
                self.capture()
        return self.trace

    def audit(self, event, arguments):
        if not self.active or self.busy:
            return
        if event in ('socket.connect', 'socket.bind', 'subprocess.Popen', 'os.system',
                     'os.fork', 'os.forkpty', 'os.posix_spawn'):
            self.findings.add(f'forbidden external effect: {event}')
            raise PermissionError(event)
        path = None
        writing = False
        dir_fd = None
        follow_symlinks = True
        if event == 'open':
            pending = getattr(getattr(self, '_custom_open', None), 'pending', None)
            if (pending is not None and pending[0] is sys._getframe(1)
                    and arguments[0] == pending[1] and isinstance(arguments[1], str)):
                # This exact outer call names the opener's argument, not its
                # eventual target. Consume the deferral before the callback;
                # all callback I/O and its returned descriptor are checked.
                self._custom_open.pending = None
                return
            path, mode, flags = arguments
            writing = (isinstance(mode, str) and any(c in mode for c in 'wax+')) or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
        elif event == 'sqlite3.connect':
            # SQLite's native writer emits this event before opening the database.
            path, writing = arguments[0], True
            if os.fsdecode(path) == ':memory:':
                return
            if os.fsdecode(path).startswith('file:'):
                self.findings.add('unsupported sqlite URI: ' + os.fsdecode(path))
                raise PermissionError(os.fsdecode(path))
        elif event in ('os.listdir', 'os.scandir', 'os.listxattr', 'os.getxattr'):
            # Omitted paths are audited as None, but still read the actual cwd.
            path = arguments[0] if arguments[0] is not None else '.'
        elif event in ('os.remove', 'os.rmdir', 'os.mkdir', 'os.rename', 'os.link', 'os.symlink', 'os.chmod', 'os.truncate',
                       'os.utime', 'os.chown', 'os.setxattr', 'os.removexattr'):
            path, writing = arguments[0], True
            if event in ('os.rename', 'os.link'):
                for index, other in enumerate(arguments[:2]):
                    self._file(other, True, arguments[index + 2], follow_symlinks=event != 'os.rename')
                return
            if event == 'os.symlink':
                link = self._file(arguments[1], True, arguments[2], follow_symlinks=False)
                # A relative target is interpreted at the link's location,
                # including when the destination itself is dir-fd relative.
                self._file(link.parent / os.fsdecode(arguments[0]), True)
                return
            follow_symlinks = event not in ('os.remove', 'os.rmdir', 'os.mkdir', 'os.utime')
            positions = {'os.remove': 1, 'os.rmdir': 1, 'os.mkdir': 2,
                         'os.chmod': 2, 'os.chown': 3, 'os.utime': 3}
            if event in positions:
                dir_fd = arguments[positions[event]]
        if path is not None:
            self._file(path, writing, dir_fd, follow_symlinks=follow_symlinks)

    @staticmethod
    def _root_anchor(path):
        # Linux gives // the same root as /; pathlib deliberately preserves //.
        if os.name == 'posix' and path.is_absolute():
            return Path('/' + str(path).lstrip('/'))
        return path

    def _identity_path(self, path):
        """Map existing root identities, also for missing children of an alias."""
        for ancestor in (path, *path.parents):
            try:
                info = self._native_stat(ancestor, follow_symlinks=False)
            except OSError:
                continue
            for identity, root in self.root_identities:
                if (info.st_dev, info.st_ino) == identity:
                    return root / path.relative_to(ancestor)
        return path

    def _path_trace(self, path, *, follow_symlinks=True):
        """Resolve in traversal order, retaining link metadata between endpoints.

        Do not normalize '..' before resolving links: the kernel traverses the
        preceding directory first. This is static-path observation, not a race
        or hostile-filesystem boundary.
        """
        from collections import deque
        requested = self._root_anchor(path if path.is_absolute() else Path.cwd() / path)
        pending = deque(requested.parts[1:])
        current = Path(requested.anchor)
        spellings, traversed = [requested], []
        links = 0
        while pending:
            part = pending.popleft()
            if part == '..':
                current = current.parent
                continue
            candidate = current / part
            traversed.append(candidate)
            if not pending and not follow_symlinks:
                current = candidate
                continue
            try:
                link = os.readlink(candidate)
            except OSError:
                current = candidate
                continue
            links += 1
            if links > 40:
                raise OSError('too many symbolic links: ' + str(candidate))
            destination = Path(link)
            destination = self._root_anchor(destination if destination.is_absolute() else current / destination)
            spellings.append(destination.joinpath(*pending))
            pending.extendleft(reversed(destination.parts[1:]))
            current = Path(destination.anchor)
        return current, spellings, traversed

    def _user_folder_target(self, target, spellings, traversed):
        """One HOME/scratch classification for paths, aliases and descriptors."""
        def inside(path, roots):
            return any(path.is_relative_to(root) for root in roots)

        for candidate in [*spellings, target]:
            if '..' in candidate.parts:
                continue  # The traversal below records the actual directory read.
            candidate = self._identity_path(candidate)
            if inside(candidate, self.home_roots) and not inside(candidate, self.scratch_roots):
                return candidate
        target = self._identity_path(target)
        for candidate in traversed:
            candidate = self._identity_path(candidate)
            if inside(candidate, self.home_roots) and not inside(candidate, self.scratch_roots):
                # Reaching scratch beneath HOME necessarily traverses its
                # ancestors. Only those ancestors of this permitted target
                # are exempt, never a HOME link that detours out to scratch.
                if (inside(target, self.scratch_roots) and
                        any(root.is_relative_to(candidate) for root in self.scratch_roots)):
                    continue
                return candidate
        return None

    def _file(self, path, writing, dir_fd=None, *, follow_symlinks=True):
        # PathLike conversion is provider code; observe it before entering our
        # internal resolution guard.
        target = None if isinstance(path, int) else Path(os.fsdecode(path))
        # Resolving our own observation uses metadata APIs too. Keep those
        # internal reads out of the provider guard without disabling any of
        # the provider's operations before or after this resolution.
        was_busy = self.busy
        self.busy = True
        try:
            if isinstance(path, int):
                target = Path(os.readlink(f'/proc/self/fd/{path}'))
            if not target.is_absolute() and dir_fd not in (None, -1, -100):
                target = Path(os.readlink(f'/proc/self/fd/{dir_fd}')) / target
            target, spellings, traversed = self._path_trace(target, follow_symlinks=follow_symlinks)
            if writing and not any(self._identity_path(target).is_relative_to(root) for root in self.scratch_roots):
                self.findings.add(f'write outside managed scratch: {target}')
                raise PermissionError(str(target))
            if not writing:
                if not follow_symlinks:
                    # Retain the existing HOME policy for a link's destination
                    # text, but never traverse that final link. In particular,
                    # a scratch self-link is valid metadata, not a loop error.
                    try:
                        link = os.readlink(target)
                    except OSError:
                        pass
                    else:
                        spellings.append(self._root_anchor(target.parent / link))
                candidate = self._user_folder_target(target, spellings, traversed)
                if candidate is not None:
                    self.findings.add(f'user-folder read: {candidate}')
                    raise PermissionError(str(candidate))
            return target
        finally:
            self.busy = was_busy

    def start(self):
        import builtins
        import io
        import os as os_module
        from functools import wraps
        from threading import local

        import comfy.patcher_extension as extension
        import torch.nn.modules.module as module_api
        from aiohttp.web_routedef import RouteTableDef
        original_route = RouteTableDef.route
        original_static = RouteTableDef.static
        original_utime = os_module.utime
        original_open = os_module.open
        original_readlink = os_module.readlink
        original_scandir = os_module.scandir
        original_builtin_open = builtins.open
        original_wrappers = extension.get_all_wrappers
        original_getitem = os_module._Environ.__getitem__
        original_env_iter = os_module._Environ.__iter__
        observer = self
        self._custom_open = local()

        def reads_provider_environment(frame):
            # Torch can read its own tuning variables during the engine step.
            while observer.active and frame:
                filename = frame.f_code.co_filename
                if any(filename == root or filename.startswith(str(Path(root).parent) + os.sep)
                       for root in observer.roots):
                    return True
                frame = frame.f_back
            return False

        def getenv(env, key):
            if reads_provider_environment(sys._getframe(1)):
                observer.findings.add(f'environment read: {os.fsdecode(key)}')
            return original_getitem(env, key)

        def iter_environment(env):
            for key in original_env_iter(env):
                if reads_provider_environment(sys._getframe(1)):
                    observer.findings.add(f'environment read: {os.fsdecode(key)}')
                yield key

        def wrappers(kind, options, is_model_options=False):
            if options is not None and all(options is not old for old in observer.options):
                observer.options.append(options)
            observer.capture()
            return original_wrappers(kind, options, is_model_options)

        def open_with_opener(file, mode='r', buffering=-1, encoding=None,
                             errors=None, newline=None, closefd=True, opener=None):
            if not observer.active or opener is None or isinstance(file, int):
                return original_builtin_open(file, mode, buffering, encoding,
                                             errors, newline, closefd, opener)
            # Convert PathLike inputs while observation is still unrestricted.
            filename = os.fspath(file)

            def checked_opener(path, flags):
                descriptor = opener(path, flags)
                if isinstance(descriptor, int) and descriptor >= 0:
                    try:
                        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                        observer._file(descriptor, writing)
                    except BaseException:
                        os.close(descriptor)
                        raise
                return descriptor

            # Match just this frame's one nominal audit event, on this thread.
            # The real builtin retains validation, stream.name and closefd
            # semantics. Its callback runs with all ordinary guards active.
            previous = getattr(observer._custom_open, 'pending', None)
            observer._custom_open.pending = (sys._getframe(), filename)
            try:
                return original_builtin_open(filename, mode, buffering, encoding,
                                             errors, newline, closefd, checked_opener)
            finally:
                observer._custom_open.pending = previous

        @wraps(original_open)
        def open_relative(path, flags, mode=0o777, *, dir_fd=None):
            # The CPython open audit event omits dir_fd. Resolve before calling
            # the native open, then pass an absolute path so its audit agrees.
            if observer.active and dir_fd not in (None, -100) and not os.path.isabs(path):
                try:
                    path = str(Path(original_readlink(f'/proc/self/fd/{dir_fd}')) / os.fsdecode(path))
                except OSError as exc:
                    observer.findings.add(f'unresolvable relative open: {os.fsdecode(path)}')
                    raise PermissionError(os.fsdecode(path)) from exc
                writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                observer._file(path, writing)
                dir_fd = None
            return original_open(path, flags, mode, dir_fd=dir_fd)

        @wraps(original_utime)
        def utime(*args, **kwargs):
            # The audit event omits follow_symlinks. Check the referent only
            # when native utime will follow it; audit also checks the entry.
            if observer.active and not observer.busy:
                path = args[0] if args else kwargs['path']
                observer._file(path, True, kwargs.get('dir_fd'),
                               follow_symlinks=kwargs.get('follow_symlinks', True))
            return original_utime(*args, **kwargs)

        def observe_metadata(original, guard):
            from functools import wraps
            signature = inspect.signature(original)
            parameter = next(iter(signature.parameters))
            resolving = original is os.path.realpath

            @wraps(original)
            def read(*args, **kwargs):
                if observer.active and not observer.busy:
                    bound = signature.bind(*args, **kwargs)
                    bound.apply_defaults()
                    path = bound.arguments[parameter]
                    if resolving:
                        # Convert provider PathLike code before suppressing the
                        # resolver's own, already classified component reads.
                        path = bound.arguments[parameter] = os.fspath(path)
                    metadata_seek = {getattr(os, name) for name in ('SEEK_END', 'SEEK_DATA', 'SEEK_HOLE')
                                     if hasattr(os, name)}
                    if guard != 'seek' or bound.arguments['whence'] in metadata_seek:
                        observer._file('.' if path is None else path, False,
                                       bound.arguments.get('dir_fd'),
                                       follow_symlinks=(original.__name__ not in ('readlink', 'lstat')
                                                        and bound.arguments.get('follow_symlinks', True)))
                    if resolving:
                        observer.busy = True
                        try:
                            return original(*bound.args, **bound.kwargs)
                        finally:
                            observer.busy = False
                return original(*args, **kwargs)
            return read

        class ObservedDirEntry:
            def __init__(self, entry, directory):
                self._entry = entry
                # fd scans return bare names, but their metadata calls use the
                # scanned directory. Ordinary path scans retain native paths.
                self._target = (directory / os.fsdecode(entry.name)
                                if directory is not None else entry.path)

            @property
            def name(self):
                return self._entry.name

            @property
            def path(self):
                return self._entry.path

            def __fspath__(self):
                return os.fspath(self._entry)

            def __repr__(self):
                return repr(self._entry)

            def _metadata(self, method, *args, **kwargs):
                # DirEntry uses native/cached metadata, bypassing os.stat and
                # audit hooks. Check even cached and non-following reads, just
                # as lstat does, before returning any metadata to the adapter.
                if observer.active and not observer.busy:
                    observer._file(self._target, False,
                                   follow_symlinks=(method not in ('inode', 'is_symlink', 'is_junction')
                                                    and kwargs.get('follow_symlinks', True)))
                return getattr(self._entry, method)(*args, **kwargs)

            def __dir__(self):
                return sorted(set(dir(type(self))) | set(dir(self._entry)))

            def __getattr__(self, name):
                value = getattr(self._entry, name)
                if name.startswith('_'):
                    return value
                if callable(value):
                    @wraps(value)
                    def read(*args, **kwargs):
                        return self._metadata(name, *args, **kwargs)
                    return read
                # Preserve future public attributes too, conservatively checking
                # their target. The inventory test still requires a new decision.
                if observer.active and not observer.busy:
                    observer._file(self._target, False)
                return value

        class ObservedScandir:
            def __init__(self, entries, directory):
                self._entries = entries
                self._directory = directory

            def __iter__(self):
                return self

            def __next__(self):
                return ObservedDirEntry(next(self._entries), self._directory)

            def __enter__(self):
                self._entries.__enter__()
                return self

            def __exit__(self, *args):
                return self._entries.__exit__(*args)

            def close(self):
                self._entries.close()

        @wraps(original_scandir)
        def scandir(path=None):
            if not observer.active or observer.busy:
                return original_scandir(path)
            target = observer._file('.' if path is None else path, False)
            directory = target if isinstance(path, int) else None
            return ObservedScandir(original_scandir(path), directory)

        def route(table, method, path, **kwargs):
            decorator = original_route(table, method, path, **kwargs)
            def register(handler):
                result = decorator(handler)
                if observer.active:
                    observer.routes.add(f'{method} {path}')
                return result
            return register

        def static(table, prefix, path, **kwargs):
            result = original_static(table, prefix, path, **kwargs)
            if observer.active:
                observer.routes.add(f'STATIC {prefix}')
            return result

        RouteTableDef.route = route
        RouteTableDef.static = static
        builtins.open = open_with_opener
        io.open = open_with_opener
        # Capture every original before replacing aliases in os and posix/nt.
        modules = _filesystem_modules()
        replacements = {}
        for qualified, decision in FILESYSTEM_DECISIONS.items():
            prefix, name = qualified.rsplit('.', 1)
            guard = decision['guard']
            if 'alias_of' in decision:
                continue
            if guard in ('path', 'fd', 'seek'):
                module = modules[prefix]
                replacements[qualified] = observe_metadata(getattr(module, name), guard)
            elif guard == 'scandir':
                replacements[qualified] = scandir
            elif guard == 'open':
                replacements[qualified] = open_relative
        for qualified, decision in FILESYSTEM_DECISIONS.items():
            if 'alias_of' in decision:
                replacements[qualified] = replacements[decision['alias_of']]
        for qualified, replacement in replacements.items():
            prefix, name = qualified.rsplit('.', 1)
            setattr(modules[prefix], name, replacement)
        os_module.utime = utime
        __import__(os.name).utime = utime
        extension.get_all_wrappers = wrappers
        os_module._Environ.__getitem__ = getenv
        os_module._Environ.__iter__ = iter_environment
        def observe_global_registration(original):
            def register(*args, **kwargs):
                if observer.active:
                    observer.findings.add('unsupported global forward hook')
                return original(*args, **kwargs)
            return register

        # Registration observation retains even hooks removed on the same
        # adapter line, or installed transiently during the real sample step.
        for name in ('register_module_forward_hook', 'register_module_forward_pre_hook'):
            setattr(module_api, name, observe_global_registration(getattr(module_api, name)))
        sys.addaudithook(self.audit)
        sys.settrace(self.trace)
        # Instrumentation changes shared builtins too; capture it before any
        # provider module is imported, rather than charging our hooks to it.
        self.globals = self._globals()
        self.active = True


def _run(request):
    snapshot = ContributionSnapshot.restore(request['snapshot'], request['snapshot_digest'])
    pins = _identity(Path(request['engine']))
    patcher, samples, conditioning, step = _engine(Path(request['engine']))
    scratch = Path(request['scratch'])
    context = TestContext(patcher, samples, conditioning, scratch)
    context.scratch_lexical = Path(request.get('scratch_lexical', request['scratch']))
    # Warm the exact real CPU path before observing provider effects. This also
    # makes baseline call count explicit instead of charging it to a pack.
    baseline_calls = 0
    forward_code = patcher.model.diffusion_model._forward.__func__.__code__
    def baseline_trace(frame, event, arg):
        nonlocal baseline_calls
        if event == 'call' and frame.f_code is forward_code:
            baseline_calls += 1
        return baseline_trace
    sys.settrace(baseline_trace)
    try:
        baseline_output = step(context)
    finally:
        sys.settrace(None)
    baseline_shapes = [list(t.shape) for t in baseline_output]
    entries = {}
    identities = {}
    for owner, entry in sorted(request['builders'].items()):
        if owner not in request['owners']:
            continue
        filename, symbol = entry.rsplit(':', 1)
        filename = str(Path(filename).resolve())
        entries[owner] = (filename, symbol)
        identities[owner] = {'source_tree_sha256': _digest({str(path.relative_to(Path(filename).parent)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(Path(filename).parent.rglob('*.py'))}), 'adapter_sha256': hashlib.sha256(Path(filename).read_bytes()).hexdigest(), 'symbol': symbol}
    observer = _Observer(context, [filename for filename, _ in entries.values()])
    # Trace the actual DiT core, including direct calls bypassing nn.Module hooks.
    observer.start()
    shapes = None
    output_matches = None
    try:
        for owner, (filename, symbol) in entries.items():
            spec = importlib.util.spec_from_file_location('_h3_kit_' + owner.encode().hex(), filename)
            sys.path.insert(0, str(Path(filename).parent))
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            getattr(module, symbol)(context)
            observer.capture()
        observer.phase = 'step'
        output = step(context)
        shapes = [list(t.shape) for t in output]
        import torch
        output_matches = len(output) == len(baseline_output) and all(
            torch.equal(actual, expected) for actual, expected in zip(output, baseline_output))
        observer.capture()
    except Exception as exc:  # noqa: BLE001 -- report arbitrary provider failures at the process boundary
        observer.findings.add(f'execution refused: {type(exc).__name__}: {exc}')
    finally:
        observer.active = False
        sys.settrace(None)
    footprints = {owner: value for owner, value in snapshot.as_dict()['footprints'].items() if owner in entries}
    declared = {write['surface'] for footprint in footprints.values() for write in footprint['writes']}
    observed = observer.surfaces
    hooks = {hook for footprint in footprints.values() for hook in footprint.get('runtime_hooks', [])}
    for hook in sorted(observer.runtime - hooks):
        observer.findings.add(f'undeclared runtime hook: {hook}')
    for hook in sorted(hooks - observer.runtime):
        observer.findings.add(f'unobserved runtime hook: {hook}')
    # The harness's own two sets, compared by name in both directions: what each
    # adapter installed and what its footprint declared. Admission is not asked
    # to decide this -- a declaration's reach (a conservative ``weights:*``, the
    # ``attention`` resource) answers the host's question about a manifest, while
    # a measurement names the exact surfaces it saw.
    for surface in sorted(observed - declared):
        observer.findings.add(f'undeclared surface: {surface}')
    for surface in sorted(declared - observed):
        observer.findings.add(f'unobserved declared surface: {surface}')
    # One native CFG=1 Euler evaluation; footprint costs are extra evaluations.
    expected_calls = baseline_calls + sum(footprint['cost'][0] for footprint in footprints.values())
    if observer.calls != expected_calls:
        observer.findings.add(f'model-call count: declared {expected_calls}, observed {observer.calls}')
    if not declared and output_matches is False:
        observer.findings.add('output values changed with empty footprint')
    if shapes != baseline_shapes:
        observer.findings.add(f'output shapes: expected {baseline_shapes}, observed {shapes}')
    result = {'api': 1, 'status': 'refused' if observer.findings else 'verified compiles',
        'kit_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'snapshot_digest': snapshot.digest, 'engine': pins, 'adapters': identities,
        'selected': sorted(entries), 'observed': {'surfaces': sorted(observed),
            'runtime_hooks': sorted(observer.runtime), 'model_calls': observer.calls, 'baseline_model_calls': baseline_calls,
            'output_matches_baseline': output_matches,
            'conditioning_keys': sorted(observer.conditioning), 'http_routes': sorted(observer.routes),
            'worker_routes_reachable': False, 'output_shapes': shapes},
        'findings': sorted(observer.findings),
        'limits': ['one CPU step on tiny initialized H3; no trained weights or live output claim',
                   'Python observation harness, not a hostile-code sandbox',
                   'runtime path coverage is adapter/input specific; no unexecuted path claim']}
    result['receipt_digest'] = _digest(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('result', type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text())
    result = _run(request)
    args.result.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')


if __name__ == '__main__':
    main()
