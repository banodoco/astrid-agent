"""Preserve point-in-time worker evidence without interpreting it as a pass."""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from pathlib import Path


def proof_errors(*, job, journal, phases, witness, installer_log, port, candidate_instance, candidate_release, served_release):
    """Require independent product records and native witness for the same failure.

    This supplements, rather than replaces, the hosted operation, candidate,
    restored identity and projection checks in journey_update_receipts.
    """
    errors = []
    if not all(isinstance(x, dict) for x in (job, journal)):
        return ['worker and transaction records are required']
    op, transaction = job.get('operation_id'), journal.get('operation_id')
    candidate = journal.get('candidate')
    candidate_root = candidate.get('root') if isinstance(candidate, dict) else None
    token = Path(candidate_root).name if isinstance(candidate_root, str) else None
    binding = journal.get('update_job')
    if (not isinstance(op, str) or not re.fullmatch(r'[0-9a-f]{32}', op)
            or journal.get('format') != 'astrid-install-update/v1' or journal.get('step') != 'rolled_back'
            or not isinstance(transaction, str) or not re.fullmatch(r'[0-9a-f]{32}', transaction)
            or job.get('transaction_id') != transaction or job.get('state') != 'rolled_back'
            or not isinstance(job.get('log_path'), str) or not Path(job['log_path']).is_absolute()
            or journal.get('log_path') != job.get('log_path')
            or not isinstance(binding, dict) or binding.get('operation_id') != op or not token):
        errors.append('worker and rolled-back transaction are not linked')
    steps = ([item.get('step') for item in phases
              if isinstance(item, dict) and item.get('operation_id') == transaction]
             if isinstance(phases, list) else [])
    try:
        selected = steps.index('rollback_selected')
        if 'switched' not in steps[:selected] or 'rolled_back' not in steps[selected + 1:]:
            raise ValueError
    except ValueError:
        errors.append('switched, rollback_selected and rolled_back were not observed in order')
    expected = f'operation={op} step=switched current={token} port={port} errno=ECONNREFUSED'
    if (type(port) is not int or not 1 <= port <= 65535 or not isinstance(witness, str)
            or not any(re.fullmatch(r'reject epoch=\d+ boot=\d+ pid=[1-9]\d* ' + re.escape(expected), line)
                       for line in witness.splitlines())):
        errors.append('matching native refusal witness is missing')
    if (not isinstance(installer_log, str) or 'Traceback (most recent call last)' not in installer_log
            or 'VerificationError' not in installer_log or 'verify' not in installer_log
            or f'expected endpoint: http://127.0.0.1:{port}' not in installer_log
            or not isinstance(candidate_instance, str) or not candidate_instance
            or f'discovery runtime_instance_id: {candidate_instance}' not in installer_log):
        errors.append('candidate verification traceback and matching endpoint/instance are missing')
    old = job.get('old_identity')
    if (job.get('format') != 'astrid-update-job/v1' or not isinstance(old, dict)
            or type(served_release) is not int or served_release < 1 or old.get('release') != served_release or type(candidate_release) is not int or candidate_release <= served_release
            or job.get('target_release') != candidate_release
            or not isinstance(installer_log, str)
            or f"Astrid did NOT update: the new version didn't start.\nAstrid went back to Release {served_release}." not in installer_log):
        errors.append('worker record and installer outcome do not corroborate rollback from the served release')
    return errors


class JournalWatch:
    """Record each observed journal change; missed phases are never inferred."""

    def __init__(self, root: Path, destination: Path, interval=0.2):
        self.root, self.destination, self.interval = Path(root), Path(destination), interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self.error = None

    def __enter__(self):
        self.destination.mkdir(parents=True, exist_ok=False)
        self.thread.start()
        return self

    def _watch(self):
        previous, count = None, 0
        while not self.stop_event.is_set():
            try:
                raw = (self.root / 'update-transaction.json').read_bytes()
                if raw != previous:
                    stamp = {'wall_ns': time.time_ns(), 'monotonic_ns': time.monotonic_ns()}
                    (self.destination / f'{count:05}.json').write_bytes(raw)
                    (self.destination / f'{count:05}.time.json').write_text(json.dumps(stamp) + '\n')
                    previous, count = raw, count + 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.error = f'{type(exc).__name__}: {exc}'
                return
            self.stop_event.wait(self.interval)

    def __exit__(self, *_):
        self.stop_event.set()
        self.thread.join()
        (self.destination / 'watch-status.json').write_text(json.dumps({'error': self.error}) + '\n')


def capture(root: Path, fault_dir: Path, destination: Path, *, run=subprocess.run, proc=Path('/proc')):
    """Copy authoritative product records, including failures to read them.

    Call repeatedly into distinct directories while the worker runs: the final
    transaction is not an event log and process maps disappear at exit.
    """
    root, fault_dir, destination = map(Path, (root, fault_dir, destination))
    destination.mkdir(parents=True, exist_ok=False)
    errors = {}

    def copy(name, source):
        try:
            raw = Path(source).read_bytes()
            (destination / name).write_bytes(raw)
            return raw
        except (OSError, TypeError, ValueError) as exc:
            errors[name] = f'{type(exc).__name__}: {exc}'
            return None

    def document(name, raw):
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError('expected object')
            return value
        except (TypeError, ValueError) as exc:
            errors[name + ':parse'] = f'{type(exc).__name__}: {exc}'
            return {}

    install = document('install.json', copy('install.json', root / 'install.json'))
    journal = document('update-transaction.json', copy('update-transaction.json', root / 'update-transaction.json'))
    job = install.get('update_job')
    job = job if isinstance(job, dict) else {}
    copy('reject.log', fault_dir / 'reject.log')
    for name, path in (('worker.log', job.get('log_path')), ('installer.log', journal.get('log_path'))):
        if isinstance(path, str) and Path(path).is_absolute():
            copy(name, path)
        else:
            errors[name] = 'authoritative log path missing'
    operation = job.get('operation_id')
    if isinstance(operation, str) and re.fullmatch(r'[0-9a-f]{32}', operation):
        unit = f'astrid-update-{operation}.service'
        try:
            result = run(['systemctl', '--user', 'show', unit,
                          '--property=DropInPaths,MainPID,ControlGroup'], capture_output=True, timeout=30, check=False)
            (destination / 'systemctl-show.stdout').write_bytes(result.stdout)
            (destination / 'systemctl-show.stderr').write_bytes(result.stderr)
            (destination / 'systemctl-show.exit').write_text(str(result.returncode) + '\n')
            fields = dict(line.split('=', 1) for line in result.stdout.decode('utf-8', errors='replace').splitlines() if '=' in line)
            pid = fields.get('MainPID', '')
            if pid.isdecimal() and int(pid) > 0:
                copy('worker.maps', proc / pid / 'maps')
            else:
                errors['worker.maps'] = 'worker MainPID unavailable'
        except (OSError, subprocess.SubprocessError) as exc:
            errors['systemctl-show'] = f'{type(exc).__name__}: {exc}'
        try:
            result = run(['journalctl', '--user', '-u', unit, '--no-pager', '-o', 'short-iso'],
                         capture_output=True, timeout=30, check=False)
            (destination / 'journalctl.stdout').write_bytes(result.stdout)
            (destination / 'journalctl.stderr').write_bytes(result.stderr)
            (destination / 'journalctl.exit').write_text(str(result.returncode) + '\n')
        except (OSError, subprocess.SubprocessError) as exc:
            errors['journalctl'] = f'{type(exc).__name__}: {exc}'
    else:
        errors['systemctl-show'] = 'worker operation unavailable'
    (destination / 'capture-errors.json').write_text(json.dumps(errors, indent=2, sort_keys=True) + '\n')
    return errors
