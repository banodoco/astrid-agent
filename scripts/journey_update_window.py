"""Observe and use the candidate while the forced worker is verifying it."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path


class CandidateWindow:
    """A hosted-update tick; failures remain evidence and never become a pass."""

    def __init__(self, root, evidence, *, candidate, observe, save_and_project, clock=time.time_ns):
        self.root, self.evidence = Path(root), Path(evidence)
        self.candidate, self.observe, self.save_and_project, self.clock = candidate, observe, save_and_project, clock
        self.started = False
        self.result = None
        self.evidence.mkdir(parents=True, exist_ok=True)

    def __call__(self, status=None, final=False):
        if self.started:
            return
        if final:
            self.started = True
            self.result = {'status': 'failed', 'error': 'candidate verification window was not observed',
                           'finished_ns': self.clock()}
            self._write(self.result)
            return
        try:
            journal = json.loads((self.root / 'update-transaction.json').read_bytes())
            version = journal.get('candidate')
            install = json.loads((self.root / 'install.json').read_bytes())
            job = install.get('update_job')
            binding = journal.get('update_job')
            if (journal.get('step') != 'switched' or not isinstance(version, dict)
                    or not isinstance(job, dict) or not isinstance(binding, dict)
                    or not job.get('operation_id') or binding.get('operation_id') != job['operation_id']):
                return
            observed = self.observe()
            if (observed.get('version_id') != Path(version['root']).name
                    or any(observed.get('tuple', {}).get(key) != self.candidate.get(key)
                           for key in ('release', 'agent', 'runtime'))
                    or observed.get('health', {}).get('status') != 'ok'):
                return
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
            return  # The candidate is still starting; retry on the next tick.
        self.started = True
        start = self.clock()
        record = {'started_ns': start, 'observation': observed, 'transaction': journal,
                  'status': 'failed', 'error': None}
        self._write(record)
        try:
            saved = self.save_and_project()
            end_journal = json.loads((self.root / 'update-transaction.json').read_bytes())
            record['finished_ns'] = self.clock()
            record['end_transaction'] = end_journal
            record['saved'] = saved
            if (end_journal.get('operation_id') != journal.get('operation_id')
                    or end_journal.get('step') != 'switched'):
                raise RuntimeError('candidate save or projection missed the verification window')
            record['status'] = 'pass'
        except Exception as exc:
            record['finished_ns'] = self.clock()
            record['error'] = f'{type(exc).__name__}: {exc}'
        finally:
            self.result = record
            self._write(record)

    def _write(self, record):
        (self.evidence / 'candidate-window.json').write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
