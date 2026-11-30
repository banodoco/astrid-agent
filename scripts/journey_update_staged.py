"""Durable, fail-closed stage execution for a future live candidate collector.

This module supplies no collectors or validators and is not a hosted journey.
"""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path

from .journey_update_receipts import STAGES, receipt_errors


def _write(path: Path, value: dict) -> None:
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def execute(*, candidate, served, expected, collectors, validators, evidence: Path, cleanup,
            dependencies=None):
    """Run stages whose dependencies passed, retaining evidence and failures.

    Validators return a list of errors, and receive a copy of the current
    partial receipt. Missing collectors or validators are explicitly not run.
    The complete receipt checker remains the only route to a pass.
    """
    evidence.mkdir(parents=True, exist_ok=True)
    receipt = {'format': 'astrid-update-journey/v1', 'candidate': deepcopy(candidate), 'served': deepcopy(served),
               'expected': deepcopy(expected), 'stages': []}
    legacy_order = dependencies is None
    if legacy_order:
        dependencies = {name: STAGES[:index] for index, name in enumerate(STAGES)}
    if set(dependencies) != set(STAGES):
        raise ValueError('dependencies must describe every stage')
    for index, name in enumerate(STAGES):
        if any(dep not in STAGES[:index] for dep in dependencies[name]):
            raise ValueError(f'{name}: dependency must precede stage')
    report = {'status': 'not-run', 'stages': {name: 'not-run' for name in STAGES},
              'failure': None, 'failures': {}, 'cleanup': 'not-run'}
    _write(evidence / 'report.json', report)
    try:
        for name in STAGES:
            if any(report['stages'][dep] != 'pass' for dep in dependencies[name]):
                if not legacy_order:
                    report['stages'][name] = 'skipped-dependent'
                    _write(evidence / 'report.json', report)
                continue
            if name not in collectors or name not in validators:
                error = f'{name}: collector or validator not implemented'
                report['failures'][name] = error
                report['failure'] = report['failure'] or error
                continue
            try:
                item = collectors[name](deepcopy(receipt))
                if not isinstance(item, dict) or 'stage' in item:
                    raise ValueError('invalid stage evidence')
                receipt['stages'].append({'stage': name, **deepcopy(item)})
                _write(evidence / f'{name}.json', receipt['stages'][-1])
                errors = validators[name](deepcopy(receipt))
                if not isinstance(errors, list) or any(not isinstance(e, str) for e in errors):
                    raise ValueError('validator did not return an error list')
                if errors:
                    raise ValueError('; '.join(errors))
                report['stages'][name] = 'pass'
            except Exception as exc:
                report['stages'][name] = 'failed'
                error = f'{name}: {type(exc).__name__}: {exc}'
                report['failures'][name] = error
                report['failure'] = report['failure'] or error
            finally:
                _write(evidence / 'partial-receipt.json', receipt)
                _write(evidence / 'report.json', report)
        if all(value == 'pass' for value in report['stages'].values()):
            errors = receipt_errors(receipt)
            if errors:
                report['failure'] = 'complete receipt: ' + '; '.join(errors)
            else:
                report['status'] = 'pass'
    finally:
        try:
            cleanup()
            report['cleanup'] = 'pass'
        except Exception as exc:
            report['cleanup'] = f'failed: {type(exc).__name__}: {exc}'
            report['failure'] = (report['failure'] + '; ' if report['failure'] else '') + 'cleanup failed'
            report['status'] = 'failed'
        if report['status'] != 'pass':
            report['status'] = 'failed'
        _write(evidence / 'partial-receipt.json', receipt)
        _write(evidence / 'report.json', report)
    return report
