"""Run one worker-scoped fault attempt while preserving partial observations."""
from __future__ import annotations

import time
import json
from pathlib import Path

from . import journey_hosted_update as hosted
from .journey_update_fault import WorkerDoorFault
from .journey_update_fault_evidence import JournalWatch, capture


def wait_for_installer_outcome(root, *, served_release, timeout=15):
    """The job becomes terminal before its bootstrap prints the outcome."""
    try:
        job = json.loads((root / 'install.json').read_text())['update_job']
        journal = json.loads((root / 'update-transaction.json').read_text())
        path = Path(job['log_path'])
        if not path.is_absolute() or job['log_path'] != journal.get('log_path'):
            return
    except (OSError, ValueError, KeyError, TypeError):
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            if f"Astrid went back to Release {served_release}." in path.read_text(errors='replace'):
                return
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return  # capture the evidence and let the strict gate fail
        time.sleep(0.2)


def run(*, root, unit_config, fault_dir, evidence, window, python, app, manifest, door_base, dist,
        served_release, after_rollback=None, prepare=WorkerDoorFault.prepare, hosted_update=hosted.run_hosted_update):
    """Arm only around the real hosted click; leave validation to the receipt gates."""
    root, unit_config, fault_dir, evidence = map(Path, (root, unit_config, fault_dir, evidence))
    evidence.mkdir(parents=True, exist_ok=True)
    unit_config.mkdir(parents=True, exist_ok=True)
    fault = prepare(root, unit_config, fault_dir, served_release=served_release)
    samples, last = 0, 0.0

    def tick(status=None, final=False):
        nonlocal samples, last
        window(status, final=final)
        if time.monotonic() - last >= 3:
            capture(root, fault_dir, evidence / f'worker-{samples:04}')
            samples += 1
            last = time.monotonic()

    with JournalWatch(root, evidence / 'journal-phases'):
        with fault:
            try:
                result = hosted_update(python=python, app=app, manifest=manifest, door_base=door_base,
                                       root=root, evidence=evidence, dist=dist, expected_outcome='rolled_back',
                                       tick=tick, tick_every=1)
                window(final=True)
                wait_for_installer_outcome(root, served_release=served_release)
                capture(root, fault_dir, evidence / 'worker-terminal')
                if after_rollback is not None:
                    after_rollback(result)
                return result
            finally:
                try:
                    window(final=True)
                finally:
                    capture(root, fault_dir, evidence / 'worker-final')
