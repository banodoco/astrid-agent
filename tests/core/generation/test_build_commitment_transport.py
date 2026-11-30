"""Opt-in execution context and per-output commitment through existing seams."""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import entries
from tests.test_producer_evidence_f06 import _managed_payload, _write_production


def _context():
    return {"version": 1, "namespace": "fixture.build", "expected_digest": "sha256:" + "a" * 64,
            "task_id": "task-1", "attempt_id": "attempt-1", "output_role": "vibecomfy_run:0"}


def _computed():
    context = _context()
    context["computed_digest"] = context.pop("expected_digest")
    return context


class _Outputs(list):
    def __init__(self, outputs, commitments):
        super().__init__(outputs)
        self.build_commitments = commitments


@pytest.mark.parametrize("opted", [False, True])
def test_entry_build_and_engine_finish_deliver_optional_context_once(tmp_path, opted):
    context = _context() if opted else None
    calls = []

    def build(inputs, files, out, *, execution_context=None):
        calls.append(("build", execution_context))
        return {"workflow": SimpleNamespace(inputs={}), "bindings": {}, "plan": {}}

    def finish(out, inputs, files, outputs, *, execution_context=None):
        calls.append(("finish", execution_context))
        return outputs

    entry = {"id": "fixture", "engine": "comfyui", "inputs": [],
             "hooks": {"build": build, "after_outputs": finish}}
    options = {"execution_context": context} if opted else {}
    assert entries.build_entry(entry, {}, tmp_path, **options)["bindings"] == {}
    job = entries.entry_job(entry, {}, tmp_path, hooks=entry["hooks"])
    job.update(options)
    outputs = [tmp_path / "output.mp4"]
    assert entries.engine_table()["comfyui"].finish(job, outputs) == outputs
    assert calls == [("build", context), ("finish", context)]


@pytest.mark.parametrize("phase", ["build", "after_outputs"])
def test_opted_in_context_cannot_be_silently_dropped_by_legacy_hooks(tmp_path, phase):
    calls = []

    def legacy(*args):
        calls.append(args)
        return {"workflow": SimpleNamespace(inputs={})} if phase == "build" else args[-1]

    job = {"hooks": {phase: legacy}, "job_dir": tmp_path, "execution_context": _context()}
    engine = entries.engine_table()["comfyui"]
    with pytest.raises(ValueError, match="execution context"):
        if phase == "build":
            engine.prepare(job)
        else:
            engine.finish(job, [tmp_path / "output.mp4"])
    assert calls == []


def test_after_outputs_job_transports_context_through_the_real_engine(tmp_path, monkeypatch):
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    context = _context()
    calls = []

    def finish(out, inputs, files, outputs, *, execution_context=None):
        calls.append(execution_context)
        return _Outputs(outputs, {"vibecomfy_run:0": _computed()})

    monkeypatch.setattr(entries, "user_entries", lambda: [{"id": "fixture", "hooks_declared": True}])
    monkeypatch.setattr(entries, "entry_hooks", lambda row: {"after_outputs": finish})
    callback = run._after_outputs(json.dumps({"entry": "fixture", "job_dir": str(tmp_path),
                                             "execution_context": context}))
    outputs = callback([tmp_path / "output.mp4"])
    assert calls == [context]
    assert outputs.build_commitments == {"vibecomfy_run:0": _computed()}


def _materialize(tmp_path, commitments, *, ordinal=0):
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    producer = tmp_path / "producer"
    producer.mkdir()
    payload = _managed_payload(producer)
    payload["outputs"][0]["ordinal"] = ordinal
    replacement = tmp_path / "composed.mkv"
    replacement.write_bytes(b"verified-composition")
    spool = tmp_path / "spool"
    manifest = run._materialize_managed_generation_result(
        spool, _write_production(producer, payload), task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=tmp_path / "workflow.py",
        after_outputs=lambda outputs: _Outputs([replacement], commitments),
    )
    return spool, manifest


def test_materializer_binds_computed_commitment_to_the_replaced_output_bytes(tmp_path):
    spool, manifest = _materialize(tmp_path, {"vibecomfy_run:0": _computed()})
    output = next(row for row in manifest["outputs"] if row["role"] == "result")
    assert output["provenance"]["build_commitment"] == _computed()
    assert (output["name"], output["ordinal"]) == ("vibecomfy_run", 0)
    assert (spool / output["path"]).read_bytes() == b"verified-composition"
    assert output["content_hash"] == "sha256:" + hashlib.sha256(b"verified-composition").hexdigest()
    assert Path(output["path"]).suffix == ".mkv"
    # The optional proof uses existing outer provenance, without changing the
    # producer's managed-generation-result schema or output fields.
    managed = manifest["managed_generation_result"]["outputs"][0]
    assert "build_commitment" not in managed and "provenance" not in managed


@pytest.mark.parametrize("mutation", ["missing_role", "extra_role", "outer_ordinal", "task_id", "attempt_id",
                                     "output_role", "version", "digest_shape"])
def test_materializer_refuses_misbound_per_output_commitments(tmp_path, mutation):
    commitments = {"vibecomfy_run:0": _computed()}
    ordinal = 0
    if mutation == "missing_role":
        commitments = {}
    elif mutation == "extra_role":
        commitments["vibecomfy_run:1"] = copy.deepcopy(_computed())
    elif mutation == "outer_ordinal":
        ordinal = 1
    elif mutation in ("task_id", "attempt_id", "output_role"):
        commitments["vibecomfy_run:0"][mutation] = "substituted"
    elif mutation == "version":
        commitments["vibecomfy_run:0"]["version"] = True
    else:
        commitments["vibecomfy_run:0"]["computed_digest"] = "unbound"
    with pytest.raises(ValueError, match="build commitment"):
        _materialize(tmp_path, commitments, ordinal=ordinal)
