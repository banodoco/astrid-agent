"""Offline orchestration contract for the candidate journey; no live adapters are supplied.

Each collaborator method receives the prior stage results and returns evidence for
its named stage. Implementations must capture independent observations, clean up
faults/intercepts on errors, and must not fabricate a successful receipt.
"""
from __future__ import annotations

from copy import deepcopy

from .journey_update_receipts import STAGES, receipt_errors


def admission(installer, context): return installer.admission(context)
def fixture(runtime, context): return runtime.fixture(context)
def before_projection(projection, context): return projection.before_projection(context)
def update(hosted, context): return hosted.update(context)
def candidate_save(runtime, context): return runtime.candidate_save(context)
def candidate_projection(projection, context): return projection.candidate_projection(context)
def baseline(installer, context): return installer.baseline(context)
def failure(hosted, context): return hosted.failure(context)
def rollback(runtime, context): return runtime.rollback(context)
def rollback_projection(projection, context): return projection.rollback_projection(context)
def old_edit(runtime, context): return runtime.old_edit(context)
def reupdate(hosted, context): return hosted.reupdate(context)
def final_projection(projection, context): return projection.final_projection(context)


class JourneyError(RuntimeError):
    """A stage or complete receipt failed; no successful result is returned."""


def run(*, candidate, served, expected, installer, hosted, runtime, projection):
    """Execute all stages exactly once in order and validate the resulting receipt."""
    collaborators = {'admission': installer, 'fixture': runtime, 'before_projection': projection,
                     'update': hosted, 'candidate_save': runtime, 'candidate_projection': projection,
                     'baseline': installer, 'failure': hosted, 'rollback': runtime,
                     'rollback_projection': projection, 'old_edit': runtime, 'reupdate': hosted,
                     'final_projection': projection}
    receipt = {'format': 'astrid-update-journey/v1', 'candidate': deepcopy(candidate), 'served': deepcopy(served),
               'expected': deepcopy(expected), 'stages': []}
    for name in STAGES:
        try:
            result = globals()[name](collaborators[name], deepcopy(receipt))
        except Exception as exc:
            raise JourneyError(f'{name} failed') from exc
        if not isinstance(result, dict) or 'stage' in result:
            raise JourneyError(f'{name} returned invalid evidence')
        receipt['stages'].append({'stage': name, **deepcopy(result)})
    errors = receipt_errors(receipt)
    if errors:
        raise JourneyError('receipt rejected: ' + '; '.join(errors))
    return receipt
