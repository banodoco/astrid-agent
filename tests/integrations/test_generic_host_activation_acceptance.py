"""Real parked receiver against the locally selected Runtime owner contract."""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import (
    GenericPackHost,
    RuntimeProtocolClient,
    _await_enabled_runtime_credential,
    source_checkout_closure_digest,
    source_checkout_digest,
)
from astrid.core.gateway.dispatch import compose_profile_handoff
from astrid.core.generation.model_root import canonical_model_inventory_digest
from astrid.sdk import host_bootstrap
from astrid_runtime_client import ApiError

pytestmark = pytest.mark.integration  # needs the Runtime from a second checkout (real_runtime fixture)

OWNER = {"actor": "owner", "scopes": ["admin"]}


@pytest.fixture
def resident_host(tmp_path, real_runtime, monkeypatch):
    """CPU fixture: actual host/OS/artifacts and one resident authority store."""
    source = Path(__file__).resolve().parents[2]
    data = tmp_path / "data"
    support = data / "runtime"
    support.mkdir(parents=True)
    models = tmp_path / "models"
    models.mkdir()
    imports = tmp_path / "python-libs"
    imports.mkdir()
    # The canonical, non-symlink interpreter consumes these measured packages.
    # Avoid changing/installing anything in the shared venv or Runtime checkout.
    # This host runs a CPU pack and never renders. A source checkout with a Remotion install would make the
    # launch validate Remotion with the canonical interpreter, which has none of the venv's packages; leave
    # the host without a provisioned Remotion (its documented "unavailable capability" launch).
    monkeypatch.setattr(host_bootstrap, "_provision_render_runtime_env", lambda *_args: None)
    owners = importlib.metadata.packages_distributions()
    for name in ("PIL", "yaml", "dotenv", "jsonschema", "attrs", "attr", "referencing", "rpds",
                 "jsonschema_specifications", "typing_extensions"):
        package = importlib.import_module(name)
        if hasattr(package, "__path__"):
            shutil.copytree(Path(package.__file__).parent, imports / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(package.__file__, imports / Path(package.__file__).name)
        # Linux wheels keep the shared libraries their extension modules load (Pillow's libjpeg, ...) in a
        # sibling "<dist>.libs" directory; a package copied without it cannot be imported by the host.
        for owner in owners.get(name, ()):
            distribution = importlib.metadata.distribution(owner)
            for libs in {Path(item.parts[0]) for item in distribution.files or () if item.parts[0].endswith(".libs")}:
                if not (imports / libs).exists():
                    shutil.copytree(Path(distribution.locate_file(libs)), imports / libs)
    pack = tmp_path / "cpu-pack"
    pack.mkdir()
    (pack / "executor.yaml").write_text(json.dumps({
        "schema_version": 1, "id": "cpu.activation", "name": "CPU activation",
        "kind": "external", "version": "1.0",
        "command": {"argv": ["{python_exec}", "-c",
                              "from pathlib import Path; "
                              f"assert Path('{{out}}').is_relative_to({str(tmp_path / 'outputs')!r}); "
                              "Path('{out}/answer.txt').write_text('accepted')"]},
        "outputs": [{"name": "answer", "type": "file", "path_template": "{out}/answer.txt",
                     "artifact_type": "text/plain"}],
        "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"]},
    }))
    profile = support / "profile.json"
    profile.write_text(json.dumps({
        "launch": {"model_root": {"schema_version": 1, "path": str(models), "inventory": [],
                                  "inventory_digest": canonical_model_inventory_digest([])}},
        "verified_facts": {"exact": {}, "minimum": {}},
    }))
    session = support / "session.json"
    session.write_text(json.dumps({"session_ref": "cpu-local-session", "capacity": 1}))
    boot = support / "boot-manifest.json"
    handoff = compose_profile_handoff(boot, support_root=support)
    record = GenericPackHost(pack_roots=[pack]).discover()[0]
    daemon = real_runtime(tmp_path / "realm", support_root=support)
    # The Runtime is importable only once real_runtime has located it.
    from runtime_protocol.remote_worker_activation import QualifiedRemoteWorkerLauncher
    from runtime_protocol.remote_worker_deployment import (
        ArtifactReference,
        DeploymentReference,
        deployment_binding_from_task,
        project_launch,
    )

    # Runtime proves a "runpod" placement with a two-lane attached child this host does not have; the
    # local CPU fixture is a "machine" placement, observed from this machine's own OS.
    target = {"kind": "machine", "id": socket.gethostname()}
    def verify_local_target(actual):
        assert actual == target
    preparer = host_bootstrap._ParkedPackHostPreparer(
        project_launch, timeout_seconds=10, verify_target=verify_local_target,
    )
    original_abort = preparer.abort
    try:
        service = daemon.service
        service.register_capability({"capability_id": record.id, "definition_digest": record.capability_digest})
        project = service.create_project({"slug": "activation", "name": "Activation"},
                                         idempotency_key="activation-project")
        task_id = service.create_task({
            "project": project["id"],
            "capability_id": record.id, "capability_digest": record.capability_digest,
            "input_object_ids": [], "spec": {"inputs": {}}, "idempotency_key": "cpu-parked-receiver",
            "execution_request": {"schema_version": 1, "target": target},
        }, enforce_readiness=True)["task"]["id"]
        task = service._task_resource(service.store.get_task(task_id))
        binding = deployment_binding_from_task(task)
        executable = Path(sys.executable).resolve()
        artifacts = tuple(sorted((ArtifactReference(name, path, host_bootstrap._host_artifact_digest(path))
                          for name, path in (("python", executable), ("imports", imports), ("cpu-pack", pack))),
                          key=lambda item: item.name))
        health_client = RuntimeProtocolClient(daemon.endpoint, daemon.token)
        health = health_client.health()
        reference = DeploymentReference(
            deployment_id="cpu-receiver", revision="cpu-receiver-1", task_id=task_id,
            run_id=binding.admission_identity.run_id,
            target_ref="machine:" + target["id"], effective_target_ref="machine:" + target["id"],
            executable=next(item for item in artifacts if item.name == "python"), dependency_closure=artifacts,
            source_closure_digest="sha256:" + source_checkout_closure_digest(source),
            data_root=data, support_root=support, runtime_endpoint=daemon.endpoint,
            runtime_instance_id=daemon.instance_id, runtime_epoch=health.runtime_epoch,
            runtime_schema_digest=health.schema_digest, model_root=models, capacity=1,
            session_ref="cpu-local-session", session_config_digest="sha256:" + hashlib.sha256(session.read_bytes()).hexdigest(),
            output_root=tmp_path / "outputs", credential_ref=str(daemon.worker_credential_path),
            executor_id=host_bootstrap.PACK_HOST_ACTOR, boot_manifest_path=boot,
            boot_manifest_hash="sha256:" + handoff["sha256"], readiness_profile_path=profile,
            readiness_profile_hash="sha256:" + hashlib.sha256(profile.read_bytes()).hexdigest(),
            source_checkout=source, source_checkout_digest=source_checkout_digest(source),
            pack_roots=(pack,), ready_file=support / "receiver.ready.json",
            admission_identity=binding.admission_identity, capability_identity=binding.capability_identity,
            input_bindings=binding.input_bindings, original_target=target, effective_target=target,
            execution_target=target,
        )
        reference.output_root.mkdir()
        def runtime_health():
            value = vars(health_client.health())
            return {**value, "runtime_session_id": service.runtime_session_id}
        def executor_observer(executor_id):
            with service.store._mutex:
                row = service.store.conn.execute("SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
                return service.store._executor_result(row) if row is not None else None
        inspector = host_bootstrap._ParkedPackHostInspector(
            runtime_health, session_config_path=session,
            executor_observer=executor_observer,
        )
        launcher = QualifiedRemoteWorkerLauncher(
            runtime=service, credentials=None, preparer=preparer, inspector=inspector,
            credential_control=lambda task_id, body: daemon.remote_credential_control(task_id, body, identity=OWNER),
            scopes=host_bootstrap.PACK_HOST_SCOPES,
        )
        yield SimpleNamespace(daemon=daemon, service=service, task_id=task_id, task=task,
                              reference=reference, preparer=preparer, inspector=inspector, launcher=launcher)
    finally:
        try:
            if preparer._handle is not None:
                handle = preparer._handle
                try:
                    # A ready accepted host can be running this fixture's CPU task.
                    # Successful settlement follows the host's command cleanup/reap.
                    if (handle.grant_sent and Path(handle.state["ready_file"]).exists()
                            and service._latest_remote_activation(task_id) is not None):
                        deadline = time.monotonic() + 30
                        while time.monotonic() < deadline:
                            status = service.task(task_id)["task"]["status"]
                            if status == "completed":
                                break
                            if status in {"failed", "cancelled"}:
                                raise RuntimeError(f"fixture task did not complete: {status}")
                            time.sleep(0.02)
                        else:
                            raise RuntimeError("fixture task did not complete before host teardown")
                finally:
                    original_abort(handle)
        finally:
            daemon.stop()


def test_ready_fixture_reaps_task_before_host_abort(resident_host, monkeypatch):
    """The accepted ready host settles its child before fixture abort starts."""
    import threading

    witness = resident_host
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)

    def fail_ready(handle):
        raise OSError("deliberate readiness failure")

    monkeypatch.setattr(witness.inspector, "observe_ready", fail_ready)
    with pytest.raises(OSError, match="deliberate readiness failure"):
        witness.launcher.activate(witness.task, witness.reference, parked)
    assert witness.service._latest_remote_activation(witness.task_id) is not None
    assert not parked.handle.aborted

    task = witness.service.task
    terminate = host_bootstrap.terminate_group
    observed = []
    owner_thread = threading.get_ident()

    def observe_task(task_id):
        result = task(task_id)
        if threading.get_ident() == owner_thread:
            observed.append(result["task"]["status"])
        return result

    def checked_terminate(process):
        assert process is parked.handle.process
        completed_before_abort = bool(observed and observed[-1] == "completed")
        try:
            return terminate(process)
        finally:
            assert completed_before_abort, "host abort began before task cleanup settled"

    monkeypatch.setattr(witness.service, "task", observe_task)
    monkeypatch.setattr(host_bootstrap, "terminate_group", checked_terminate)


def test_real_parked_process_inspection_preserves_identity_guards(resident_host, monkeypatch):
    witness = resident_host
    handle = witness.preparer.prepare(witness.reference)
    observed = witness.inspector.observe(handle)
    assert observed["process"]["pid"] == handle.process.pid
    assert observed["process"]["birth_id"] == handle.state["process_birth_id"]
    assert observed["process"]["uid"] == os.getuid()

    original_command = host_bootstrap._host_command
    command = original_command(handle.process.pid)
    import shlex
    argv = shlex.split(command)
    monkeypatch.setattr(host_bootstrap, "_host_command", lambda pid: shlex.join([
        "/unrelated/Python", *argv[1:],
    ]))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="executable, uid or birth"):
        witness.inspector.observe(handle)
    monkeypatch.setattr(host_bootstrap, "_host_command", original_command)

    original_run = host_bootstrap.subprocess.run
    def foreign_uid(argv, **kwargs):
        result = original_run(argv, **kwargs)
        if argv[-1] == "uid=":
            result.stdout = str(os.getuid() + 1)
        return result
    monkeypatch.setattr(host_bootstrap, "subprocess", SimpleNamespace(
        **{**vars(subprocess), "run": foreign_uid},
    ))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="executable, uid or birth"):
        witness.inspector.observe(handle)
    monkeypatch.setattr(host_bootstrap, "subprocess", subprocess)

    birth = handle.state["process_birth_id"]
    try:
        handle.state["process_birth_id"] = "a different process incarnation"
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="OS identity changed"):
            witness.inspector.observe(handle)
    finally:
        handle.state["process_birth_id"] = birth


def _assert_pre_activation_claim_denied(daemon, task_id, target, capability_id):
    """Enabled registration and placement cannot replace resident acceptance."""
    executor_id = "pre-activation-probe"
    token, _path = daemon.credentials.provision(
        executor_id, list(host_bootstrap.PACK_HOST_SCOPES), enabled=True,
        metadata={
            "execution_binding": {
                "actual": target, "executor_incarnation": "unaccepted-incarnation",
                "verification": {"method": "credential_claim", "verified": True,
                                 "evidence_digest": "sha256:" + "1" * 64},
            },
            "qualified_activation": {"task_id": task_id, "activation_id": "unaccepted"},
        },
    )
    client = RuntimeProtocolClient(daemon.endpoint, token)
    client._authenticate_worker(executor_id)
    client.generated.register_executor({
        "executor_id": executor_id, "capabilities": [capability_id],
        "max_concurrency": 1, "runtime_epoch": client.health().runtime_epoch,
    }, idempotency_key="pre-activation-registration")
    assert daemon.service.executor_observation(executor_id, identity=OWNER)["executor_id"] == executor_id
    assert daemon.service._latest_remote_activation(task_id) is None
    assert daemon.service.store.conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE task_id=?", (task_id,),
    ).fetchone()[0] == 0
    denied = client.claim_next(executor_id=executor_id, capability_ids=[capability_id],
                               idempotency_key="precommit-claim", target=target)
    assert denied.waiting_reason == "remote_activation_missing"
    assert getattr(denied, "attempt_id", None) is None
    assert daemon.service.task(task_id)["task"]["status"] == "queued"
    assert daemon.service.store.conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE task_id=?", (task_id,),
    ).fetchone()[0] == 0


def test_enabled_registered_worker_cannot_claim_before_activation(real_runtime):
    """Exercise the refusal without launching an external host or accepting anything."""
    daemon = real_runtime()
    try:
        service = daemon.service
        capability_id = "cpu.activation"
        capability_digest = "sha256:" + hashlib.sha256(capability_id.encode()).hexdigest()
        service.register_capability({"capability_id": capability_id, "definition_digest": capability_digest})
        project = service.create_project({"slug": "pre-activation", "name": "Pre-activation"},
                                         idempotency_key="pre-activation-project")
        target = {"kind": "machine", "id": socket.gethostname()}
        task_id = service.create_task({
            "project": project["id"], "capability_id": capability_id,
            "capability_digest": capability_digest, "input_object_ids": [], "spec": {"inputs": {}},
            "execution_request": {"schema_version": 1, "target": target},
            "idempotency_key": "pre-activation-task",
        }, enforce_readiness=True)["task"]["id"]
        _assert_pre_activation_claim_denied(daemon, task_id, target, capability_id)
    finally:
        daemon.stop()


@pytest.mark.parametrize("lost_reply", [False, True])
def test_bootstrap_register_observe_commit_and_same_incarnation_recovery(resident_host, monkeypatch, lost_reply):
    """Resident acceptance is committed over the private channel while the credential is still disabled."""
    witness = resident_host
    _assert_pre_activation_claim_denied(witness.daemon, witness.task_id,
                                       witness.reference.effective_target,
                                       witness.reference.capability_identity.capability_id)
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)
    events = []
    receipts = []
    acknowledge = witness.preparer.acknowledge
    observe_ready = witness.inspector.observe_ready
    record = witness.service.record_remote_activation

    def credential_is_disabled(grant):
        token = Path(grant["credential_file"]).read_text().strip()
        with pytest.raises(ApiError) as denied:
            RuntimeProtocolClient(witness.daemon.endpoint, token)._authenticate_worker(witness.reference.executor_id)
        assert denied.value.status == 401

    def private_ack(handle, grant, *, accept=None):
        assert accept is not None  # a machine placement requires Runtime's acceptance receipt
        credential_is_disabled(grant)
        assert witness.service._latest_remote_activation(witness.task_id) is None
        events.append("ack_started")

        def checked_accept(received, process):
            credential_is_disabled(grant)
            assert witness.service._latest_remote_activation(witness.task_id) is None
            accept(received, process)
            assert witness.service._latest_remote_activation(witness.task_id) is not None
            events.append("accepted")

        result = acknowledge(handle, grant, accept=checked_accept)
        events.append("acknowledged")
        return result

    def ready(handle):
        observation = observe_ready(handle)
        assert witness.service._latest_remote_activation(witness.task_id) is not None
        assert events[-1] == "acknowledged"
        # Only after the private ACK does Runtime enable the credential the host registers with.
        RuntimeProtocolClient(witness.daemon.endpoint, witness.daemon.worker_credential_path.read_text().strip()
                              )._authenticate_worker(witness.reference.executor_id)
        events.append("ready")
        return observation

    def exact_receipt(qualification):
        with witness.service.store._mutex:
            history = witness.service._remote_activation_history(witness.task_id)
            assert history == [
                ("task.remote_activation_qualified", qualification),
                ("task.remote_activation_accepted", {"activation_id": qualification["activation_id"]}),
            ]
            assert witness.service._latest_remote_activation(witness.task_id) == qualification
        metadata = witness.daemon.credentials.actor_metadata(witness.reference.executor_id)
        assert metadata["qualified_activation"] == qualification
        return history, metadata, hashlib.sha256(witness.daemon.worker_credential_path.read_bytes()).hexdigest()

    def commit(task_id, qualification, **kwargs):
        first = "commit" not in events
        if first:
            assert events == ["ack_started"]
        result = record(task_id, qualification, **kwargs)
        events.append("commit" if first else "replayed_commit")
        if lost_reply:
            assert task_id == witness.task_id and kwargs == {"identity": OWNER}
            assert result == qualification
            grant = parked.handle.grant
            assert grant == {
                "activation_id": qualification["activation_id"],
                "credential_file": str(witness.daemon.worker_credential_path),
                "executor_incarnation": parked.executor_incarnation,
                "evidence_digest": parked.evidence_digest,
            }
            # The committed owner response is lost before the private receipt/ACK,
            # so the exact bearer is still disabled and no claim is possible.
            credential_is_disabled(grant)
            assert witness.service.task(task_id)["task"]["status"] == "queued"
            with witness.service.store._mutex:
                assert witness.service.store.conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_id=?", (task_id,),
                ).fetchone()[0] == 0
            receipt = exact_receipt(qualification)
            if first:
                receipts.append(receipt)
                raise EOFError("committed response lost before private acknowledgement")
            assert receipts == [receipt]
        return result

    monkeypatch.setattr(witness.preparer, "acknowledge", private_ack)
    monkeypatch.setattr(witness.inspector, "observe_ready", ready)
    monkeypatch.setattr(witness.service, "record_remote_activation", commit)
    qualification = witness.launcher.activate(witness.task, witness.reference, parked)
    assert witness.launcher.activation_state == "active"
    assert events == ["ack_started", "commit", *(["replayed_commit"] if lost_reply else []),
                      "accepted", "acknowledged", "ready"]
    assert witness.service._latest_remote_activation(witness.task_id) == qualification
    assert host_bootstrap._parked_host_identity_matches(parked.handle.state)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        task = witness.service.task(witness.task_id)["task"]
        if task["status"] in {"completed", "failed"}:
            break
        time.sleep(0.02)
    assert task["status"] == "completed", task
    if lost_reply:
        # Keep the after-claim replay witness at a phase where a real claim has
        # happened. The original owner receipt must not admit another attempt.
        assert task["status"] != "queued"
        assert witness.launcher.activation_host is parked
        assert witness.launcher.activation_qualification == qualification
        assert receipts == [exact_receipt(qualification)]
        with witness.service.store._mutex:
            attempt_ids = [row[0] for row in witness.service.store.conn.execute(
                "SELECT id FROM attempts WHERE task_id=?", (witness.task_id,),
            )]
        assert len(attempt_ids) == 1
        outputs_before_replay = witness.service.managed_outputs(witness.task_id)
        assert record(witness.task_id, qualification, identity=OWNER) == qualification
        assert receipts == [exact_receipt(qualification)]
        assert witness.launcher.activation_state == "active"
        assert witness.service.task(witness.task_id)["task"]["status"] == "completed"
        assert host_bootstrap._parked_host_identity_matches(parked.handle.state)
        with witness.service.store._mutex:
            assert [row[0] for row in witness.service.store.conn.execute(
                "SELECT id FROM attempts WHERE task_id=?", (witness.task_id,),
            )] == attempt_ids
        assert witness.service.managed_outputs(witness.task_id) == outputs_before_replay
    with witness.service.store._mutex:
        assert witness.service.store.conn.execute("SELECT COUNT(*) FROM attempts WHERE task_id=?", (witness.task_id,)).fetchone()[0] == 1
    outputs = witness.service.managed_outputs(witness.task_id)
    assert sorted((output["role"], output["output_port"], output["variant_key"]) for output in outputs) == [
        ("log", "logs", "job.stderr"),
        ("log", "logs", "job.stdout"),
        ("result", "answer", "0"),
    ]
    answer = next(output for output in outputs if output["role"] == "result" and output["output_port"] == "answer")
    assert witness.service.object(answer["object_id"])[1] == b"accepted"
    assert witness.service.store.conn.execute(
        "SELECT COUNT(*) FROM events WHERE task_id=? AND kind='task.remote_activation_qualified'",
        (witness.task_id,),
    ).fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["ack", "ready", "cleanup"])
def test_precommit_failure_revokes_before_stopping_exact_host(resident_host, monkeypatch, failure):
    """Failures before and after acceptance preserve the exact local custody decision."""
    witness = resident_host
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)
    abort = witness.preparer.abort
    stopped = []
    if failure == "ready":
        # Independent readiness follows committed acceptance, the private ACK
        # and enablement. An unresolved observation must retain that generation.
        actor = witness.reference.executor_id
        credential_file = witness.daemon.worker_credential_path
        control = witness.launcher.credential_control
        actions = []
        provisioned = []
        ready_attempts = []

        def credential_snapshot():
            return (witness.daemon.credentials.actor_metadata(actor),
                    hashlib.sha256(credential_file.read_bytes()).hexdigest())

        def track_control(task_id, body):
            assert task_id == witness.task_id
            actions.append(body["action"])
            response = control(task_id, body)
            if body["action"] == "provision":
                assert response == {"credential_actor": actor, "credential_file": str(credential_file)}
                snapshot = credential_snapshot()
                assert snapshot[0]["qualified_activation"] == body["qualification"]
                provisioned.append(snapshot)
            return response

        def assert_retained_acceptance(handle):
            assert handle is parked.handle
            assert witness.launcher.activation_host is parked and witness.preparer._handle is handle
            assert witness.launcher.activation_state == "unknown"
            qualification = witness.service._latest_remote_activation(witness.task_id)
            assert qualification is not None and qualification == witness.launcher.activation_qualification
            with witness.service.store._mutex:
                assert witness.service._remote_activation_history(witness.task_id) == [
                    ("task.remote_activation_qualified", qualification),
                    ("task.remote_activation_accepted", {"activation_id": qualification["activation_id"]}),
                ]
            assert handle.grant_sent and handle.grant == {
                "activation_id": qualification["activation_id"],
                "credential_file": str(credential_file),
                "executor_incarnation": parked.executor_incarnation,
                "evidence_digest": parked.evidence_digest,
            }
            assert provisioned == [credential_snapshot()]
            assert provisioned[0][0]["qualified_activation"] == qualification
            RuntimeProtocolClient(witness.daemon.endpoint, credential_file.read_text().strip())._authenticate_worker(actor)
            assert not handle.aborted and handle.cleanup_error is None

        def fail_ready(handle):
            assert_retained_acceptance(handle)
            ready_attempts.append(handle)
            raise OSError("deliberate postcommit readiness failure")

        def refuse_abort(handle):
            stopped.append(handle)
            pytest.fail("postcommit readiness failure must not stop the retained host")

        monkeypatch.setattr(witness.launcher, "credential_control", track_control)
        monkeypatch.setattr(witness.inspector, "observe_ready", fail_ready)
        monkeypatch.setattr(witness.preparer, "abort", refuse_abort)
        with pytest.raises(OSError, match="deliberate postcommit readiness failure"):
            witness.launcher.activate(witness.task, witness.reference, parked)
        assert ready_attempts == [parked.handle, parked.handle]  # initial observation and reconciliation
        assert actions == ["provision", "enable", "enable"]
        assert stopped == []
        assert_retained_acceptance(parked.handle)
        assert host_bootstrap._parked_host_identity_matches(parked.handle.state)
        return

    def fail(*args, **kwargs):
        raise OSError("deliberate precommit failure")
    if failure == "ack":
        monkeypatch.setattr(witness.preparer, "acknowledge", fail)
    elif failure == "cleanup":
        def fail_before_accept(handle, grant, *, accept):
            assert handle is parked.handle and callable(accept)
            assert not handle.grant_sent
            qualification = witness.launcher.activation_qualification
            assert grant["activation_id"] == qualification["activation_id"]
            assert grant["executor_incarnation"] == parked.executor_incarnation
            assert grant["evidence_digest"] == parked.evidence_digest
            assert witness.service._latest_remote_activation(witness.task_id) is None
            with witness.service.store._mutex:
                assert witness.service._remote_activation_history(witness.task_id) == []
            metadata = witness.daemon.credentials.actor_metadata(witness.reference.executor_id)
            assert metadata["qualified_activation"] == qualification
            token = Path(grant["credential_file"]).read_text().strip()
            with pytest.raises(ApiError) as denied:
                RuntimeProtocolClient(witness.daemon.endpoint, token)._authenticate_worker(witness.reference.executor_id)
            assert denied.value.status == 401
            fail()
        monkeypatch.setattr(witness.preparer, "acknowledge", fail_before_accept)

    def stop(handle):
        assert witness.service._latest_remote_activation(witness.task_id) is None
        assert witness.daemon.credentials.actor_metadata(witness.reference.executor_id) is None
        stopped.append(handle)
        if failure == "cleanup":
            assert handle is parked.handle
            with witness.service.store._mutex:
                assert witness.service._remote_activation_history(witness.task_id) == [
                    ("task.remote_activation_revoked", {
                        "activation_id": witness.launcher.activation_qualification["activation_id"],
                        "unqualified": True,
                    }),
                ]
            assert not any(path.exists() or path.is_symlink() for path in
                           witness.daemon.credentials._paths(witness.reference.executor_id))
            raise OSError("cannot confirm exact cleanup")
        abort(handle)
    monkeypatch.setattr(witness.preparer, "abort", stop)
    with pytest.raises(OSError) as raised:
        witness.launcher.activate(witness.task, witness.reference, parked)
    assert stopped == [parked.handle]
    cleanup_uncertain = failure == "cleanup" or parked.handle.cleanup_error is not None
    assert witness.launcher.activation_state == ("unknown" if cleanup_uncertain else "inactive")
    assert witness.service._latest_remote_activation(witness.task_id) is None
    assert witness.daemon.credentials.actor_metadata(witness.reference.executor_id) is None
    assert witness.service.task(witness.task_id)["task"]["status"] == "queued"
    if failure == "cleanup":
        assert str(raised.value) == "cannot confirm exact cleanup"
        assert isinstance(raised.value.__context__, OSError)
        assert str(raised.value.__context__) == "deliberate precommit failure"
        assert witness.launcher.activation_host is parked and witness.preparer._handle is parked.handle
        assert not parked.handle.aborted
        with witness.service.store._mutex:
            assert witness.service.store.conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE task_id=?", (witness.task_id,),
            ).fetchone()[0] == 0


def _owned_parked_handle(tmp_path):
    """A real child in its own group, wrapped as the parked preparer's retained handle."""
    process = host_bootstrap.popen_owned_group(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    control = SimpleNamespace(close=lambda: None)
    preparer = host_bootstrap._ParkedPackHostPreparer(lambda reference: None)
    handle = host_bootstrap._ParkedPackHostHandle(
        process, control, None,
        {"pid": process.pid, "process_birth_id": host_bootstrap._host_birth_identity(process.pid),
         "ready_file": str(tmp_path / "not-ready.json")},
        "test-operation", "test-channel",
    )
    preparer._handle = handle
    return process, preparer, handle


def _forbid_group_and_census(monkeypatch):
    """Abort acts on the retained child tree: no numeric-group signal, no identity census."""
    def forbidden(*args, **kwargs):
        pytest.fail("abort of a retained child must not signal a numeric group or re-observe its identity")
    monkeypatch.setattr(os, "killpg", forbidden)
    monkeypatch.setattr(host_bootstrap, "_parked_host_identity_matches", forbidden)


@pytest.mark.parametrize("child_exits", [True, False], ids=["child-exit-race", "unverifiable-live-host"])
@pytest.mark.parametrize("has_primary", [True, False], ids=["primary-error", "no-primary-error"])
def test_abort_preserves_primary_failure_without_signaling_after_failed_identity(
    tmp_path, monkeypatch, child_exits, has_primary,
):
    """Failed identity observation retains the original failure and uncertainty."""
    process = host_bootstrap.popen_owned_group(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    control = SimpleNamespace(close=lambda: None)
    primary = OSError("original private ACK failed")
    preparer = host_bootstrap._ParkedPackHostPreparer(lambda reference: None)
    handle = host_bootstrap._ParkedPackHostHandle(
        process, control, None,
        {"pid": process.pid, "process_birth_id": host_bootstrap._host_birth_identity(process.pid),
         "ready_file": str(tmp_path / "not-ready.json")},
        "test-operation", "test-channel",
    )
    preparer._handle = handle
    ready_path = Path(handle.state["ready_file"])
    ready_path.write_text(json.dumps({"pid": process.pid,
                                     "process_birth_id": handle.state["process_birth_id"]}))
    assert ready_path.exists()
    observed = []
    terminate_group = host_bootstrap.terminate_group
    original_kill = os.kill

    def failed_identity(retained):
        # Abort delegates authority to this retained handle, not a fresh PID lookup.
        assert retained is process and handle.state["pid"] == process.pid and process.poll() is None
        observed.append("identity")
        if child_exits:
            process.stdin.close()
            assert process.wait(timeout=3) == 0
            return terminate_group(retained)
        raise host_bootstrap.CleanupUncertainError("host process tree cannot be verified safely")

    def forbidden_signal(*args, **kwargs):
        observed.append("signal")
        pytest.fail("failed identity observation must not authorize signaling")

    def observe_without_signaling(pid, sig):
        if sig == 0:
            return original_kill(pid, sig)
        forbidden_signal(pid, sig)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(host_bootstrap, "terminate_group", failed_identity)
            patch.setattr(os, "kill", observe_without_signaling)
            patch.setattr(os, "killpg", forbidden_signal)
            patch.setattr(process._astrid_custody, "signal", forbidden_signal)
            if has_primary:
                with pytest.raises(OSError) as caught:
                    try:
                        raise primary
                    except OSError:
                        preparer.abort(handle)
                        raise
                assert caught.value is primary
            elif child_exits:
                preparer.abort(handle)
            else:
                with pytest.raises(host_bootstrap.CleanupUncertainError) as caught:
                    preparer.abort(handle)
                assert caught.value is handle.cleanup_error
        if child_exits:
            assert handle.cleanup_error is None
            assert primary.__cause__ is None
        else:
            assert isinstance(handle.cleanup_error, host_bootstrap.CleanupUncertainError)
            assert "cannot be verified safely" in str(handle.cleanup_error)
            if has_primary:
                assert handle.cleanup_error is primary.__cause__
        assert observed == ["identity"]
        assert ready_path.exists() == (not child_exits)
        assert handle.aborted == child_exits
        assert (process.poll() is not None) == child_exits
    finally:
        if not process.stdin.closed:
            process.stdin.close()
        process.wait(timeout=3)


def test_abort_stops_the_retained_child_without_a_census_or_group_signal(tmp_path, monkeypatch):
    """Since retained process custody (32b044360) the owned child is stopped by its own handle."""
    process, preparer, handle = _owned_parked_handle(tmp_path)
    try:
        _forbid_group_and_census(monkeypatch)
        preparer.abort(handle)
        assert handle.aborted and handle.cleanup_error is None
        assert process.poll() is not None
        preparer.abort(handle)  # a second abort of the same handle is a no-op
    finally:
        if not process.stdin.closed:
            process.stdin.close()
        process.wait(timeout=3)


@pytest.mark.parametrize("has_primary", [True, False], ids=["primary-error", "no-primary-error"])
def test_abort_that_cannot_verify_cleanup_keeps_the_primary_failure_and_the_uncertainty(
    tmp_path, monkeypatch, has_primary,
):
    """A cleanup that cannot be verified is retained; the original failure stays primary."""
    process, preparer, handle = _owned_parked_handle(tmp_path)
    primary = OSError("original private ACK failed")
    uncertain = host_bootstrap.PackHostBootstrapError("host process tree cannot be verified safely")

    def unverifiable(_process):
        raise uncertain
    try:
        _forbid_group_and_census(monkeypatch)
        monkeypatch.setattr(host_bootstrap, "terminate_group", unverifiable)
        if has_primary:
            with pytest.raises(OSError) as caught:
                try:
                    raise primary
                except OSError:
                    preparer.abort(handle)
                    raise
            assert caught.value is primary and primary.__cause__ is uncertain
        else:
            with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
                preparer.abort(handle)
            assert caught.value is uncertain
        assert handle.cleanup_error is uncertain and not handle.aborted
        assert process.poll() is None  # nothing was stopped on uncertain evidence
    finally:
        monkeypatch.undo()
        if not process.stdin.closed:
            process.stdin.close()
        process.wait(timeout=3)


@pytest.mark.parametrize("changed", ["ready_marker", "registration", "machine"])
def test_independent_readiness_rejects_changed_evidence(resident_host, monkeypatch, changed):
    """Evidence that changes after acceptance never reports active; Runtime keeps the exact generation."""
    from runtime_protocol.errors import ConflictError

    witness = resident_host
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)
    await_ready = witness.preparer.await_ready
    def changed_after_start(handle):
        await_ready(handle)
        if changed == "ready_marker":
            marker = json.loads(witness.reference.ready_file.read_text())
            marker["output_root"] = "/foreign/output"
            witness.reference.ready_file.write_text(json.dumps(marker))
        elif changed == "registration":
            monkeypatch.setattr(witness.inspector, "executor_observer", lambda executor_id: None)
        else:
            monkeypatch.setattr(host_bootstrap.socket, "gethostname", lambda: "a-different-machine")
    monkeypatch.setattr(witness.preparer, "await_ready", changed_after_start)
    with pytest.raises((host_bootstrap.PackHostBootstrapError, ConflictError)):
        witness.launcher.activate(witness.task, witness.reference, parked)
    # Acceptance was already committed over the private channel: from there no exception authorizes
    # revoking the credential or stopping the host, and the launcher stays unresolved, never active.
    assert witness.launcher.activation_state == "unknown"
    assert witness.launcher.activation_host == parked
    assert witness.service._latest_remote_activation(witness.task_id) is not None
    assert witness.daemon.credentials.actor_metadata(witness.reference.executor_id) is not None
    assert not parked.handle.aborted and parked.handle.cleanup_error is None


def test_remote_provider_identity_stays_fail_closed_without_provider_authority(resident_host, monkeypatch):
    """D46: a local machine observation cannot be promoted into a RunPod identity claim."""
    witness = resident_host
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)
    witness.inspector.provider_observer = lambda handle: {
        "account_ref": "unsupported-test-provider",
        "pod_id": "unsupported-test-pod",
    }
    try:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="provider identity changed"):
            witness.inspector.observe(parked.handle)
    finally:
        witness.inspector.provider_observer = None


def test_uncertain_commit_preserves_exact_host_and_credential(resident_host, monkeypatch):
    """Acceptance whose reply is lost twice may have committed: keep the generation, never revoke or stop."""
    from runtime_protocol.errors import ConflictError

    witness = resident_host
    parked = witness.launcher.park(witness.reference, target=witness.reference.effective_target)
    record = witness.service.record_remote_activation
    def commits_but_reply_is_lost(*args, **kwargs):
        record(*args, **kwargs)
        raise OSError("commit transport unresolved")
    monkeypatch.setattr(witness.service, "record_remote_activation", commits_but_reply_is_lost)
    monkeypatch.setattr(witness.preparer, "abort", lambda handle: pytest.fail("uncertain commit must not stop host"))
    # Runtime cannot prove the commit failed: its exact cleanup refuses, leaving everything in place.
    with pytest.raises(ConflictError, match="reconcile before cleanup"):
        witness.launcher.activate(witness.task, witness.reference, parked)
    assert witness.launcher.activation_state == "unknown"
    assert witness.launcher.activation_host == parked
    assert witness.service._latest_remote_activation(witness.task_id) is not None
    assert witness.daemon.credentials.actor_metadata(witness.reference.executor_id) is not None
    assert not parked.handle.aborted and parked.handle.cleanup_error is None
    assert host_bootstrap._parked_host_identity_matches(parked.handle.state)


def test_real_disabled_bearer_fails_handshake_and_enabled_bearer_becomes_ready(real_runtime):
    daemon = real_runtime()
    try:
        token, _path = daemon.credentials.provision(
            "activation-host", ["handshake", "worker:execute"], enabled=False,
        )
        client = RuntimeProtocolClient(daemon.endpoint, token)
        assert client.health().status == "ok"
        with pytest.raises(ApiError) as rejected:
            client._authenticate_worker("activation-host")
        assert rejected.value.status == 401
        daemon.credentials.enable_actor("activation-host")
        _await_enabled_runtime_credential(client, executor_id="activation-host", timeout_seconds=1)
        daemon.credentials.disable_actor("activation-host")
        with pytest.raises(ApiError) as rejected:
            client._authenticate_worker("activation-host")
        assert rejected.value.status == 401
    finally:
        daemon.stop()


@pytest.mark.darwin_native  # the control channel pins its peer by Darwin audit token (custody_broker._peer_token)
def test_local_host_control_is_separate_and_survives_multiple_bounded_requests(monkeypatch):
    import socket
    from astrid.core.execution.generic_host import LocalExecutionPreparation, _read_activation_frame, _send_activation_frame
    control_parent, control_child = socket.socketpair()
    activation_parent, activation_child = socket.socketpair()
    service = LocalExecutionPreparation(operation_id="op", channel_id="channel")
    calls = []
    def dispatch(frame):
        calls.append(frame)
        return {"version": "runtime.local-execution-host/v1", "status": "prepared", "ordinal": len(calls)}
    monkeypatch.setattr(service, "dispatch", dispatch)
    thread = service.serve_control(control_child.detach())
    try:
        control_parent.settimeout(1)
        for ordinal in (1, 2):
            _send_activation_frame(control_parent, {"command": "report_local_execution", "operation_id": "op"})
            assert _read_activation_frame(control_parent)["ordinal"] == ordinal
        activation_parent.sendall(b"activation-remains-separate")
        assert activation_child.recv(100) == b"activation-remains-separate"
        assert len(calls) == 2
    finally:
        control_parent.close(); activation_parent.close(); activation_child.close()
        thread.join(timeout=1)
    assert service.control_error is not None  # EOF is uncertainty, never exit proof.
