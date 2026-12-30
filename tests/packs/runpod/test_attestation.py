"""CT-5 CPU proof: real warm-path dispatch, with native processes replaced."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.phase_timing import PhaseTiming
from astrid.core.generation import engine_runner, managed_preparation
from astrid.core.generation.engine_recipe import load_recipe
from astrid.core.generation.managed_preparation import ManagedEnginePreparation
from astrid.packs.runpod import attestation as a
from astrid.packs.runpod import control_plane, machine, remote_placement as rp


@pytest.fixture
def warm_case(tmp_path, monkeypatch):
    from astrid.core.generation import entries
    from astrid.core.generation.engine_platforms import platform_adapter
    from vibecomfy.workflow import VibeWorkflow, WorkflowSource

    root = tmp_path / "engine"
    model_root = root / "models"
    model_root.mkdir(parents=True)
    model = model_root / "model.bin"
    model.write_bytes(b"verified-model")
    source = tmp_path / "source.json"
    source.write_text("{}")
    recipe = load_recipe("comfyui", "linux-x86_64-cu130")
    nodes = root / "runtime/ComfyUI/custom_nodes/.vibecomfy-install-state"
    nodes.mkdir(parents=True)
    receipts = root / "runtime/out/preparations"
    receipts.mkdir(parents=True)
    calls = Counter()
    manifest = {"engine": "comfyui", "base": None, "extra": {"nodes": []},
                "models_root": str(model_root), "models": [{"name": model.name, "subdir": "",
                "size": model.stat().st_size, "sha256": hashlib.sha256(model.read_bytes()).hexdigest(), "url": None}]}
    owner = "a" * 32
    receipt_path = a._path(root, "install.json")
    a._write(receipt_path, {"receipt_id": "cpu-install", "revision": 0})
    installed = {"schema": "astrid.runpod.installed-snapshot.v1", "engine": "comfyui",
                 "platform": "linux-x86_64-cu130", "root": str(root), "compatibility": {"recipe_digest": "sha256:" + "c" * 64},
                 "receipt_id": "cpu-install", "receipt_sha256": "sha256:" + hashlib.sha256(receipt_path.read_bytes()).hexdigest()}
    case = SimpleNamespace(root=root, models=model_root, model=model, manifest=manifest, source=source,
        calls=calls, owner=owner, installed=installed, nodes=nodes, native_receipts=receipts,
        lease="lease-1", requirements="r1", job_number=0, prior=None, prep=None, post_start=None)

    def publish_engine():
        pid = os.getpid()
        a._write(a._path(root, "session/session.json"), {
            "identity": {"root": str(root), "engine": "comfyui", "platform": "linux-x86_64-cu130",
                         "recipe_sha256": "c" * 64, "helper_sha256": "d" * 64},
            "owner_id": case.owner, "process": {"pid": pid, "birth_id": a._pod()["boot_id"] + ":" + a._process(pid)}})
        a._write(root / "runtime/out/sessions/comfyui/launch.json", {
            "pid": pid, "process_start_identity": a._process(pid), "comfy_pid": pid,
            "comfy_process_start_identity": a._process(pid), "url": "http://127.0.0.1:8188", "launch_token": case.owner})
    case.publish_engine = publish_engine
    publish_engine()

    def stop_owned(**kw):
        calls["stop_owned"] += 1
        a._path(root, "session/session.json").unlink(missing_ok=True)
        (root / "runtime/out/sessions/comfyui/launch.json").unlink(missing_ok=True)
    context = SimpleNamespace(read_json=lambda path, **kw: a._read(Path(path)),
                              ensure_dir=lambda path, **kw: Path(path).mkdir(parents=True, exist_ok=True),
                              write_json_atomic=lambda path, value, **kw: a._write(Path(path), value),
                              service_client=SimpleNamespace(stop_owned=stop_owned))
    receipt = SimpleNamespace(status="installed", requirements_locks={}, source_commits={})
    plan = SimpleNamespace(steps=[SimpleNamespace(kind="source"), SimpleNamespace(kind="environment")])

    class Runner:
        def __init__(self, *args, **kw):
            self.plan, self.locks, self.commits = plan, {}, {}
            self.helper_sha256, self.service_owner = "d" * 64, None
            self.health = SimpleNamespace(object_info_sha256="e" * 64, required_nodes_present=True)
        def helper(self, operation):
            calls["helper_identity"] += 1
            return {"helper_sha256": self.helper_sha256}
        def execute(self, step, **kw):
            calls["verify_" + step.kind] += 1
        def launch_spec(self):
            return {"argv": ["python", "main.py"], "cwd": str(root), "env": {}}
        def start(self, *, readonly=False):
            calls["owner_probe"] += 1
            existed = a._path(root, "session/session.json").exists()
            if not existed:
                assert not readonly, "an attested job attempted to start a missing engine"
                case.owner = hashlib.md5((case.owner + "next").encode()).hexdigest()
                publish_engine()
            self.service_owner = case.owner
            if case.post_start is not None:
                case.post_start()
            return ("skipped" if existed else "executed"), {}
        def check_health(self):
            calls["health"] += 1
            return "skipped", {}

    monkeypatch.setattr(engine_runner, "_parse_receipt", lambda *a: receipt)
    monkeypatch.setattr(engine_runner, "plan_install", lambda *a, **kw: plan)
    monkeypatch.setattr(engine_runner, "plan_from_receipt", lambda *a, **kw: plan)
    monkeypatch.setattr(engine_runner, "require_current_receipt", lambda *a: None)
    monkeypatch.setattr(engine_runner, "_Runner", Runner)

    def refresh(*args, **kwargs):
        calls["receipt_refresh"] += 1
        a._write(receipt_path, {"receipt_id": "cpu-install", "revision": calls["receipt_refresh"]})
        return hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    monkeypatch.setattr(engine_runner, "refresh_installed_launch", refresh)
    monkeypatch.setattr(managed_preparation, "configured_models_root", lambda **kw: str(model_root))

    def judge(workflow, scratch, engine):
        path = scratch / "canonical/workflow.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# canonical CPU workflow\n")
        return copy.deepcopy(manifest), "scratchpad"
    monkeypatch.setattr(managed_preparation, "judge_declarations", judge)

    engine_path = Path(managed_preparation.__file__).parents[2] / "packs/vibecomfy/extensions/generation.engine/comfyui_engine.py"
    spec = importlib.util.spec_from_file_location("ct5_cpu_engine", engine_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    class Engine(module.ComfyUIEngine):
        def workflow_requirements(self, workflows):
            return copy.deepcopy(manifest)
        def align(self, manifest, mode, **kwargs):
            calls[mode] += 1
            return super().align(manifest, mode, **kwargs)
    commands = SimpleNamespace(nodes_restore=lambda _: case.prep._command(["nodes", "restore"]),
        fetch=lambda _: pytest.fail("CPU model unexpectedly needed download"),
        prepare_deps_sync=lambda: case.prep._command(["prepare", "workflow.py"]),
        doctor=lambda: case.prep._command(["doctor", "workflow.py"]))
    monkeypatch.setattr(entries, "engine_table", lambda: {"comfyui": Engine(commands)})
    workflow = VibeWorkflow("attestation", WorkflowSource("attestation"))
    workflow.add_node("SaveImage", _id="1", filename_prefix="cpu")

    def native(program, *args, step="runtime_inspect"):
        calls[step] += 1
        if step == "nodes_restore":
            sentinel = nodes / "cpu.json"
            sentinel.write_text("installing")
            sentinel.unlink()
        if step == "prepare":
            (receipts / "workflow-one-shot.json").write_text(json.dumps({"sequence": calls[step]}))
        return SimpleNamespace(stdout="[]" if step == "node_probe" else "{}", stderr="", returncode=0)
    def guard(self, *args, **kw):
        calls["runtime_verify"] += 1
        self._runtime_requirements = None
        self._runtime_launch_flags = []
        self._sync_packages = []
    monkeypatch.setattr(ManagedEnginePreparation, "_guard_runtime", guard)

    class Ops:
        def exec(self, command, timeout):
            if "astrid.packs.runpod.attestation observe " in command:
                request = json.loads(shlex.split(command)[-1])
                request.pop("seconds")
                value = a.observe(**request)
                return 0, json.dumps(value), ""
            return 0, "", ""
    claim = rp.Claim(pod_id="cpu-pod", ops=Ops(), identity={}, handle={"operation_id": case.lease})
    placement = rp.RemotePlacement(SimpleNamespace(), source_root=tmp_path)
    monkeypatch.setattr(rp, "source_digest", lambda _: "cpu-bootstrap")
    def canonical(state, **kw):
        calls["engines_status"] += 1
        state.installed = {**case.installed, "receipt_sha256": "sha256:" + hashlib.sha256(receipt_path.read_bytes()).hexdigest()}
        return True
    monkeypatch.setattr(placement, "_canonical_installed", canonical)
    monkeypatch.setattr(placement, "_bootstrap", lambda state: calls.update(["bootstrap"]))
    monkeypatch.setattr(placement, "_install", lambda state: canonical(state))
    installation = SimpleNamespace(root=str(root), engine="comfyui", platform="linux-x86_64-cu130")

    def run(*, cold=False, trust_unchanged=True):
        case.job_number += 1
        n = case.job_number
        claim.handle["operation_id"] = case.lease
        state = placement.prepare_claimed(claim, out=tmp_path / f"claim-{n}", deadline_seconds=60,
            installation=installation, checkpoint=lambda _: None, requirements_sha256=case.requirements,
            reuse_snapshot=case.prior if not cold else None)
        scratch = tmp_path / f"job-{n}"
        scratch.mkdir()
        job = scratch / "job.json"
        a._write(job, {"entry": "cpu-image", "mode": "t2i", "align": "align", "code_approvals": [],
                      "generation_settings": {"models": {"trust_unchanged": trust_unchanged}}})
        selection = scratch / "selection.json"
        a._write(selection, {"schema": "astrid.machine-selection.v1", "entry": "cpu-image", "packs": [], "entries": []})
        monkeypatch.setenv(a.JOB_ENV, str(job))
        if not a.entry(root, job, selection):
            calls["generate_list"] += 1
            listing = scratch / "listing.json"
            listing.write_text(json.dumps([{"id": "cpu-image", "mode": "t2i", "backend": "local",
                                           "ready": True, "availability": "available"}]))
            subprocess.run([sys.executable, "-c", machine._ENTRY_CHECK, str(listing), "cpu-image", "t2i"], check=True)
            calls["entry_check"] += 1
        prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
        prep.__dict__.update(task="task", attempt=f"attempt-{n}", mode="align", root=str(root), recipe=recipe,
            code_approvals=[], placement_class="runpod", deadline=time.monotonic() + 60,
            cancelled=lambda: False, device=None, visibility=None, context=context,
            adapter=platform_adapter("linux-x86_64-cu130"), scratch=scratch, logs_root=None,
            lock=None, report=None, uncertain=False, _preparing_engine=False, engine_restarted=False,
            engine_reused=None, engine_start_seconds=0.0, verification_seconds=0.0, verification_attempted=False,
            on_phase=lambda phase: None, _native=native)
        case.prep = prep
        try:
            report = prep.prepare(source, execution_identity="cpu-execution", inputs={},
                                  canonical_workflow=workflow, input_digests={"workflow": hashlib.sha256(source.read_bytes()).hexdigest()})
        finally:
            if prep.lock is not None:
                prep.lock.__exit__(None, None, None)
                prep.lock = None
        assert placement._attested_installed(state, state.installed, verification_seconds=30) or canonical(state)
        case.prior = dict(state.installed)
        timing = PhaseTiming()
        for step in state.steps:
            if step["step"] == "attestation":
                control_plane.attestation_timing(timing, step["status"], step["reason"])
        decision = a._read(job.with_name("attestation.json"))
        control_plane.attestation_timing(timing, decision["decision"], decision["reason"])
        case.last = SimpleNamespace(report=report, state=state, job=job, selection=selection,
                                    timing=timing.block(), decision=decision)
        return case.last
    case.run = run
    return case


def test_second_warm_job_runs_check_without_align_listing_or_status(warm_case):
    c = warm_case
    first = c.run()
    assert {key: c.calls[key] for key in ("align", "check", "generate_list", "entry_check", "engines_status")} == {
        "align": 1, "check": 0, "generate_list": 1, "entry_check": 1, "engines_status": 1}
    stamp = a._read(a._path(c.root, a.STAMP))
    assert stamp["manifest_sha256"] == a.digest(first.report["manifest"])
    assert stamp["receipt_sha256"] == first.report["installation"]["receipt_sha256"]
    assert stamp["engine_owner_id"] == c.owner
    before = c.calls.copy()
    second = c.run()
    counts = c.calls - before
    assert {key: counts[key] for key in ("align", "check", "generate_list", "entry_check", "engines_status")} == {
        "align": 0, "check": 1, "generate_list": 0, "entry_check": 0, "engines_status": 0}
    assert counts["runtime_verify"] == counts["verify_source"] == counts["verify_environment"] == 0
    assert counts["receipt_refresh"] == counts["health"] == 0
    assert counts["owner_probe"] == 1, "idle release must retain an authenticated peer"
    assert second.report["manifest"] == first.report["manifest"]
    assert second.report["health"] == first.report["health"]
    assert second.report["task_id"] == "task" and second.report["attempt_id"] == "attempt-2"
    assert second.decision["decision"] == "check"
    assert "attestation:check:unchanged" in [row["phase"] for row in second.timing["pod_phases"]]


@pytest.mark.parametrize("event", ["node_install", "pod_restart", "new_requirement", "engine_restart", "model_witness_changed"])
def test_each_void_event_restores_full_path_and_timing(warm_case, monkeypatch, event):
    c = warm_case
    c.run()
    before = c.calls.copy()
    if event == "node_install":
        marker = c.nodes / "new-node.json"
        marker.write_text("install")
        marker.unlink()
    elif event == "pod_restart":
        original = a._pod()
        monkeypatch.setattr(a, "_pod", lambda: {**original, "init": original["init"] + "1"})
    elif event == "new_requirement":
        c.requirements = "r2"
        c.manifest["base"] = "new-declared-base"
    elif event == "engine_restart":
        path = c.root / "runtime/out/sessions/comfyui/launch.json"
        value = a._read(path)
        value.update(comfy_pid=os.getppid(), comfy_process_start_identity=a._process(os.getppid()))
        a._write(path, value)  # Same supervisor owner, different live child.
    else:
        path = next((c.models / ".astrid/model-verification").glob("*.json"))
        a._write(path, {**a._read(path), "sha256": "0" * 64})
    result = c.run()
    counts = c.calls - before
    assert {key: counts[key] for key in ("align", "check", "generate_list", "entry_check", "engines_status")} == {
        "align": 1, "check": 0, "generate_list": 1, "entry_check": 1, "engines_status": 1}
    assert counts["runtime_verify"] > 0 and counts["verify_source"] > 0 and counts["verify_environment"] > 0
    assert result.decision["reason"] == event
    assert f"attestation:full:{event}" in [row["phase"] for row in result.timing["pod_phases"]]
    assert c.model.read_bytes() == b"verified-model"
    assert a._read(a._path(c.root, a.STAMP))["receipt_sha256"] == result.report["installation"]["receipt_sha256"]


def test_cold_claim_rechecks_even_when_old_stamp_exists(warm_case):
    c = warm_case
    c.run()
    before = c.calls.copy()
    c.lease = "new-lease"
    result = c.run(cold=True)
    counts = c.calls - before
    assert counts["align"] == counts["generate_list"] == counts["entry_check"] == counts["engines_status"] == 1
    assert counts["check"] == 0
    assert result.decision["reason"] == "cold_claim"


def test_witness_change_during_authenticated_reuse_refuses(warm_case):
    from astrid.core.generation.engine_contracts import IntegrityError

    c = warm_case
    c.run()
    c.post_start = lambda: c.model.write_bytes(b"corrupt!-model")
    with pytest.raises(IntegrityError, match="attestation changed.*model_witness_changed"):
        c.run()


def test_runtime_requirements_are_part_of_preparation_key(warm_case, monkeypatch):
    from vibecomfy.runtime import dependencies

    c = warm_case
    c.run()
    monkeypatch.setattr(dependencies, "runtime_requirements_from_workflow",
                        lambda _: SimpleNamespace(to_dict=lambda: {"packages": {"new-package": "==1"}}))
    before = c.calls.copy()
    result = c.run()
    assert (c.calls - before)["align"] == 1
    assert result.decision["reason"] == "new_requirement"


def test_full_model_verification_setting_does_not_use_stamp(warm_case, monkeypatch):
    from astrid.core.generation import settings

    c = warm_case
    c.run()
    monkeypatch.setattr(settings, "model_trust_unchanged", lambda: False)
    before = c.calls.copy()
    result = c.run(trust_unchanged=False)
    assert (c.calls - before)["align"] == 1
    assert c.prep._model_verification.hashed > 0
    assert result.decision["reason"] == "full_verification"


@pytest.mark.parametrize("damage", ["missing", "malformed", "symlink", "incomplete", "receipt", "dead_engine"])
def test_unusable_stamp_falls_back(warm_case, damage):
    c = warm_case
    c.run()
    path = a._path(c.root, a.STAMP)
    if damage == "missing":
        path.unlink()
    elif damage == "malformed":
        path.write_text("{")
    elif damage == "symlink":
        other = path.with_suffix(".copy")
        path.rename(other)
        path.symlink_to(other)
    elif damage == "incomplete":
        value = a._read(path)
        del value["health"]
        a._write(path, value)
    elif damage == "receipt":
        a._path(c.root, "install.json").write_text("{}")
    else:
        launch = c.root / "runtime/out/sessions/comfyui/launch.json"
        a._write(launch, {**a._read(launch), "comfy_pid": 999999999})
    stamp, reason = a.compare(c.root, scope=c.last.state.attestation_scope, installed=c.prior)
    assert stamp is None
    assert reason in {"first_job", "invalid_stamp", "receipt_changed", "engine_restart"}
    if damage in {"missing", "malformed", "symlink", "incomplete"}:
        before = c.calls.copy()
        c.run()
        assert (c.calls - before)["align"] == 1
        assert not path.is_symlink()
        assert a.compare(c.root, scope=c.last.state.attestation_scope, installed=c.prior)[1] == "unchanged"


def test_node_mutation_invalidates_before_native_work_and_stops_owner(warm_case):
    c = warm_case
    c.run()
    # SP-18 now makes `nodes restore` a no-op while the receipt is clean, so drive the
    # state that still requires the mutation: a dirty marker left by an interrupted
    # restore (SP-18 flips it before mutating, so a repeat is what must invalidate).
    receipt = Path(c.prep._nodes_receipt_path())
    a._write(receipt, {**a._read(receipt), "dirty": True})
    native_calls = []

    def native(*args, **kw):
        if a._path(c.root, a.STAMP).exists():
            pytest.fail("mutation ran before stamp invalidation")
        native_calls.append(args)
        return SimpleNamespace(stdout="{}", stderr="")

    c.prep._native = native
    c.prep._command(["nodes", "restore"])
    assert native_calls, "the restore never reached native work"
    assert c.calls["stop_owned"] == 1
    assert not a._path(c.root, a.STAMP).exists()
    assert a._read(a._path(c.root, a.VOID))["reason"] == "node_install"


@pytest.mark.parametrize("surface", ["dependency_receipt", "site_packages"])
def test_dependency_mutation_voids_without_an_engine_restart(warm_case, surface):
    c = warm_case
    c.run()
    owner = c.owner
    if surface == "dependency_receipt":
        (c.native_receipts / "workflow-one-shot.json").write_text('{"changed":true}')
    else:
        (c.root / "runtime/venv/lib/python3.12/site-packages").mkdir(parents=True)
    result = c.run()
    assert result.decision["reason"] == "node_install"
    assert c.calls["align"] == 2 and c.calls["check"] == 0
    assert c.calls["stop_owned"] == 1 and c.owner != owner


@pytest.mark.parametrize("warm", [False, True], ids=["first-job", "warm-job"])
def test_generated_command_counts_actual_listing_processes(warm_case, tmp_path, monkeypatch, warm):
    """Execute the real shell gate. Only generation and log production are fakes."""
    import tarfile

    c = warm_case
    c.run()
    if not warm:
        a._path(c.root, a.STAMP).unlink()
    remote = c.last.job.parent
    with tarfile.open(remote / machine.SELECTION_NAME, "w:gz") as archive:
        archive.add(c.last.selection, arcname=machine.SELECTION_MANIFEST)
    venv = tmp_path / "command-venv"
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin/python"
    python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    python.chmod(0o700)
    command_log = tmp_path / "commands.jsonl"
    executable = venv / "bin/astrid"
    executable.write_text("#!" + sys.executable + "\n" + '''import json,os,sys
with open(os.environ['CT5_COMMAND_LOG'], 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1:3] == ['generate', 'list']:
    print(json.dumps([{'id':'cpu-image','backend':'local','mode':'t2i','ready':True,'availability':'available'}]))
else:
    print(json.dumps({'status':'succeeded'}))
''')
    executable.chmod(0o700)
    pod = tmp_path / "pod"
    pod.mkdir()
    paths = {name: str(pod / name) for name in ("root", "data_root", "source_manifest", "ready", "prepared", "active", "lock")}
    paths["prepared_env"] = "ASTRID_PREPARED_CONNECTION"
    for name in ("ready", "prepared"):
        Path(paths[name]).write_text("{}")
    monkeypatch.setattr(machine, "pod_paths", lambda: paths)
    # The generated command builds its attestation entry point from the placement's
    # own POD_VENV, not the machine's imported binding, so both must be the fake.
    monkeypatch.setattr(machine, "POD_VENV", str(venv))
    monkeypatch.setattr(rp, "POD_VENV", str(venv))
    monkeypatch.setattr(machine, "finish_command", lambda _: "true")
    monkeypatch.setattr(machine, "manifest_command", lambda _: "true")
    monkeypatch.setenv("ASTRID_ENGINE_ROOT", str(c.root))
    monkeypatch.setenv("CT5_COMMAND_LOG", str(command_log))
    result = subprocess.run(["bash", "-c", machine.generation_command("cpu-image", str(remote), mode="t2i")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in command_log.read_text().splitlines()]
    assert sum(argv[:2] == ["generate", "list"] for argv in calls) == (0 if warm else 1)
    assert sum(argv[:2] == ["generate", "cpu-image"] for argv in calls) == 1
    assert a.MARK in result.stdout


def test_in_place_edit_with_restored_mtime_still_reverifies(warm_case):
    """SP-41 (owner guardrail 1, 22 Dec 2026): ctime is bound, so a same-user rewrite
    that restores size, inode and mtime_ns is still seen and re-verified."""
    from astrid.core.generation.engine_contracts import IntegrityError

    c = warm_case
    c.run()
    before = c.model.stat()

    def edit_and_restore_mtime():
        c.model.write_bytes(b"corrupt!-model")
        os.utime(c.model, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = c.model.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
            before.st_ino, before.st_size, before.st_mtime_ns)
        assert after.st_ctime_ns != before.st_ctime_ns

    c.post_start = edit_and_restore_mtime
    with pytest.raises(IntegrityError, match="attestation changed.*model_witness_changed"):
        c.run()


def test_same_name_swap_reverifies_the_model_witness(warm_case):
    """SP-41 (owner guardrail 1, 22 Dec 2026): a different file at the witnessed path
    is never the witnessed file, whatever its bytes."""
    from astrid.core.generation.engine_contracts import IntegrityError

    c = warm_case
    c.run()
    before = c.model.stat()

    def swap():
        replacement = c.model.with_name("swapped.bin")
        replacement.write_bytes(c.model.read_bytes())
        os.replace(replacement, c.model)
        assert c.model.stat().st_ino != before.st_ino

    c.post_start = swap
    with pytest.raises(IntegrityError, match="attestation changed.*model_witness_changed"):
        c.run()


def test_unavailable_witness_metadata_never_licenses_a_cache_hit(warm_case):
    """SP-41 (owner guardrail 1, 22 Dec 2026): identity, mtime_ns or ctime_ns missing
    re-verifies instead of trusting, and both sides key the record the same way."""
    from astrid.core.generation import model_verification as mv

    info = warm_case.model.stat()
    assert a._witness_stat(info) == mv._signature(info)
    assert len(a._witness_stat(info)) == 4
    assert a._witnessable(info) is True
    for missing in (SimpleNamespace(st_ino=0, st_mtime_ns=1, st_ctime_ns=1),
                    SimpleNamespace(st_ino=1, st_mtime_ns=0, st_ctime_ns=1),
                    SimpleNamespace(st_ino=1, st_mtime_ns=1, st_ctime_ns=0)):
        assert a._witnessable(missing) is False
    assert mv._witnessable(SimpleNamespace(st_ino=1, st_mtime_ns=1, st_ctime_ns=1)) is True
    # A whole-second timestamp carries no sub-second resolution on either side.
    for coarse in (SimpleNamespace(st_ino=1, st_mtime_ns=10 ** 9, st_ctime_ns=1),
                   SimpleNamespace(st_ino=1, st_mtime_ns=1, st_ctime_ns=2 * 10 ** 9)):
        assert a._witnessable(coarse) is False
        assert mv._witnessable(coarse) is False


def test_models_public_path_refuses_low_resolution_or_missing_metadata(warm_case, monkeypatch):
    """SP-41 finding 3: the pod's public ``_models`` entry re-verifies (rather than
    reusing the record) when the witnessed metadata is resolution-less or unavailable."""
    c = warm_case
    row = {**c.manifest["models"][0], "subdir": ""}
    manifest = {**c.manifest, "models": [row]}
    relative = row["name"]
    name = hashlib.sha256(relative.encode()).hexdigest() + ".json"
    record = c.models / ".astrid/model-verification" / name

    def witness(info):
        a._write(record, {"schema": "astrid.model-verification.v3", "path": relative,
                          "stat": a._witness_stat(info), "sha256": row["sha256"],
                          "declared_sha256": row["sha256"]})

    info = c.model.stat()
    witness(info)
    assert a._models(manifest)[relative]["sha256"] == row["sha256"]

    # A whole-second mtime is resolution-less, so the witness is refused and re-verified.
    whole_second = info.st_mtime_ns // 10 ** 9 * 10 ** 9
    os.utime(c.model, ns=(whole_second, whole_second))
    witness(c.model.stat())
    with pytest.raises(ValueError, match="model witness changed"):
        a._models(manifest)

    # Identity missing from the stat is likewise unwitnessable.
    restored = whole_second + 123456789
    os.utime(c.model, ns=(restored, restored))
    witness(c.model.stat())
    assert a._models(manifest)[relative]["sha256"] == row["sha256"]
    real_stat = os.stat

    def no_identity(path, *args, **kwargs):
        current = real_stat(path, *args, **kwargs)
        if Path(path) == c.model:
            return SimpleNamespace(st_mode=current.st_mode, st_dev=current.st_dev,
                                   st_size=current.st_size, st_ino=0,
                                   st_mtime_ns=current.st_mtime_ns, st_ctime_ns=current.st_ctime_ns)
        return current

    monkeypatch.setattr(a.os, "stat", no_identity)
    with pytest.raises(ValueError, match="model witness changed"):
        a._models(manifest)
