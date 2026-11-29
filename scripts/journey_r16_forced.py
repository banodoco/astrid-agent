"""Run one worker-scoped fault attempt while preserving partial observations."""
from __future__ import annotations

import time
from pathlib import Path

from . import journey_hosted_update as hosted
from .journey_r16_fault import WorkerDoorFault
from .journey_r16_fault_evidence import JournalWatch, capture


def run(*, root, unit_config, fault_dir, evidence, window, python, app, manifest, door_base, dist,
        after_rollback=None, prepare=WorkerDoorFault.prepare, hosted_update=hosted.run_hosted_update):
    """Arm only around the real hosted click; leave validation to the receipt gates."""
    root, unit_config, fault_dir, evidence = map(Path, (root, unit_config, fault_dir, evidence))
    evidence.mkdir(parents=True, exist_ok=True)
    unit_config.mkdir(parents=True, exist_ok=True)
    fault = prepare(root, unit_config, fault_dir)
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
                capture(root, fault_dir, evidence / 'worker-terminal')
                if after_rollback is not None:
                    after_rollback(result)
                return result
            finally:
                try:
                    window(final=True)
                finally:
                    capture(root, fault_dir, evidence / 'worker-final')
