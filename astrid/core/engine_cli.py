"""Canonical engine planning and execution CLI.

The backend seam deliberately has no production implementation until the A2
local context and P2-SELF orchestration have been reviewed and integrated.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import time
from dataclasses import fields, is_dataclass
from collections.abc import Mapping

from astrid.core.generation.engine_contracts import (
    EngineError, RecipeValidationError, UnsafePathError, UnsupportedPlacement, UnsupportedPlatform,
    custody_diagnostics, custody_message, engine_reason,
)
from astrid.core.generation.engine_recipe import load_recipe
from astrid.core.generation.engine_runner import (
    _disk_anchor, engine_status, install_engine, plan_install,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Do not echo untrusted command-line values (which might contain secrets).
        self.exit(2, 'astrid engines: invalid or missing arguments; use --help\n')


def _parser():
    parser = _Parser(prog='astrid engines', description='Plan or inspect a canonical engine installation.')
    commands = parser.add_subparsers(dest='command', required=True, parser_class=_Parser)
    for name in ('install', 'status'):
        command = commands.add_parser(name)
        command.add_argument('engine', help='Engine ID, for example comfyui')
        command.add_argument('--platform', default='linux-x86_64-cu130',
                             help='Target platform (default: linux-x86_64-cu130)')
        command.add_argument('--placement', choices=('local', 'runpod'), default='local',
                             help='Target placement (default: local)')
        command.add_argument('--root', help='Absolute target-native root (local default: registered root, ASTRID_ENGINE_ROOT, or ~/.astrid-data/engines/ENGINE; RunPod default: /var/lib/astrid-worker/engines/ENGINE; required for Windows)')
        command.add_argument('--deadline', type=float, default=3600.0, metavar='SECONDS',
                             help='Operation time limit in seconds (default: 3600)')
        if name == 'install':
            command.add_argument('--dry-run', action='store_true', help='Print the verified plan without executing it')
            command.add_argument('--models-root', help='Absolute target-native model directory outside the engine root (a saved volume cache); default: <root>/models')
    return parser


def _default_backend(*, engine, platform, placement, root, deadline):
    if placement == 'runpod':
        raise UnsupportedPlacement('This machine manages only its own engine; a remote machine prepares its engine when its job starts.')
    from .generation.engine_execution import create_local_backend
    return create_local_backend(engine=engine, platform=platform, placement=placement,
                                root=root, deadline=deadline)


def _root(args):
    if args.root is not None:
        return args.root
    if args.platform.startswith('windows-'):
        raise RecipeValidationError('A target-native --root is required for Windows')
    if args.placement == 'runpod':
        return '/var/lib/astrid-worker/engines/' + args.engine
    from .generation.engine_local_endpoint import default_engine_root
    return default_engine_root(args.engine)


class CustodyNotOwnerOnly(UnsafePathError):
    code = 'custody_not_owner_only'


def _custody_preflight(root):
    """Refuse an install whose engine custody directory is not an owner-only directory.

    /workspace is a FUSE mount on pods and does not enforce the owner-only mode that custody needs, so
    this runs before any backend is built and its public message names /workspace as FUSE-unsafe.
    """
    try:
        info = os.lstat(os.path.join(root, '.astrid-engine'))
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise CustodyNotOwnerOnly('engine custody directory must be an owner-only directory')


def _plain(value):
    if is_dataclass(value):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


# Policy minimum free space before an install starts (a proxy, not a measured byte count).
ENGINE_INSTALL_MIN_FREE_BYTES = 10 * 1024 ** 3


def main(argv=None, *, backend_factory=None):
    try:
        args = _parser().parse_args(argv)
        if not math.isfinite(args.deadline) or args.deadline <= 0 or args.deadline > 604800:
            raise RecipeValidationError('deadline must be greater than zero and at most 604800 seconds')
        recipe = load_recipe(args.engine, args.platform)
        plan = plan_install(recipe, root=_root(args), placement=args.placement,
                            models_root=getattr(args, 'models_root', None))
        if args.command == 'install':
            # Plan 32 T5h: an install is model-free, so no model bytes are required. Sources and
            # environments have no recorded sizes yet, so the install is gated on a policy floor:
            # a proxy minimum, not a measured byte count.
            required = ENGINE_INSTALL_MIN_FREE_BYTES
            disk = {'required_bytes': required, 'free_bytes': None, 'status': 'unknown',
                    'basis': 'minimum_free_space_floor'}
            if plan.placement == 'local' and plan.platform.startswith('linux-'):
                _, _, _, free = _disk_anchor(plan.root)
                disk.update(free_bytes=free, status='ok' if free >= required else 'blocked')
            if args.dry_run:
                print(json.dumps({'plan': _plain(plan), 'recipe': _plain(recipe), 'disk_check': disk},
                                 sort_keys=True, ensure_ascii=False))
                return 0
            if disk['status'] == 'blocked':
                if os.path.lexists(os.path.join(plan.root, '.astrid-engine')):
                    # Check custody before reporting the disk constraint.
                    _custody_preflight(plan.root)
                print(json.dumps({'error': {'code': 'ENGINE_INSTALL_INSUFFICIENT_DISK', 'step': None,
                    'reason': engine_reason('insufficient disk space for engine installation'),
                    'retryable': True, 'recovery_handle': None,
                    'message': 'Free disk space or choose a different --root, then retry.',
                    'required_bytes': required, 'free_bytes': disk['free_bytes']}}, sort_keys=True),
                    file=sys.stderr)
                return 1
        if args.command == 'install':
            _custody_preflight(plan.root)
        if args.platform.startswith('windows-'):
            raise UnsupportedPlatform('Windows execution awaits A7')
        deadline = time.monotonic() + args.deadline
        factory = backend_factory if backend_factory is not None else _default_backend
        context, adapter = factory(engine=args.engine, platform=args.platform,
                                   placement=args.placement, root=plan.root, deadline=deadline)
        if args.command == 'install':
            result = install_engine(plan, context=context, adapter=adapter, deadline=deadline)
            if args.placement == 'local' and args.root is not None and result.status == 'installed':
                # Run-path resolution (action run, the pack host) finds this install without an env var.
                from .generation.engine_local_endpoint import record_engine_root
                record_engine_root(args.engine, plan.root)
        else:
            result = engine_status(args.engine, platform=args.platform, placement=args.placement,
                                   root=plan.root, context=context, deadline=deadline)
        print(json.dumps(_plain(result) if result is not None else None, sort_keys=True, ensure_ascii=False))
        return 0
    except EngineError as exc:
        if isinstance(exc, CustodyNotOwnerOnly):
            exc.custody_details = dict(reason='custody_not_private', owner_state='unknown',
                                      lock_state='unknown', evidence='none', root=plan.root, engine=plan.engine,
                                      marker_path=plan.root + '/.astrid-engine/session/session.json',
                                      helper_sha256='unknown')
        # Messages from execution transports can contain command output or secrets.
        # Emit only declared fixed reasons and validated public fields.
        import re
        step = exc.step_id if isinstance(exc.step_id, str) and re.fullmatch(r'[a-z0-9:_-]{1,128}', exc.step_id) else None
        handle = exc.recovery_handle
        if not isinstance(handle, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,512}', handle):
            handle = None
        messages = {
            'unsupported_platform': 'Target platform or local execution is unavailable; A2/A7 integration is pending.',
            'unsupported_placement': 'This machine manages only its own engine; a remote machine prepares its engine when its job starts.',
            'engine_busy': 'Managed engine is busy; wait for the current operation to finish, then retry.',
            'custody_not_owner_only': 'Engine custody directory must be owner-only. /workspace is FUSE-unsafe; '
                                      'install under a local --root.',
            'endpoint_ownership': 'Engine endpoint ownership could not be verified; inspect the engine owner and retry.',
            'custody_unresolved': 'Engine custody could not be verified; inspect the engine state before retrying.',
            'unsafe_path': 'Engine custody path or state is unsafe; inspect the engine root before retrying.',
        }
        public = {'code': exc.code, 'step': step, 'retryable': exc.retryable,
                  'recovery_handle': handle, 'message': messages.get(exc.code, 'Engine operation failed.')}
        reason = engine_reason(exc.reason)
        if reason is not None:
            public['reason'] = reason
        details = custody_diagnostics(getattr(exc, 'custody_details', None))
        if details is not None:
            public['custody'] = details
            public['message'] = custody_message(details)
        if exc.code == 'endpoint_ownership' and reason is not None:
            if reason == 'engine port is occupied by an unowned service':
                port = getattr(exc, 'port', None)
                check = f'Port {port}' if type(port) is int and 1 <= port <= 65535 else 'Engine port'
                public['message'] = (check + ' is held by a service this installation does not own: '
                                     'stop it, or let the previous job release the engine.')
                if type(port) is int and 1 <= port <= 65535:
                    public['port'] = port
            else:
                public['message'] = reason + '; inspect the engine owner and launch, then retry.'
        if exc.code == 'engine_busy':
            running, pending = getattr(exc, 'running_count', None), getattr(exc, 'pending_count', None)
            if type(running) is int and running >= 0 and type(pending) is int and pending >= 0:
                public['message'] += f' running={running}, pending={pending}.'
        print(json.dumps({'error': public},
                         sort_keys=True), file=sys.stderr)
        return 1
    except Exception:  # Avoid leaking transport diagnostics or command arguments.
        print(json.dumps({'error': {'code': 'engine_error', 'step': None,
              'reason': engine_reason('unexpected engine operation failure')}}, sort_keys=True), file=sys.stderr)
        return 1
