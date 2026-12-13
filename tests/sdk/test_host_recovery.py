"""A pack host is acted on by its registration, whichever process launched it."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.product_resources import product_resource
from astrid.core._shared.boot_manifest import load_boot_manifest_hash
from astrid.core.execution import generic_host, process_group
from astrid.core.execution.generic_host import (
    source_checkout_closure_digest,
    source_checkout_digest,
)
from astrid.sdk import host_bootstrap
from tests.sdk.test_host_bootstrap_source_identity import (
    _materialize_source_closure as _materialize_host_closure,
)

FAKE_PID = 4242
MODULE_ARGS = ["-m", "astrid.core.execution.generic_host", "run", "--support-root"]
# A leader that optionally keeps one child running, then idles.
LEADER = ("import subprocess,sys,time;"
          "c=subprocess.Popen([sys.executable,'-c','import sys;sys.stdin.buffer.read()'],stdin=sys.stdin,start_new_session=sys.argv[1]=='task') if sys.argv[1] in ('child','task') else None;"
          "open(sys.argv[2],'w').write(str(c.pid if c else 0));"
          "time.sleep(300 if sys.argv[3]=='stay' else 0)")


def _materialize_source_closure(root: Path) -> None:
    _materialize_host_closure(root)
    fixture_matrix = root / "astrid" / "resources" / "astrid-beta-capabilities.json"
    fixture_matrix.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(product_resource("astrid-beta-capabilities.json"), fixture_matrix)


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp, self.mp = tmp_path, monkeypatch
        monkeypatch.delenv("ASTRID_TIMELINE_SCHEMA_PYTHONPATH", raising=False)
        self.source = tmp_path / "source"
        (self.source / "astrid" / "packs").mkdir(parents=True)
        _materialize_source_closure(self.source)
        self.support = tmp_path / "support"
        (self.support / "credentials").mkdir(parents=True)
        self.credential = self.support / "credentials" / "worker.token"
        self.credential.write_text("worker", encoding="utf-8")
        os.chmod(self.credential, 0o600)
        owner = self.support / "credentials" / "owner.token"
        owner.write_text("owner", encoding="utf-8")
        host_bootstrap.platform.owner_only(owner)
        self.value = {
            "worker_credential_file": str(self.credential), "source_checkout": str(self.source),
            "worker_actor": host_bootstrap.PACK_HOST_ACTOR, "worker_scopes": list(host_bootstrap.PACK_HOST_SCOPES),
            "endpoint": "http://runtime.test", "runtime_epoch": "epoch-1",
            "runtime_instance_id": "instance-1", "schema_digest": "schema-1",
        }
        self.launches: list[dict] = []
        self.procs: list[subprocess.Popen] = []
        # The fake host writes no Remotion launch marker, so ambient Remotion provisioning must not
        # make the reuse path refuse it; the Remotion gate has its own test below.
        monkeypatch.delenv("ASTRID_REMOTION_PROJECT_DIR", raising=False)
        inventory = SimpleNamespace(identity="", roots=(), sources=())
        monkeypatch.setattr("astrid.core.pack.source_setup.active_source_inventory", lambda: inventory)

        class Client:
            def __init__(self, _endpoint, token):
                self.token = token
            def health(self):
                return {"status": "ok", "runtime_epoch": "epoch-1", "runtime_instance_id": "instance-1",
                        "schema_digest": "schema-1"}
            def _authenticate_worker(self, _executor_id):
                return "realm-1"
            @property
            def generated(self):
                assert self.token == "owner", "exact executor observation requires the Runtime owner"
                return SimpleNamespace(get_executor=lambda _executor_id: SimpleNamespace(
                    executor_id=host_bootstrap.PACK_HOST_ACTOR, readiness="ready",
                    runtime_epoch="epoch-1", source_epoch="source-epoch-1",
                    source_digest="source-digest-1", dependency_digest="dependency-digest-1",
                    capabilities=[SimpleNamespace(status="ready")],
                ))
        monkeypatch.setattr(generic_host, "RuntimeProtocolClient", Client)
        real_birth = host_bootstrap._host_birth_identity
        monkeypatch.setattr(host_bootstrap, "_host_birth_identity",
                            lambda pid: "birth-1" if pid == FAKE_PID else real_birth(pid))
        monkeypatch.setattr(host_bootstrap, "popen_owned_group", self._popen)
        monkeypatch.setattr(host_bootstrap, "_IDLE_CHECK_INTERVAL_SECONDS", 0.0)
        monkeypatch.setattr(host_bootstrap, "_GROUP_GRACE_SECONDS", 2.0)

    def _popen(self, argv, **kwargs):
        self.launches.append({"argv": list(argv), "env": kwargs["env"]})
        manifest = self.support / "astrid-host" / "boot-manifest.json"
        (self.support / "generic-host.ready.json").write_text(json.dumps({
            "status": "ready", "pid": FAKE_PID, "process_birth_id": "birth-1",
            "python_executable": host_bootstrap._pack_host_python_executable(),
            "endpoint": "http://runtime.test", "executor_id": host_bootstrap.PACK_HOST_ACTOR,
            "ready_file": str(self.support / "generic-host.ready.json"),
            "credential_file": str(self.credential), "support_root": str(self.support),
            "source_checkout": str(self.source), "source_checkout_digest": source_checkout_digest(self.source),
            "source_closure_digest": source_checkout_closure_digest(self.source),
            "source_inventory_identity": "",
            "boot_manifest_path": str(manifest),
            "boot_manifest_hash": load_boot_manifest_hash(manifest, support_root=self.support),
            "runtime_instance_id": "instance-1", "runtime_epoch": "epoch-1", "schema_digest": "schema-1",
            "source_epoch": "source-epoch-1",
            "registration": {
                "source_epoch": "source-epoch-1", "source_digest": "source-digest-1",
                "dependency_digest": "dependency-digest-1",
            },
            "ready_capabilities": [],
        }), encoding="utf-8")
        return SimpleNamespace(pid=FAKE_PID, poll=lambda: None)

    def ensure(self):
        return host_bootstrap.ensure_pack_host(self.value, reconfigure_action="reconfigure")

    def marker(self, name="generic-host.json") -> dict:
        return json.loads((self.support / name).read_text(encoding="utf-8"))

    def register(self, pid: int, birth: str | None = None, **changes) -> None:
        """Point the markers a first (fake) launch wrote at *pid*."""
        for name in ("generic-host.json", "generic-host.ready.json"):
            data = self.marker(name)
            data.update(pid=pid, process_birth_id=birth or host_bootstrap._host_birth_identity(pid))
            if name == "generic-host.json":
                data.update(changes)
            (self.support / name).write_text(json.dumps(data), encoding="utf-8")

    def host(self, child: str = "none", stay: bool = True) -> tuple[subprocess.Popen, int]:
        """A real process leading its own session that looks like a pack host."""
        record = self.tmp / f"child-{len(self.procs)}.pid"
        proc = subprocess.Popen([sys.executable, "-c", LEADER, child, str(record), "stay" if stay else "go",
                                 *MODULE_ARGS, str(self.support)], start_new_session=True, stdin=subprocess.PIPE)
        self.procs.append(proc)
        deadline = time.monotonic() + 10
        while not record.exists() or not record.read_text():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        return proc, int(record.read_text())

    def kill_leader(self, proc: subprocess.Popen) -> None:
        """Register the live leader (so its start time is recorded), then kill only it."""
        self.register(proc.pid)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()

    def cleanup(self) -> None:
        for proc in self.procs:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    h.ensure()  # a first launch writes the markers every case starts from
    h.launches.clear()
    yield h
    h.cleanup()


def test_copied_registration_is_foreign_and_its_markers_are_dropped(tmp_path):
    support = tmp_path / "runtime-r1"
    other = tmp_path / "runtime-r0"
    support.mkdir()
    other.mkdir()
    copied = {"support_root": str(other), "pid": 4242}
    state_path = support / "generic-host.json"
    ready_path = support / "generic-host.ready.json"
    state_path.write_text(json.dumps(copied))
    ready_path.write_text("{}")

    assert host_bootstrap._same_support_root(copied, support) is False
    assert host_bootstrap._same_support_root({"support_root": str(support)}, support) is True

    host_bootstrap._drop_foreign_registration(state_path, ready_path)
    assert not state_path.exists()
    assert not ready_path.exists()
    assert other.is_dir()


def test_launcher_attaches_to_healthy_host_from_another_checkout(harness, monkeypatch, tmp_path):
    h = harness
    second = tmp_path / "second-source"
    (second / "astrid" / "packs").mkdir(parents=True)
    _materialize_source_closure(second)
    h.value["source_checkout"] = str(second)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    from astrid.core.gateway import dispatch
    monkeypatch.setattr(
        dispatch, "compose_profile_handoff",
        lambda *_args, **_kwargs: pytest.fail("attach must preserve the resident boot manifest"),
    )

    result = host_bootstrap.ensure_pack_host(
        h.value, reconfigure_action="reconfigure", attach_healthy=True,
    )

    assert result["host_status"] == "ready"
    assert result["host_pid"] == FAKE_PID
    assert result["host_source_checkout_digest"] == source_checkout_digest(h.source)
    assert h.launches == []


@pytest.mark.parametrize("fault", [
    "unready-registration", "changed-registration-generation", "changed-resident-source",
])
def test_launcher_replaces_cross_checkout_host_when_resident_is_unhealthy(
    harness, monkeypatch, tmp_path, fault,
):
    h = harness
    resident_source = h.source
    second = tmp_path / "second-source"
    (second / "astrid" / "packs").mkdir(parents=True)
    _materialize_source_closure(second)
    h.value["source_checkout"] = str(second)
    h.source = second
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    retired = []
    monkeypatch.setattr(host_bootstrap, "_retire_host_locked",
                        lambda state, support, **_kwargs: retired.append(dict(state)))

    if fault == "unready-registration":
        client_type = generic_host.RuntimeProtocolClient

        class UnreadyClient(client_type):
            @property
            def generated(self):
                return SimpleNamespace(get_executor=lambda _executor_id: SimpleNamespace(
                    executor_id=host_bootstrap.PACK_HOST_ACTOR, readiness="starting",
                    runtime_epoch="epoch-1", source_epoch="source-epoch-1",
                    source_digest="source-digest-1", dependency_digest="dependency-digest-1",
                    capabilities=[SimpleNamespace(status="ready")],
                ))

        monkeypatch.setattr(generic_host, "RuntimeProtocolClient", UnreadyClient)
    elif fault == "changed-registration-generation":
        client_type = generic_host.RuntimeProtocolClient

        class SupersededClient(client_type):
            @property
            def generated(self):
                return SimpleNamespace(get_executor=lambda _executor_id: SimpleNamespace(
                    executor_id=host_bootstrap.PACK_HOST_ACTOR, readiness="ready",
                    runtime_epoch="epoch-1", source_epoch="source-epoch-2",
                    source_digest="source-digest-1", dependency_digest="dependency-digest-1",
                    capabilities=[SimpleNamespace(status="ready")],
                ))

        monkeypatch.setattr(generic_host, "RuntimeProtocolClient", SupersededClient)
    else:
        (resident_source / "astrid" / "packs" / "changed.marker").write_text("changed")
    result = host_bootstrap.ensure_pack_host(
        h.value, reconfigure_action="reconfigure", attach_healthy=True,
    )

    assert result["host_status"] == "ready"
    assert len(retired) == 1
    assert len(h.launches) == 1


def _defunct(pid: int) -> bool:
    """True for a terminated process whose parent has not reaped it yet."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[:1] == ["Z"]


def _gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        if _defunct(pid):
            return True  # killed, awaiting a reaper (a container's PID 1 may reap late)
        time.sleep(0.05)
    return False


def test_gone_host_with_empty_group_is_dropped_and_relaunched(harness):
    proc, _ = harness.host()
    harness.kill_leader(proc)
    harness.ensure()
    assert len(harness.launches) == 1
    assert harness.marker()["pid"] == FAKE_PID


def test_dead_leader_with_surviving_member_is_killed_then_dropped(harness):
    proc, member = harness.host(child="child")
    harness.kill_leader(proc)
    assert not _gone(member, 0.2), "the orphan must be alive before recovery"
    harness.ensure()
    assert _gone(member), "orphan in the dead host's group must be killed"
    assert len(harness.launches) == 1 and harness.marker()["pid"] == FAKE_PID


def test_darwin_dead_leader_with_surviving_member_is_refused_without_signal(tmp_path, monkeypatch):
    """Declared Darwin split of the case above (Lead RULING 7660464644 item 2), as a seam contract.

    The orphan's only valid waiter was the dead leader and Darwin grants no signal
    authority without it, so retirement must refuse with the typed orphan refusal,
    signal nothing and keep both markers byte-identical. Darwin is simulated through
    the census and signal seams; the native Darwin run is held for the 38-L10
    fixture map and darwin selector edit.
    """
    leader, member, birth = 5000, 5001, "darwin-birth-1"
    monkeypatch.setattr(host_bootstrap.sys, "platform", "darwin")
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 1)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot",
                        lambda: {member: SimpleNamespace(pid=member, pgid=leader, birth="member-birth")})
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda pid: pid == member)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    signalled = []
    monkeypatch.setattr(host_bootstrap, "signal_observed_group",
                        lambda *args, **kwargs: signalled.append((args, kwargs)))
    state = {"pid": leader, "process_birth_id": birth, "support_root": str(tmp_path)}
    registration, ready = tmp_path / "generic-host.json", tmp_path / "generic-host.ready.json"
    registration.write_text(json.dumps(state), encoding="utf-8")
    ready.write_text(json.dumps({"pid": leader, "process_birth_id": birth}), encoding="utf-8")
    before = (registration.read_bytes(), ready.read_bytes())

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="leader is gone"):
        host_bootstrap._retire_host_locked(state, tmp_path)

    assert signalled == [], "no signal may reach an orphan whose waiter is gone"
    assert (registration.read_bytes(), ready.read_bytes()) == before

    # The refusal must also precede _stop_group's retained route: a held handle
    # is not authority for a group whose original waiter is gone.  With the
    # pre-check deleted the retained route would call terminate_group instead.
    handle = SimpleNamespace(_astrid_host_support_root=str(tmp_path))
    host_bootstrap._RETAINED_HOSTS[(leader, birth)] = handle
    terminated = []
    monkeypatch.setattr(host_bootstrap, "terminate_group",
                        lambda process, **kwargs: terminated.append(process))
    try:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="leader is gone"):
            host_bootstrap._stop_group(leader, leader_birth=birth, support_root=str(tmp_path))
        assert terminated == [] and signalled == []
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((leader, birth), None)


def test_darwin_dead_leader_with_empty_group_retires_cleanly(tmp_path, monkeypatch):
    """A dead leader whose group is empty is a clean exit, not an orphan refusal."""
    leader, birth = 5000, "darwin-birth-2"
    monkeypatch.setattr(host_bootstrap.sys, "platform", "darwin")
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 1)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: {})
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: False)
    signalled = []
    monkeypatch.setattr(host_bootstrap, "signal_observed_group",
                        lambda *args, **kwargs: signalled.append((args, kwargs)))

    assert host_bootstrap._stop_group(leader, leader_birth=birth, support_root=str(tmp_path)) is False
    assert signalled == [], "an empty group behind a dead leader must retire without a signal"


def test_darwin_empty_group_retires_a_retained_handle_and_drops_its_entry(tmp_path, monkeypatch):
    """A retained handle whose group is empty is settled, not left keyed for later borrowing."""
    leader, birth = 5000, "darwin-birth-3"
    monkeypatch.setattr(host_bootstrap.sys, "platform", "darwin")
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 1)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: {})
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: False)
    monkeypatch.setattr(host_bootstrap, "signal_observed_group",
                        lambda *args, **kwargs: pytest.fail("signalled an empty group"))
    reaped = []
    handle = SimpleNamespace(_astrid_host_support_root=str(tmp_path), poll=lambda: reaped.append(True) or 0)
    host_bootstrap._RETAINED_HOSTS[(leader, birth)] = handle
    try:
        assert host_bootstrap._stop_group(leader, leader_birth=birth, support_root=str(tmp_path)) is False
        assert (leader, birth) not in host_bootstrap._RETAINED_HOSTS
        assert reaped == [True]
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((leader, birth), None)


def test_live_host_with_stale_source_is_retired_by_registration_when_idle(harness):
    proc, _ = harness.host()
    harness.register(proc.pid, source_closure_digest="stale")
    harness.ensure()
    assert proc.wait(timeout=10) is not None
    assert len(harness.launches) == 1 and harness.marker()["pid"] == FAKE_PID


def test_node_discovery_exception_leaves_host_running_and_render_unconfigured(harness, monkeypatch, caplog):
    project = harness.source / "remotion"
    (project / "node_modules").mkdir(parents=True)
    (project / "package.json").write_text("{}", encoding="utf-8")
    (harness.source / "astrid" / "core" / "execution" / "generic_host.py").write_text(
        "# source changed to require a host replacement\n", encoding="utf-8"
    )
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    retired = []
    monkeypatch.setattr(host_bootstrap, "_retire_host_locked", lambda state, support: retired.append(dict(state)))

    def fail_node_discovery(*_args, **_kwargs):
        raise RuntimeError("Node discovery unavailable")

    monkeypatch.setattr("astrid.core.rendering.node_pin.resolve_pinned_node", fail_node_discovery)
    harness.ensure()

    assert len(harness.launches) == 1
    assert len(retired) == 1
    child_env = harness.launches[0]["env"]
    assert "ASTRID_NODE_EXECUTABLE" not in child_env
    assert "Node discovery unavailable" in caplog.text


def test_busy_prior_host_is_not_replaced(harness, monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: False)
    retired = []
    monkeypatch.setattr(host_bootstrap, "_retire_host_locked", lambda state, support: retired.append(dict(state)))

    (harness.source / "astrid" / "core" / "execution" / "generic_host.py").write_text(
        "# source changed to require a host replacement\n", encoding="utf-8"
    )
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="busy"):
        harness.ensure()

    assert not harness.launches and not retired


def test_busy_live_host_is_deferred_and_untouched(harness):
    proc, child = harness.host(child="task")  # task work runs in its own session
    harness.register(proc.pid, source_closure_digest="stale")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="busy"):
        harness.ensure()
    assert proc.poll() is None and not _gone(child, 0.2)
    assert harness.marker()["pid"] == proc.pid and not harness.launches


def test_live_matching_host_is_reused(harness):
    proc, _ = harness.host()
    harness.register(proc.pid)
    assert harness.ensure()["host_pid"] == proc.pid
    assert not harness.launches and proc.poll() is None


def test_spawn_env_excludes_job_lease(harness, monkeypatch):
    monkeypatch.setenv("OTTO_HEAVY_LEASE", "lease-123")
    monkeypatch.setenv("KEEP_ME", "1")
    harness.register(harness.host()[0].pid, source_closure_digest="stale")
    harness.ensure()
    env = harness.launches[0]["env"]
    assert "OTTO_HEAVY_LEASE" not in env and env["KEEP_ME"] == "1"


def test_pid_reused_by_unrelated_process_is_never_signalled(harness):
    proc, child = harness.host(child="child")
    harness.register(proc.pid, birth="not-its-start-time")
    harness.ensure()
    assert proc.poll() is None and not _gone(child, 0.2)
    assert len(harness.launches) == 1 and harness.marker()["pid"] == FAKE_PID
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._stop_group(os.getpgrp())  # never our own group



def test_host_helper_in_its_own_group_is_not_work(harness):
    # The per-claim git preflight runs in the host's own process group: not a task.
    proc, helper = harness.host(child="child")
    harness.register(proc.pid, source_closure_digest="stale")
    harness.ensure()
    assert proc.wait(timeout=10) is not None and len(harness.launches) == 1


def test_published_busy_record_decides(harness):
    proc, _ = harness.host()
    harness.register(proc.pid, source_closure_digest="stale")
    busy = harness.support / "generic-host.busy.json"
    busy.write_text(json.dumps({"pid": proc.pid, "active": 1}), encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="busy"):
        harness.ensure()
    assert proc.poll() is None
    busy.write_text(json.dumps({"pid": proc.pid, "active": 0}), encoding="utf-8")
    harness.ensure()
    assert proc.wait(timeout=10) is not None and len(harness.launches) == 1


def test_host_publishes_its_in_flight_task_count(tmp_path):
    from astrid.core.execution import generic_host
    path = tmp_path / generic_host.BUSY_NAME
    generic_host._publish_busy(path, +1)
    assert json.loads(path.read_text())["active"] >= 1 and json.loads(path.read_text())["pid"] == os.getpid()
    generic_host._publish_busy(path, -1)
    assert json.loads(path.read_text())["active"] == 0
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)



@pytest.mark.posix_native  # POSIX-only process-group API
def test_stop_group_signals_anchored_group_and_refuses_a_reused_leader(owned_process_groups):
    from astrid.core.execution.process_group import process_birth_identity
    code = ("import subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)']);time.sleep(300)")
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    owned_process_groups.record(proc)
    try:
        deadline = time.monotonic() + 15
        while len(host_bootstrap._group_survivors(proc.pid)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        birth = process_birth_identity(proc.pid)
        assert birth and len(host_bootstrap._group_survivors(proc.pid)) == 2
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="reused"):
            host_bootstrap._stop_group(proc.pid, leader_birth=birth + "x")
        assert proc.poll() is None
        host_bootstrap._stop_group(proc.pid, grace=2.0, leader_birth=birth)
        proc.wait(timeout=10)
        assert not host_bootstrap._group_survivors(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_stop_group_signals_only_the_registered_anchored_group(monkeypatch):
    calls = []
    census = {
        4321: SimpleNamespace(pid=4321, pgid=4321, birth="birth-current"),
        4322: SimpleNamespace(pid=4322, pgid=4321, birth="child-birth"),
    }
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: census)
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: True)
    monkeypatch.setattr(host_bootstrap.os, "getpid", lambda: 9999)
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 8765)
    def signal_group(pgid, signum, *, leader_birth):
        assert leader_birth == "birth-current"
        calls.append((pgid, signum))
        census.clear()
    monkeypatch.setattr(host_bootstrap, "signal_observed_group", signal_group)

    assert host_bootstrap._stop_group(4321, grace=0, leader_birth="birth-current") is False
    assert calls == [(4321, host_bootstrap.platform.TERM)]

    calls.clear()
    census.update({
        4321: SimpleNamespace(pid=4321, pgid=4321, birth="replacement-birth"),
        4322: SimpleNamespace(pid=4322, pgid=4321, birth="child-birth"),
    })
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="reused"):
        host_bootstrap._stop_group(4321, grace=0, leader_birth="birth-current")
    assert calls == []

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="unsafe"):
        host_bootstrap._stop_group(8765, grace=0, leader_birth="birth-current")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="lacks a leader birth anchor"):
        host_bootstrap._stop_group(4321, grace=0)
    assert calls == []


def test_stop_group_rechecks_leader_birth_before_escalation(monkeypatch):
    leader = SimpleNamespace(pid=4321, pgid=4321, birth="registered-birth")
    calls = []
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: {4321: leader})
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: True)
    monkeypatch.setattr(host_bootstrap.os, "getpid", lambda: 9999)
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 8765)
    def signal_group(pgid, signum, *, leader_birth):
        assert leader_birth == "registered-birth"
        calls.append((pgid, signum))
        leader.birth = "replacement-birth"
    monkeypatch.setattr(host_bootstrap, "signal_observed_group", signal_group)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="reused"):
        host_bootstrap._stop_group(4321, grace=0, leader_birth="registered-birth")
    assert calls == [(4321, host_bootstrap.platform.TERM)]


def test_stop_group_reports_sigkill_escalation_without_live_processes(monkeypatch):
    state = {"alive": True}
    calls = []

    def survivors(_pgid, *, leader_birth=None):
        if leader_birth is not None:
            assert leader_birth == "birth-current"
        return [4321] if state["alive"] else []

    def signal_group(pgid, signum, *, leader_birth):
        assert leader_birth == "birth-current"
        calls.append((pgid, signum))
        if signum == host_bootstrap.platform.KILL:
            state["alive"] = False

    monkeypatch.setattr(host_bootstrap, "_group_survivors", survivors)
    monkeypatch.setattr(host_bootstrap.os, "getpid", lambda: 9999)
    monkeypatch.setattr(host_bootstrap.platform, "process_group", lambda _pid: 8765)
    monkeypatch.setattr(host_bootstrap, "signal_observed_group", signal_group)

    forced = host_bootstrap._stop_group(4321, grace=0, leader_birth="birth-current")

    assert forced is True
    assert calls == [(4321, host_bootstrap.platform.TERM), (4321, host_bootstrap.platform.KILL)]


def test_matching_retained_host_binds_the_handle_to_its_support_root(tmp_path):
    process = SimpleNamespace(_astrid_host_support_root=str(tmp_path / "launch-root"))
    host_bootstrap._RETAINED_HOSTS[(4321, "birth-current")] = process
    try:
        assert host_bootstrap._matching_retained_host(4321, "birth-current") is process
        same = host_bootstrap._matching_retained_host(
            4321, "birth-current", str(tmp_path / "launch-root"))
        other = host_bootstrap._matching_retained_host(
            4321, "birth-current", str(tmp_path / "other-root"))
        assert same is process and other is None
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, "birth-current"), None)


@pytest.mark.linux_native
def test_retained_census_complete_requires_a_matching_retained_handle(monkeypatch):
    monkeypatch.setattr(process_group, "_tree_census_complete", lambda _process, _snapshot: True)
    host_bootstrap._RETAINED_HOSTS.pop((4321, "birth-current"), None)
    snapshot = {4321: SimpleNamespace(pid=4321, pgid=4321, birth="birth-current")}
    assert host_bootstrap._retained_census_complete(4321, "birth-current", snapshot) is False


@pytest.mark.linux_native
def test_retained_census_complete_refuses_a_census_row_of_another_incarnation(monkeypatch):
    process = object()
    host_bootstrap._RETAINED_HOSTS[(4321, "birth-current")] = process
    monkeypatch.setattr(process_group, "_tree_census_complete", lambda _process, _snapshot: True)
    snapshot = {4321: SimpleNamespace(pid=4321, pgid=4321, birth="another-incarnation")}
    try:
        assert host_bootstrap._retained_census_complete(4321, "birth-current", snapshot) is False
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, "birth-current"), None)


def _partial_census(rows=None):
    census = process_group._Census(rows or {})
    census.status = "partial"
    return census


@pytest.mark.linux_native
def test_group_survivors_refuses_an_incomplete_census_unless_a_retained_handle_covers_it(monkeypatch):
    """M5 seam: an incomplete census is refused without this process's retained launch.

    The census is patched, not observed: this sandbox's census is partial, so the
    product's gate would be exercised nondeterministically.
    """
    birth = "proc-start-ticks:100;boot:boot-1;pidns:1"
    census = _partial_census({4321: SimpleNamespace(pid=4321, pgid=4321, birth=birth)})
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: census)
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: True)
    host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="process group census incomplete"):
        host_bootstrap._group_survivors(4321, leader_birth=birth)

    host_bootstrap._RETAINED_HOSTS[(4321, birth)] = SimpleNamespace()
    monkeypatch.setattr(process_group, "_tree_census_complete", lambda _process, _snapshot: True)
    try:
        assert host_bootstrap._group_survivors(4321, leader_birth=birth) == [4321]
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)


@pytest.mark.linux_native
def test_registered_host_absence_refuses_an_incomplete_census_unless_retained_custody_covers_it(monkeypatch):
    """M6 seam: an absent registration is only 'gone' when a census proves it."""
    birth = "proc-start-ticks:100;boot:boot-1;pidns:1"
    state = {"pid": 4321, "process_birth_id": birth}
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: _partial_census())
    host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="host absence unproved"):
        host_bootstrap._registered_host_status(state)

    host_bootstrap._RETAINED_HOSTS[(4321, birth)] = SimpleNamespace()
    monkeypatch.setattr(process_group, "_tree_census_complete", lambda _process, _snapshot: True)
    try:
        assert host_bootstrap._registered_host_status(state) == "gone"
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)


@pytest.mark.linux_native
def test_descendant_snapshot_refuses_an_incomplete_census_unless_retained_custody_covers_it(monkeypatch):
    """M10 seam: an incomplete census is not an empty descendant tree."""
    birth = "proc-start-ticks:100;boot:boot-1;pidns:1"
    census = _partial_census({
        4321: SimpleNamespace(pid=4321, ppid=1, pgid=4321, birth=birth),
        4322: SimpleNamespace(pid=4322, ppid=4321, pgid=4321, birth="child-birth"),
    })
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: census)
    host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="host descendant census incomplete"):
        host_bootstrap._descendant_snapshot(4321)

    host_bootstrap._RETAINED_HOSTS[(4321, birth)] = SimpleNamespace()
    monkeypatch.setattr(process_group, "_tree_census_complete", lambda _process, _snapshot: True)
    try:
        assert host_bootstrap._descendant_snapshot(4321) == {4322: ("child-birth", 4321)}
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)


def test_terminate_old_host_never_routes_a_reused_registration_through_retained_custody(monkeypatch):
    birth = "proc-start-ticks:100;boot:boot-1;pidns:1"
    process = SimpleNamespace(_astrid_host_support_root="/support")
    host_bootstrap._RETAINED_HOSTS[(4321, birth)] = process
    terminated = []
    monkeypatch.setattr(host_bootstrap, "terminate_group",
                        lambda retained, **kwargs: terminated.append(retained))
    state = {"pid": 4321, "process_birth_id": birth, "support_root": "/support"}
    try:
        assert host_bootstrap._terminate_old_host(state, status="reused") is False
        assert terminated == []
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((4321, birth), None)


def test_registered_windows_host_uses_kernel_identity_without_posix_census(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    state = {
        "pid": 4321, "process_birth_id": "windows-creation:1234",
        "support_root": r"C:\Astrid\support\runtime",
        "python_executable": r"C:\Astrid\venv\Scripts\python.exe",
    }
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda pid: {
        "pid": pid, "birth_id": "windows-creation:1234", "uid": "sid",
    })
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: r"c:\astrid\VENV\Scripts\Python.EXE")
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", lambda _pid: [
        r"C:\Astrid\venv\Scripts\python.exe", "-X", "utf8", "-m", host_bootstrap._HOST_MODULE, "run",
        "--support-root", state["support_root"],
    ])
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: pytest.fail("Windows used POSIX census"))
    monkeypatch.setattr(host_bootstrap, "_ps_command", lambda _pid: pytest.fail("Windows ran ps"))

    assert host_bootstrap._registered_host_status(state) == "ours"


@pytest.mark.parametrize("observed,expected", [
    (None, "gone"),
    ({"birth_id": "windows-creation:9999"}, "reused"),
])
def test_registered_windows_host_distinguishes_gone_and_reused(monkeypatch, observed, expected):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: observed)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: pytest.fail("Windows used POSIX census"))

    state = {"pid": 4321, "process_birth_id": "windows-creation:1234"}
    assert host_bootstrap._registered_host_status(state) == expected


def test_registered_windows_host_fails_closed_when_identity_is_denied(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    def denied(_pid):
        raise PermissionError("access denied")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", denied)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: pytest.fail("Windows used POSIX census"))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="native process identity unavailable"):
        host_bootstrap._registered_host_status({"pid": 4321, "process_birth_id": "windows-creation:1234"})


def test_registered_windows_host_rechecks_identity_after_executable_observation(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    identities = iter((
        {"pid": 4321, "birth_id": "windows-creation:1234"},
        {"pid": 4321, "birth_id": "windows-creation:9999"},
    ))
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: next(identities))
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: r"C:\Astrid\venv\Scripts\python.exe")
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", lambda _pid: [
        r"C:\Astrid\venv\Scripts\python.exe", "-X", "utf8", "-m", host_bootstrap._HOST_MODULE, "run",
        "--support-root", r"C:\Astrid\support",
    ])

    state = {"pid": 4321, "process_birth_id": "windows-creation:1234",
             "support_root": r"C:\Astrid\support", "python_executable": r"C:\Astrid\venv\Scripts\python.exe"}
    assert host_bootstrap._registered_host_status(state) == "reused"


def test_windows_registered_host_command_must_bind_module_and_support_root(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda pid: {
        "pid": pid, "birth_id": "windows-creation:1234",
    })
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: r"C:\Astrid\venv\Scripts\python.exe")
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", lambda _pid: [
        r"C:\Astrid\venv\Scripts\python.exe", "-X", "utf8", "-m", "unrelated.module", "run",
        "--support-root", r"C:\Astrid\other-support",
    ])
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234",
             "support_root": r"C:\Astrid\support", "python_executable": r"C:\Astrid\venv\Scripts\python.exe"}

    assert host_bootstrap._registered_host_status(state) == "foreign"


def test_windows_registered_host_binds_launcher_path_and_captured_kernel_image_separately(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda pid: {
        "pid": pid, "birth_id": "windows-creation:1234",
    })
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: r"C:\Python311\python.exe")
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", lambda _pid: [
        r"C:\Python311\python.exe", "-X", "utf8", "-m", host_bootstrap._HOST_MODULE, "run",
        "--support-root", r"C:\Astrid\support",
    ])
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234",
             "support_root": r"C:\Astrid\support", "python_executable": r"C:\Astrid\venv\Scripts\python.exe",
             "process_image": r"C:\Python311\python.exe"}

    assert host_bootstrap._registered_host_status(state) == "ours"
    assert host_bootstrap._registered_host_status({**state, "process_image": r"C:\Other\python.exe"}) == "foreign"


@pytest.mark.windows_native
def test_legacy_windows_venv_registration_accepts_base_interpreter_image(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    base = tmp_path / "base"
    base.mkdir()
    (base / "python.exe").write_bytes(b"test executable placeholder")
    (venv / "pyvenv.cfg").write_text(f"home = {base}\n", encoding="utf-8")
    selected = scripts / "python.exe"
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda pid: {
        "pid": pid, "birth_id": "windows-creation:1234",
    })
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: str(base / "python.exe"))
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", lambda _pid: [
        str(base / "python.exe"), "-X", "utf8", "-m", host_bootstrap._HOST_MODULE, "run",
        "--support-root", r"C:\Astrid\support",
    ])

    state = {
        "pid": 4321,
        "process_birth_id": "windows-creation:1234",
        "support_root": r"C:\Astrid\support",
        "python_executable": str(selected),
    }
    assert host_bootstrap._windows_venv_base_executable(str(selected)) == str(base / "python.exe")
    assert host_bootstrap._registered_host_status(state) == "ours"


def test_registered_windows_host_fails_closed_when_command_observation_is_denied(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda pid: {
        "pid": pid, "birth_id": "windows-creation:1234",
    })
    monkeypatch.setattr(host_bootstrap.platform, "process_executable", lambda _pid: r"C:\Astrid\venv\Scripts\python.exe")
    def denied(_pid):
        raise OSError("access denied")
    monkeypatch.setattr(host_bootstrap, "_windows_process_argv", denied)
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234",
             "support_root": r"C:\Astrid\support", "python_executable": r"C:\Astrid\venv\Scripts\python.exe"}

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="native process metadata unavailable"):
        host_bootstrap._registered_host_status(state)


def test_windows_live_host_retirement_requires_retained_job(monkeypatch):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="no retained Job custody"):
        host_bootstrap._terminate_old_host({"pid": 4321, "process_birth_id": "windows-creation:1234"})


def test_windows_gone_host_without_retained_job_keeps_registration_markers(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path)}
    markers = [tmp_path / "generic-host.json", tmp_path / "generic-host.ready.json"]
    for marker in markers:
        marker.write_text("{}", encoding="utf-8")

    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="no retained Job custody"):
        host_bootstrap._retire_host_locked(state, tmp_path)
    assert all(marker.exists() for marker in markers)


@pytest.mark.parametrize("observed", [None, {"pid": 4321, "birth_id": "windows-creation:9999"}])
def test_windows_prior_runtime_retirement_drops_markers_without_signalling(monkeypatch, tmp_path, observed):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: observed)
    monkeypatch.setattr(host_bootstrap, "terminate_group", lambda *_a, **_kw: pytest.fail("signalled a Job"))
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_a, **_kw: pytest.fail("signalled a PID"))
    monkeypatch.setattr(host_bootstrap.os, "kill", lambda *_a, **_kw: pytest.fail("signalled a PID"))
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path),
             "runtime_instance_id": "old-runtime", "runtime_service_launch_id": "a" * 32}
    markers = [tmp_path / "generic-host.json", tmp_path / "generic-host.ready.json"]
    for marker in markers:
        marker.write_text("{}", encoding="utf-8")

    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    host_bootstrap._retire_host_locked(state, tmp_path, foreground=True, current_runtime_instance_id="new-runtime")

    assert all(not marker.exists() for marker in markers)


@pytest.mark.parametrize("fault", ["same", "missing_old", "missing_current", "blank_old", "blank_current",
                                  "missing_launch", "bad_launch", "missing_birth", "bad_birth", "missing_pid", "wrong_service"])
def test_windows_prior_runtime_retirement_refuses_ambiguous_identity(monkeypatch, tmp_path, fault):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: None)
    monkeypatch.setattr(host_bootstrap, "terminate_group", lambda *_a, **_kw: pytest.fail("signalled a Job"))
    monkeypatch.setattr(host_bootstrap.os, "kill", lambda *_a, **_kw: pytest.fail("signalled a PID"))
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path),
             "runtime_instance_id": "old-runtime", "runtime_service_launch_id": "a" * 32}
    current = "new-runtime"
    if fault == "same": current = "old-runtime"
    elif fault == "missing_old": del state["runtime_instance_id"]
    elif fault == "missing_current": current = None
    elif fault == "blank_old": state["runtime_instance_id"] = " "
    elif fault == "blank_current": current = " "
    elif fault == "missing_launch": del state["runtime_service_launch_id"]
    elif fault == "bad_launch": state["runtime_service_launch_id"] = "bad"
    elif fault == "missing_birth": del state["process_birth_id"]
    elif fault == "bad_birth": state["process_birth_id"] = "ambiguous"
    elif fault == "missing_pid": del state["pid"]
    elif fault == "wrong_service": monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "other")
    markers = [tmp_path / "generic-host.json", tmp_path / "generic-host.ready.json"]
    for marker in markers:
        marker.write_text("{}", encoding="utf-8")

    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True, current_runtime_instance_id=current)
    assert all(marker.exists() for marker in markers)


@pytest.mark.parametrize("status", ["foreign", "ours", "unknown"])
def test_windows_prior_runtime_retirement_refuses_non_stale_status(monkeypatch, tmp_path, status):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: status)
    monkeypatch.setattr(host_bootstrap, "terminate_group", lambda *_a, **_kw: pytest.fail("signalled a Job"))
    monkeypatch.setattr(host_bootstrap.os, "kill", lambda *_a, **_kw: pytest.fail("signalled a PID"))
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path),
             "runtime_instance_id": "old-runtime", "runtime_service_launch_id": "a" * 32}
    marker = tmp_path / "generic-host.json"
    marker.write_text("{}", encoding="utf-8")
    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True, current_runtime_instance_id="new-runtime")
    assert marker.exists()


def test_windows_prior_runtime_retirement_refuses_ambiguous_native_birth(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: {"pid": 4321})
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path),
             "runtime_instance_id": "old-runtime", "runtime_service_launch_id": "a" * 32}
    marker = tmp_path / "generic-host.json"
    marker.write_text("{}", encoding="utf-8")
    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="identity is ambiguous"):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True, current_runtime_instance_id="new-runtime")
    assert marker.exists()


@pytest.mark.parametrize("discovery,health,expected", [
    ("instance-1", "instance-1", "instance-1"),
    ("instance-1", "other-instance", None),
    (None, "instance-1", None),
    ("instance-1", None, None),
])
def test_foreground_retirement_uses_only_matching_explicit_runtime_identity(
    harness, monkeypatch, discovery, health, expected,
):
    harness.value["runtime_instance_id"] = discovery
    original_client = generic_host.RuntimeProtocolClient

    class Client(original_client):
        def health(self):
            return {**super().health(), "runtime_instance_id": health}

    monkeypatch.setattr(generic_host, "RuntimeProtocolClient", Client)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    seen = []

    def retire(_state, _support, **kwargs):
        seen.append(kwargs)
        raise host_bootstrap.PackHostBootstrapError("stop at retirement")

    monkeypatch.setattr(host_bootstrap, "_retire_host_locked", retire)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="stop at retirement"):
        host_bootstrap.ensure_pack_host(harness.value, reconfigure_action="reconfigure", _foreground=True)
    assert seen == [{"foreground": True, "current_runtime_instance_id": expected}]


def test_windows_supervisor_receipt_proves_only_the_bound_drained_service_job(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "is_owner_only", lambda _path: True)
    monkeypatch.setattr(host_bootstrap.platform, "owner_only", lambda _path: None)
    monkeypatch.setattr(host_bootstrap.platform, "lock_file", lambda _fd: None)
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    support_root = str(tmp_path)
    record = {
        "version": 1, "service_name": "pack-host", "support_root": support_root,
        "receipts": [{"pid": 4321, "process_birth_id": "windows-creation:1234", "job_drained": True}],
    }
    (tmp_path / "pack-host-job-cleanup.json").write_text(json.dumps(record), encoding="utf-8")
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": support_root}

    assert host_bootstrap._runtime_cleanup_receipt_matches(state, foreground=True)
    assert not host_bootstrap._runtime_cleanup_receipt_matches(state, foreground=False)
    assert not host_bootstrap._runtime_cleanup_receipt_matches({**state, "pid": 4322}, foreground=True)
    assert not host_bootstrap._runtime_cleanup_receipt_matches(
        {**state, "process_birth_id": "windows-creation:other"}, foreground=True
    )
    record["receipts"][0]["job_drained"] = False
    (tmp_path / "pack-host-job-cleanup.json").write_text(json.dumps(record), encoding="utf-8")
    assert not host_bootstrap._runtime_cleanup_receipt_matches(state, foreground=True)


def test_windows_supervisor_launch_id_bridges_venv_redirector_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "is_owner_only", lambda _path: True)
    monkeypatch.setattr(host_bootstrap.platform, "owner_only", lambda _path: None)
    monkeypatch.setattr(host_bootstrap.platform, "lock_file", lambda _fd: None)
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    support_root = str(tmp_path)
    launch_id = "a" * 32
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": support_root,
             "runtime_service_launch_id": launch_id}
    (tmp_path / "pack-host-job-cleanup.json").write_text(json.dumps({
        "version": 1, "service_name": "pack-host", "support_root": support_root,
        "receipts": [{"pid": None, "process_birth_id": None,
                      "runtime_service_launch_id": launch_id, "job_drained": True}],
    }), encoding="utf-8")

    assert host_bootstrap._runtime_cleanup_receipt_matches(state, foreground=True)
    assert not host_bootstrap._runtime_cleanup_receipt_matches(
        {**state, "runtime_service_launch_id": "b" * 32}, foreground=True
    )


def test_runtime_service_launch_id_is_scoped_to_foreground_pack_host(monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "c" * 32)
    assert host_bootstrap._runtime_service_launch_id(foreground=True) == "c" * 32
    assert host_bootstrap._runtime_service_launch_id(foreground=False) is None
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "malformed")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="launch identity is malformed"):
        host_bootstrap._runtime_service_launch_id(foreground=True)


def test_windows_foreground_retry_uses_matching_receipt_without_signaling_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "is_owner_only", lambda _path: True)
    monkeypatch.setattr(host_bootstrap.platform, "owner_only", lambda _path: None)
    monkeypatch.setattr(host_bootstrap.platform, "lock_file", lambda _fd: None)
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "reused")
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": str(tmp_path)}
    (tmp_path / "pack-host-job-cleanup.json").write_text(json.dumps({
        "version": 1, "service_name": "pack-host", "support_root": str(tmp_path),
        "receipts": [{"pid": 4321, "process_birth_id": "windows-creation:1234", "job_drained": True}],
    }), encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: pytest.fail("signalled Windows PID"))

    assert host_bootstrap._terminate_old_host(state, foreground=True) is False


def test_windows_retirement_consumes_only_matching_supervisor_receipt(monkeypatch, tmp_path):
    monkeypatch.setattr(host_bootstrap.sys, "platform", "win32")
    monkeypatch.setattr(host_bootstrap.platform, "is_owner_only", lambda _path: True)
    monkeypatch.setattr(host_bootstrap.platform, "owner_only", lambda _path: None)
    monkeypatch.setattr(host_bootstrap.platform, "lock_file", lambda _fd: None)
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    support_root = str(tmp_path)
    state = {"pid": 4321, "process_birth_id": "windows-creation:1234", "support_root": support_root}
    cleanup_path = tmp_path / "pack-host-job-cleanup.json"
    cleanup_path.write_text(json.dumps({
        "version": 1, "service_name": "pack-host", "support_root": support_root,
        "receipts": [
            {"pid": 4321, "process_birth_id": "windows-creation:1234", "job_drained": True},
            {"pid": 4444, "process_birth_id": "windows-creation:other", "job_drained": True},
        ],
    }), encoding="utf-8")
    ready = tmp_path / "generic-host.ready.json"
    registration = tmp_path / "generic-host.json"
    ready.write_text("{}", encoding="utf-8")
    registration.write_text(json.dumps(state), encoding="utf-8")

    host_bootstrap._retire_host_locked(state, tmp_path, foreground=True)

    assert not ready.exists() and not registration.exists()
    assert json.loads(cleanup_path.read_text(encoding="utf-8"))["receipts"] == [
        {"pid": 4444, "process_birth_id": "windows-creation:other", "job_drained": True},
    ]


def test_windows_command_observation_uses_read_only_cim_and_validates_pid(monkeypatch):
    calls = []
    payload = json.dumps({
        "ProcessId": 4321,
        "CommandLine": 'python.exe -m astrid.core.execution.generic_host run --support-root "C:\\Astrid é Data\\runtime"',
    }, ensure_ascii=False).encode("utf-8")
    monkeypatch.setattr(host_bootstrap.subprocess, "run", lambda argv, **kwargs: (
        calls.append((argv, kwargs)) or SimpleNamespace(
            returncode=0,
            stdout=host_bootstrap.base64.b64encode(payload),
        )
    ))
    monkeypatch.setattr(host_bootstrap, "_split_windows_command_line", lambda value: ["parsed", value])

    argv = host_bootstrap._windows_process_argv(4321)

    assert argv[0] == "parsed"
    assert "Astrid é Data" in argv[1]
    assert "Get-CimInstance -ClassName Win32_Process -Filter 'ProcessId = 4321'" in calls[0][0][-1]
    assert "[Console]::OutputEncoding=$utf8" in calls[0][0][-1]
    assert "[Convert]::ToBase64String" in calls[0][0][-1]
    assert calls[0][1]["capture_output"] is True
    assert "encoding" not in calls[0][1]
    assert calls[0][1]["timeout"] == 5.0
    assert calls[0][1]["check"] is False


def test_windows_command_observation_fails_closed_on_output_decode_error(monkeypatch):
    def invalid_output(*_args, **_kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
    monkeypatch.setattr(host_bootstrap.subprocess, "run", invalid_output)

    with pytest.raises(OSError, match="process command observation failed"):
        host_bootstrap._windows_process_argv(4321)


@pytest.mark.windows_native
def test_windows_native_command_line_parser_preserves_spaces_and_quotes():
    command = 'python.exe -m astrid.core.execution.generic_host run --support-root "C:\\Astrid Data\\runtime" --note "hello world"'
    assert host_bootstrap._split_windows_command_line(command) == [
        "python.exe", "-m", "astrid.core.execution.generic_host", "run",
        "--support-root", "C:\\Astrid Data\\runtime", "--note", "hello world",
    ]


@pytest.mark.windows_native
def test_windows_current_venv_image_matches_selected_pack_host_interpreter():
    observed = host_bootstrap.platform.process_executable(os.getpid())
    selected = host_bootstrap._pack_host_python_executable()
    assert host_bootstrap._same_windows_path(observed, selected)


@pytest.mark.windows_native
def test_windows_venv_python_image_is_captured_separately_from_venv_launcher(tmp_path):
    venv = tmp_path / "venv with spaces"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                   check=True, capture_output=True, text=True, timeout=60)
    selected = venv / "Scripts" / "python.exe"
    proc = subprocess.Popen(
        [str(selected), "-c",
         "import json,sys,time; print(json.dumps({'executable':sys.executable,'base':sys._base_executable}),flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        row = json.loads(proc.stdout.readline())
        image = host_bootstrap.platform.process_executable(proc.pid)
        assert host_bootstrap._same_windows_path(row["executable"], str(selected))
        assert (host_bootstrap._same_windows_path(image, row["executable"])
                or host_bootstrap._same_windows_path(image, row["base"]))
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.windows_native
def test_windows_cim_command_observation_returns_current_python_argv():
    argv = host_bootstrap._windows_process_argv(os.getpid())
    observed = host_bootstrap.platform.process_executable(os.getpid())
    assert argv
    assert host_bootstrap._same_windows_path(argv[0], observed)


@pytest.mark.windows_native
def test_windows_registered_host_binds_real_venv_command_and_support_path(tmp_path):
    venv = tmp_path / "venv with spaces"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                   check=True, capture_output=True, text=True, timeout=60)
    python = venv / "Scripts" / "python.exe"
    package = tmp_path / "stub package"
    module = package / "astrid" / "core" / "execution"
    module.mkdir(parents=True)
    for init in (package / "astrid" / "__init__.py", package / "astrid" / "core" / "__init__.py",
                 module / "__init__.py"):
        init.write_text("", encoding="utf-8")
    (module / "generic_host.py").write_text(
        "import json,os,sys,time\n"
        "from pathlib import Path\n"
        "path=Path(sys.argv[sys.argv.index('--metadata-file')+1])\n"
        "path.write_text(json.dumps({'pid':os.getpid(),'executable':sys.executable,'base':sys._base_executable}))\n"
        "time.sleep(60)\n", encoding="utf-8")
    support = tmp_path / "Astrid é data" / "runtime"
    support.mkdir(parents=True)
    metadata = tmp_path / "host metadata.json"
    child_output = tmp_path / "host stdout stderr.log"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package)
    # `python -m` prepends its current directory to sys.path. Run from the
    # temporary stub package so it wins over the checkout's real Astrid
    # package; otherwise this fixture imports the real host and fails on its
    # unrelated service dependencies before it can publish test metadata.
    with child_output.open("wb") as output_file:
        process = subprocess.Popen(
            [str(python), "-X", "utf8", "-m", host_bootstrap._HOST_MODULE, "run",
             "--support-root", str(support), "--metadata-file", str(metadata)],
            cwd=package, env=env, stdin=subprocess.DEVNULL,
            stdout=output_file, stderr=subprocess.STDOUT,
        )
    host_pid = None
    host_identity = None
    try:
        deadline = time.monotonic() + 10
        while not metadata.exists() and time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.02)
        if not metadata.exists():
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            output_tail = child_output.read_bytes()[-4096:].decode("utf-8", errors="replace")
            pytest.fail(
                "temporary Windows venv host did not publish its PID; "
                f"returncode={process.returncode}, output_tail={output_tail!r}"
            )
        row = json.loads(metadata.read_text(encoding="utf-8"))
        host_pid = row["pid"]
        host_identity = host_bootstrap.platform.process_identity(host_pid)
        assert host_identity is not None
        state = {
            "pid": host_pid,
            "process_birth_id": host_identity["birth_id"],
            "process_image": host_bootstrap.platform.process_executable(host_pid),
            "python_executable": str(python),
            "support_root": str(support),
        }
        observed_argv = host_bootstrap._windows_process_argv(host_pid)
        status = host_bootstrap._registered_host_status(state)
        assert status == "ours", (
            f"registered host classified {status!r}; argv={observed_argv!r}; "
            f"expected_executable={str(python)!r}; process_image={state['process_image']!r}; "
            f"support_root={str(support)!r}"
        )
        assert host_bootstrap._registered_host_status({**state, "support_root": str(tmp_path / "other")}) == "foreign"
    finally:
        if host_pid is not None and host_identity is not None:
            try:
                host_bootstrap.platform.signal_process(host_identity, host_bootstrap.platform.KILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)


def test_process_census_catches_declared_failure_without_hiding_programming_errors(monkeypatch):
    def unavailable():
        raise host_bootstrap.CleanupUncertainError("census unavailable")

    monkeypatch.setattr(host_bootstrap, "_process_snapshot", unavailable)
    assert host_bootstrap._host_birth_identity(4321) == ""
    assert host_bootstrap._descendant_snapshot(4321) == {}

    def broken():
        raise RuntimeError("invalid census implementation")

    # Main also tolerates OSError and ValueError from a census; a bug such as this one still surfaces.
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", broken)
    with pytest.raises(RuntimeError, match="invalid census implementation"):
        host_bootstrap._host_birth_identity(4321)
    with pytest.raises(RuntimeError, match="invalid census implementation"):
        host_bootstrap._descendant_snapshot(4321)


@pytest.mark.parametrize("mismatched", [False, True])
def test_foreground_retirement_is_bound_to_locked_support(harness, monkeypatch, tmp_path, mismatched):
    other = tmp_path / "other-support"
    other.mkdir()
    names = ("generic-host.json", "generic-host.ready.json")
    other_bytes = b'{"pid":9999,"runtime_instance_id":"unrelated-owner"}'
    for name in names:
        (other / name).write_bytes(other_bytes)
    state = {
        "pid": 4321, "process_birth_id": "windows-creation:1234",
        "support_root": str(other if mismatched else harness.support),
        "runtime_instance_id": "old-runtime", "runtime_service_launch_id": "a" * 32,
    }
    for name in names:
        (harness.support / name).write_text(json.dumps(state), encoding="utf-8")
    before = {name: (harness.support / name).read_bytes() for name in names}
    monkeypatch.setattr(host_bootstrap, "sys", SimpleNamespace(**{**vars(sys), "platform": "win32"}))
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setattr(host_bootstrap, "_RETAINED_HOSTS", {})
    monkeypatch.setattr(host_bootstrap.platform, "process_identity", lambda _pid: None)
    monkeypatch.setattr(host_bootstrap, "terminate_group", lambda *_a, **_kw: pytest.fail("signalled a Job"))
    monkeypatch.setattr(host_bootstrap.os, "kill", lambda *_a, **_kw: pytest.fail("signalled a PID"))

    class AfterRetirement(Exception):
        pass

    def stop_after_retirement(*_args):
        raise AfterRetirement

    monkeypatch.setattr(host_bootstrap, "_capability_matrix_path", stop_after_retirement)
    if mismatched:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="inconsistent host support"):
            host_bootstrap.ensure_pack_host(harness.value, reconfigure_action="reconfigure", _foreground=True)
        assert {name: (harness.support / name).read_bytes() for name in names} == before
    else:
        with pytest.raises(AfterRetirement):
            host_bootstrap.ensure_pack_host(harness.value, reconfigure_action="reconfigure", _foreground=True)
        assert all(not (harness.support / name).exists() for name in names)
    assert all((other / name).read_bytes() == other_bytes for name in names)


def test_stop_registered_host_refuses_superseded_registration(monkeypatch, tmp_path):
    state = {"pid": 4321, "support_root": str(tmp_path)}
    successor = {"pid": 9876, "support_root": str(tmp_path)}
    registration = tmp_path / "generic-host.json"
    readiness = tmp_path / "generic-host.ready.json"
    registration.write_text(json.dumps(successor), encoding="utf-8")
    readiness.write_bytes(b"successor readiness")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: pytest.fail("inspected stale owner"))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="inconsistent host support"):
        host_bootstrap._stop_registered_host(state)

    assert json.loads(registration.read_text(encoding="utf-8")) == successor
    assert readiness.read_bytes() == b"successor readiness"


def test_runtime_shutdown_retires_the_registered_host_synchronously(harness):
    from astrid.services import prepare_pack_host_shutdown
    h = harness
    process, _ = h.host()
    h.register(process.pid)
    state = h.marker()
    stop = prepare_pack_host_shutdown(support_root=h.support, source_checkout=h.source,
                                     runtime_instance_id=state["runtime_instance_id"])
    stop()
    assert process.poll() is not None
    assert not (h.support / "generic-host.json").exists()
    assert not (h.support / "generic-host.ready.json").exists()


def test_runtime_shutdown_preserves_replacement_registration(harness):
    from astrid.services import prepare_pack_host_shutdown
    h = harness
    process, _ = h.host()
    h.register(process.pid)
    state = h.marker()
    stop = prepare_pack_host_shutdown(support_root=h.support, source_checkout=h.source,
                                     runtime_instance_id=state["runtime_instance_id"])
    replacement = {**state, "runtime_instance_id": "replacement-owner"}
    (h.support / "generic-host.json").write_text(json.dumps(replacement))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="registration changed"):
        stop()
    assert process.poll() is None and h.marker() == replacement


@pytest.mark.parametrize("field,value", [("runtime_instance_id", "foreign-owner"), ("source_checkout", "foreign-source")])
def test_runtime_shutdown_refuses_foreign_owner_before_effects(harness, field, value):
    from astrid.services import prepare_pack_host_shutdown
    h = harness
    process, _ = h.host()
    h.register(process.pid, **{field: value})
    state = h.marker()
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="selected Runtime owner"):
        prepare_pack_host_shutdown(support_root=h.support, source_checkout=h.source,
                                   runtime_instance_id="instance-1")
    assert process.poll() is None and h.marker() == state


def test_runtime_shutdown_preserves_unscoped_absence(harness):
    from astrid.services import prepare_pack_host_shutdown
    h = harness
    process, _ = h.host()
    h.kill_leader(process)
    state = h.marker()
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="process scope is unverified"):
        prepare_pack_host_shutdown(support_root=h.support, source_checkout=h.source,
                                   runtime_instance_id=state["runtime_instance_id"])
    assert h.marker() == state


def _supervise(h) -> None:
    """Mark the registration as this Runtime's supervised foreground host."""
    data = h.marker()
    data["runtime_service_launch_id"] = "a" * 32
    (h.support / "generic-host.json").write_text(json.dumps(data), encoding="utf-8")


def _forbid_retirement(monkeypatch) -> None:
    monkeypatch.setattr(host_bootstrap, "_retire_host_locked",
                        lambda *_a, **_kw: pytest.fail("retired a Runtime-supervised host from an SDK caller"))
    monkeypatch.setattr(host_bootstrap, "_terminate_old_host",
                        lambda *_a, **_kw: pytest.fail("signalled a Runtime-supervised host from an SDK caller"))


def test_supervised_starting_host_attaches_once_its_ready_record_appears(harness, monkeypatch, tmp_path):
    h = harness
    second = tmp_path / "second-source"
    (second / "astrid" / "packs").mkdir(parents=True)
    _materialize_source_closure(second)
    h.value["source_checkout"] = str(second)
    _supervise(h)
    ready_record = (h.support / "generic-host.ready.json").read_bytes()
    (h.support / "generic-host.ready.json").unlink()  # still starting: no ready record yet
    polls = []

    def sleep_until_ready(seconds):
        polls.append(seconds)
        if len(polls) == 2:
            (h.support / "generic-host.ready.json").write_bytes(ready_record)

    monkeypatch.setattr(host_bootstrap.time, "sleep", sleep_until_ready)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    _forbid_retirement(monkeypatch)
    from astrid.core.gateway import dispatch
    monkeypatch.setattr(
        dispatch, "compose_profile_handoff",
        lambda *_args, **_kwargs: pytest.fail("attach must preserve the resident boot manifest"),
    )

    result = host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert result["host_status"] == "ready"
    assert result["host_pid"] == FAKE_PID
    assert len(polls) == 2
    assert h.launches == []


def test_supervised_host_that_never_becomes_ready_is_left_alone(harness, monkeypatch):
    h = harness
    _supervise(h)
    (h.support / "generic-host.ready.json").unlink()
    monkeypatch.setattr(host_bootstrap, "_STARTUP_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(host_bootstrap, "_STARTUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    _forbid_retirement(monkeypatch)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="still starting") as raised:
        host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert "no retained Job custody" not in str(raised.value)
    assert str(FAKE_PID) in str(raised.value)
    assert h.launches == []


def test_supervised_host_that_dies_while_starting_raises_clearly(harness, monkeypatch):
    h = harness
    _supervise(h)
    (h.support / "generic-host.ready.json").unlink()
    statuses = iter(["ours", "gone"])
    monkeypatch.setattr(host_bootstrap, "_STARTUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: next(statuses))
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    _forbid_retirement(monkeypatch)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="stopped during startup") as raised:
        host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert "no retained Job custody" not in str(raised.value)
    assert h.launches == []


def test_stale_supervised_registration_is_left_to_the_normal_path(harness, monkeypatch):
    h = harness
    _supervise(h)
    (h.support / "generic-host.ready.json").unlink()
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap.time, "sleep", lambda _s: pytest.fail("a stale host must not be waited on"))

    host_bootstrap._await_supervised_startup(h.support / "generic-host.json",
                                             h.support / "generic-host.ready.json", lambda: {})


STARTING_ROW = {"name": "pack-host", "state": "starting", "last_exit": None, "restart_count": 0, "reason": None}
RUNNING_ROW = {"name": "pack-host", "state": "running", "last_exit": None, "restart_count": 0, "reason": None}


def _runtime_supervises(monkeypatch, rows, *, typed: bool = False) -> None:
    """Make the Runtime's health report these service rows, as a dict or as the typed Health."""
    base = {"status": "ok", "protocol": "workspace.v1", "schema_digest": "schema-1",
            "runtime_epoch": "epoch-1", "runtime_session_id": "session-1",
            "runtime_instance_id": "instance-1", "identity": None}

    def health(self):
        if typed:
            return SimpleNamespace(**base, services=tuple(SimpleNamespace(**row) for row in rows))
        return {**base, "services": [dict(row) for row in rows]}

    monkeypatch.setattr(generic_host.RuntimeProtocolClient, "health", health)


def test_runtime_supervised_host_registered_late_attaches_once_ready(harness, monkeypatch, tmp_path):
    h = harness
    second = tmp_path / "second-source"
    (second / "astrid" / "packs").mkdir(parents=True)
    _materialize_source_closure(second)
    h.value["source_checkout"] = str(second)
    registration = (h.support / "generic-host.json").read_bytes()
    ready_record = (h.support / "generic-host.ready.json").read_bytes()
    (h.support / "generic-host.json").unlink()  # launch validation still running: no registration yet
    (h.support / "generic-host.ready.json").unlink()
    _runtime_supervises(monkeypatch, [STARTING_ROW], typed=True)
    polls = []

    def host_progress(seconds):
        polls.append(seconds)
        if len(polls) == 1:
            (h.support / "generic-host.json").write_bytes(registration)  # registered, no ready record
        if len(polls) == 3:
            (h.support / "generic-host.ready.json").write_bytes(ready_record)

    monkeypatch.setattr(host_bootstrap.time, "sleep", host_progress)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    _forbid_retirement(monkeypatch)
    from astrid.core.gateway import dispatch
    monkeypatch.setattr(
        dispatch, "compose_profile_handoff",
        lambda *_args, **_kwargs: pytest.fail("attach must preserve the resident boot manifest"),
    )

    result = host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert result["host_status"] == "ready"
    assert result["host_pid"] == FAKE_PID
    assert len(polls) == 3
    assert h.launches == []


def test_runtime_supervised_host_that_never_becomes_ready_is_left_alone(harness, monkeypatch):
    h = harness
    (h.support / "generic-host.ready.json").unlink()
    _runtime_supervises(monkeypatch, [RUNNING_ROW])  # the Runtime owns the host; its registration has no launch id
    monkeypatch.setattr(host_bootstrap, "_STARTUP_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(host_bootstrap, "_STARTUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    _forbid_retirement(monkeypatch)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="still starting") as raised:
        host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert "no retained Job custody" not in str(raised.value)
    assert str(FAKE_PID) in str(raised.value)
    assert h.launches == []


def test_runtime_supervised_host_whose_service_failed_names_the_reason(harness, monkeypatch):
    h = harness
    (h.support / "generic-host.json").unlink()
    (h.support / "generic-host.ready.json").unlink()
    _runtime_supervises(monkeypatch, [{"name": "pack-host", "state": "failed", "last_exit": 1,
                                       "restart_count": 3, "reason": "pack host exited with status 1"}])
    _forbid_retirement(monkeypatch)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="failed") as raised:
        host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert "pack host exited with status 1" in str(raised.value)
    assert h.launches == []


def test_no_supervisor_and_no_registration_keeps_the_launch_path(harness, monkeypatch):
    h = harness
    (h.support / "generic-host.json").unlink()
    (h.support / "generic-host.ready.json").unlink()
    _runtime_supervises(monkeypatch, [])

    result = host_bootstrap.ensure_pack_host(h.value, reconfigure_action="reconfigure", attach_healthy=True)

    assert result["host_status"] == "ready"
    assert len(h.launches) == 1


# --- 38-L10: real owned launches with retained handles -----------------------
#
# The ``harness`` above fakes the launch (FAKE_PID, hand-written markers).  The
# ``owned_harness`` below keeps the real product launch: ``popen_owned_group``
# starts a small stub host in its own session, the stub publishes its own ready
# record, busy counts and environment, and the product retains the real handle.
# No test below calls ``register()`` or writes a marker by hand.

OWNED_STUB = r"""
import json, os, sys, time
from pathlib import Path

sys.path.insert(0, os.environ["ASTRID_STUB_REPO"])
from astrid.core.execution.process_group import process_birth_identity

BUSY_NAME = "generic-host.busy.json"


def arg(name):
    return sys.argv[sys.argv.index(name) + 1]


def busy(support, delta):
    path = support / BUSY_NAME
    prior = 0
    try:
        prior = json.loads(path.read_text(encoding="utf-8")).get("active", 0)
    except (OSError, ValueError):
        pass
    record = {"pid": os.getpid(), "active": max(0, prior + delta)}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(record), encoding="utf-8")
    os.replace(temporary, path)


support = Path(arg("--support-root"))
ready = Path(arg("--ready-file"))
pid = os.getpid()
birth = process_birth_identity(pid)
record = {
    "status": "ready",
    "pid": pid,
    "process_birth_id": birth,
    "python_executable": arg("--stub-python-executable"),
    "endpoint": arg("--runtime-endpoint"),
    "executor_id": arg("--executor-id"),
    "ready_file": arg("--ready-file"),
    "credential_file": arg("--credential-file"),
    "support_root": arg("--support-root"),
    "source_checkout": arg("--source-checkout"),
    "source_checkout_digest": arg("--source-checkout-digest"),
    "source_closure_digest": arg("--source-closure-digest"),
    "source_inventory_identity": arg("--source-inventory-identity"),
    "boot_manifest_path": arg("--boot-manifest-path"),
    "boot_manifest_hash": arg("--boot-manifest-hash"),
    "runtime_instance_id": arg("--runtime-instance-id"),
    "runtime_epoch": arg("--stub-runtime-epoch"),
    "schema_digest": arg("--stub-schema-digest"),
    "source_epoch": arg("--stub-source-epoch"),
    "registration": json.loads(arg("--stub-registration")),
    "ready_capabilities": [],
}
temporary = ready.with_name(ready.name + ".tmp")
temporary.write_text(json.dumps(record), encoding="utf-8")
os.chmod(temporary, 0o600)
os.replace(temporary, ready)
env_path = support / "stub-env.json"
env_path.write_text(json.dumps(dict(os.environ)), encoding="utf-8")
for line in sys.stdin:
    line = line.strip()
    if line == "env":
        env_path.write_text(json.dumps(dict(os.environ)), encoding="utf-8")
    elif line.startswith("busy "):
        busy(support, int(line.split()[1]))
    elif line.startswith("child"):
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(300)"])
        (support / "stub-child.pid").write_text(str(child.pid), encoding="utf-8")
    elif line == "exit":
        break
while True:
    time.sleep(60)
"""


class OwnedHarness(Harness):
    """A Harness whose pack-host launches are real, owned and retained.

    ``launches`` holds the real Popen handles in launch order.  The product
    retains the same handles, so a later retirement in this process can settle
    the host's tree through its retained custody.
    """

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.launches: list[subprocess.Popen] = []
        self.launch_records: list[dict] = []
        self.handles: list[subprocess.Popen] = []

    def _popen(self, argv, **kwargs):
        stub_argv = [
            argv[0], "-X", "utf8", "-c", OWNED_STUB, "-m", "astrid.core.execution.generic_host",
            *argv[argv.index("-m") + 2:],
            "--stub-python-executable", argv[0],
            "--stub-runtime-epoch", str(self.value["runtime_epoch"]),
            "--stub-schema-digest", str(self.value["schema_digest"]),
            "--stub-source-epoch", "source-epoch-1",
            "--stub-registration", json.dumps({
                "source_epoch": "source-epoch-1",
                "source_digest": "source-digest-1",
                "dependency_digest": "dependency-digest-1",
            }),
        ]
        env = dict(kwargs["env"])
        env["ASTRID_STUB_REPO"] = str(Path(__file__).resolve().parents[2])
        self.launch_records.append({"argv": list(argv), "env": env})
        process = process_group.popen_owned_group(
            stub_argv, **{**kwargs, "env": env, "stdin": subprocess.PIPE})
        # Record the leader's birth so cleanup can tell this launch's group from
        # a process group whose id was recycled after the leader was reaped.
        process._astrid_test_leader_birth = process_group.process_birth_identity(process.pid)
        self.launches.append(process)
        self.handles.append(process)
        self.procs.append(process)
        return process

    def command(self, process: subprocess.Popen, line: str) -> None:
        process.stdin.write((line + "\n").encode("utf-8"))
        process.stdin.flush()

    def set_busy(self, process: subprocess.Popen, delta: int) -> None:
        self.command(process, f"busy {delta:+d}")
        time.sleep(0.05)

    def child(self, process: subprocess.Popen) -> int:
        """Start one same-group helper and wait until custody has admitted it."""
        self.command(process, "child")
        path = self.support / "stub-child.pid"
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert path.exists(), "the stub host did not publish its child"
        pid = int(path.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 10
        while pid not in getattr(process, "_astrid_tree_members", {}) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid in getattr(process, "_astrid_tree_members", {}), "custody did not admit the child"
        return pid

    def env_dump(self) -> dict:
        return json.loads((self.support / "stub-env.json").read_text(encoding="utf-8"))

    @staticmethod
    def _pgid_recycled(process) -> bool:
        """Whether another incarnation now leads the recorded process group.

        A pgid can be recycled only through a live process whose pid is that
        pgid (a group leader).  An absent or differently-grouped pid leaves the
        pgid to this launch's own orphans, which are still safe to signal.
        """
        recorded = getattr(process, "_astrid_test_leader_birth", None)
        try:
            if os.getpgid(process.pid) != process.pid:
                return False
            observed = process_group.process_birth_identity(process.pid)
        except OSError:
            return False
        return recorded is not None and observed != recorded

    def cleanup_owned(self) -> None:
        for process in self.handles:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except OSError:
                pass
            # A group outlives its leader: an orphaned member keeps the pgid
            # alive after the leader is gone, so signal the group unless the
            # pgid has been recycled to another incarnation.
            if not self._pgid_recycled(process):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                process.wait(timeout=5)
            except Exception:
                pass
        for key, process in list(host_bootstrap._RETAINED_HOSTS.items()):
            if getattr(process, "_astrid_host_support_root", None) == str(self.support):
                host_bootstrap._RETAINED_HOSTS.pop(key, None)


@pytest.fixture
def owned_harness(tmp_path, monkeypatch):
    h = OwnedHarness(tmp_path, monkeypatch)
    try:
        h.ensure()
        h.first = h.handles[0]
        h.launches.clear()
        yield h
    finally:
        h.cleanup_owned()


def _stale_owned_source(harness) -> None:
    (harness.source / "astrid" / "core" / "execution" / "generic_host.py").write_text(
        "# source changed to require a host replacement\n", encoding="utf-8")


@pytest.mark.posix_native  # POSIX-only process-group API
@pytest.mark.complete_census  # the final tree-absence census must be complete
def test_owned_dead_leader_with_surviving_member_is_killed_then_dropped(owned_harness):
    harness = owned_harness
    proc = harness.first
    member = harness.child(proc)
    proc.send_signal(signal.SIGKILL)
    # Leave the leader unreaped: its zombie is the census's exited-incarnation
    # witness, so a partial sandbox census still proves the host is gone.
    assert _gone(proc.pid, 5), "the leader must be dead before recovery"
    assert not _gone(member, 0.2), "the orphan must be alive before recovery"
    harness.ensure()
    assert _gone(member), "orphan in the dead host's group must be killed"
    assert len(harness.launches) == 1 and harness.marker()["pid"] == harness.launches[-1].pid


def test_owned_live_host_with_stale_source_is_retired_by_registration_when_idle(owned_harness):
    harness = owned_harness
    proc = harness.first
    _stale_owned_source(harness)
    harness.ensure()
    assert proc.wait(timeout=10) is not None
    assert len(harness.launches) == 1 and harness.marker()["pid"] == harness.launches[-1].pid


def test_owned_launch_retains_its_posix_handle_keyed_by_birth_and_support_root(owned_harness):
    """M1: the ordinary POSIX launch itself retains its handle; no census is consulted.

    Dropping the retention line in ensure_pack_host leaves this process with no
    custody for the host it just launched, so a later retirement could only fall
    back to the numeric pid.  The marker's pid and birth must be the key of the
    real Popen handle, bound to this support root.
    """
    harness = owned_harness
    marker = harness.marker()
    pid, birth = marker["pid"], marker["process_birth_id"]
    handle = host_bootstrap._matching_retained_host(pid, birth, str(harness.support))
    assert handle is harness.first
    assert host_bootstrap._RETAINED_HOSTS[(pid, birth)] is harness.first
    assert host_bootstrap._matching_retained_host(pid, birth, str(harness.support / "other")) is None
    assert host_bootstrap._matching_retained_host(pid, birth + "x", str(harness.support)) is None


def test_owned_spawn_env_excludes_job_lease(owned_harness, monkeypatch):
    harness = owned_harness
    monkeypatch.setenv("OTTO_HEAVY_LEASE", "lease-123")
    monkeypatch.setenv("KEEP_ME", "1")
    _stale_owned_source(harness)
    harness.ensure()
    env = harness.env_dump()
    assert "OTTO_HEAVY_LEASE" not in env and env["KEEP_ME"] == "1"


def test_owned_host_helper_in_its_own_group_is_not_work(owned_harness):
    harness = owned_harness
    proc = harness.first
    harness.child(proc)
    (harness.support / "generic-host.busy.json").unlink(missing_ok=True)
    _stale_owned_source(harness)
    harness.ensure()
    assert proc.wait(timeout=10) is not None and len(harness.launches) == 1


def test_owned_published_busy_record_decides(owned_harness):
    harness = owned_harness
    proc = harness.first
    _stale_owned_source(harness)
    harness.set_busy(proc, +1)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="busy"):
        harness.ensure()
    assert proc.poll() is None
    harness.set_busy(proc, -1)
    harness.ensure()
    assert proc.wait(timeout=10) is not None and len(harness.launches) == 1


def test_owned_runtime_shutdown_retires_the_registered_host_synchronously(owned_harness):
    from astrid.services import prepare_pack_host_shutdown

    harness = owned_harness
    process = harness.first
    state = harness.marker()
    stop = prepare_pack_host_shutdown(support_root=harness.support, source_checkout=harness.source,
                                     runtime_instance_id=state["runtime_instance_id"])
    stop()
    assert process.poll() is not None
    assert not (harness.support / "generic-host.json").exists()
    assert not (harness.support / "generic-host.ready.json").exists()


@pytest.mark.posix_native  # POSIX-only process-group API
def test_owned_stop_group_signals_anchored_group_and_refuses_a_reused_leader_census_seam(
        owned_process_groups, tmp_path, monkeypatch):
    """The reused-leader half is a pure census seam, not a real pid reuse.

    The first half launches a real owned group and proves the anchored signal.
    The second half patches the census to a complete snapshot whose leader row
    carries another birth, so the refusal is reached deterministically without
    waiting for a real pid to be recycled.
    """
    from astrid.core.execution.process_group import process_birth_identity

    child_pid_file = tmp_path / "child.pid"
    code = ("import subprocess,sys,time;"
            "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)']);"
            "open(sys.argv[1],'w').write(str(child.pid));time.sleep(300)")
    proc = process_group.popen_owned_group(
        [sys.executable, "-c", code, str(child_pid_file)], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, detached=True, close_fds=True)
    owned_process_groups.record(proc)
    birth = process_birth_identity(proc.pid)
    host_bootstrap._RETAINED_HOSTS[(proc.pid, birth)] = proc
    proc._astrid_host_support_root = str(tmp_path)
    try:
        deadline = time.monotonic() + 15
        while not child_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        member = int(child_pid_file.read_text())
        assert os.getpgid(member) == proc.pid, "the helper must share the leader's group"
        assert proc.poll() is None
        host_bootstrap._stop_group(proc.pid, grace=2.0, leader_birth=birth)
        proc.wait(timeout=10)
        assert _gone(member), "the anchored group's member must be killed"

        # The wrong-birth refusal is a census-complete seam: this sandbox's
        # partial census would otherwise refuse "census incomplete" before the
        # leader row is read.  The held handle is keyed to the real birth, so it
        # is not borrowed for the wrong one.
        start_ticks, _, birth_scope = birth.partition(";")
        wrong_birth = f"proc-start-ticks:{int(start_ticks.split(':')[1]) + 1};{birth_scope}"
        assert host_bootstrap._matching_retained_host(proc.pid, wrong_birth) is None
        census = {proc.pid: SimpleNamespace(pid=proc.pid, pgid=proc.pid, birth=birth)}
        signalled = []
        monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: census)
        monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: False)
        monkeypatch.setattr(host_bootstrap, "signal_observed_group",
                            lambda *args, **kwargs: signalled.append((args, kwargs)))
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="reused"):
            host_bootstrap._stop_group(proc.pid, leader_birth=wrong_birth)
        assert signalled == []
    finally:
        host_bootstrap._RETAINED_HOSTS.pop((proc.pid, birth), None)
        if proc.poll() is None:
            proc.kill()
        proc.wait()


# The launcher runs in a child process so that its retained handle dies with it;
# the host must keep running because the launch is detached.
OWNED_LAUNCHER = r"""
import json, sys
from pathlib import Path
import pytest
sys.path.insert(0, sys.argv[1])
from tests.sdk.test_host_recovery import OwnedHarness

root = Path(sys.argv[2])
monkeypatch = pytest.MonkeyPatch()
harness = OwnedHarness(root, monkeypatch)
harness.ensure()
print(json.dumps({"pid": harness.launches[-1].pid,
                  "birth": harness.marker()["process_birth_id"],
                  "support": str(harness.support)}))
monkeypatch.undo()
"""


def _launch_detached_host(tmp_path: Path) -> dict:
    root = tmp_path / "launcher"
    root.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", OWNED_LAUNCHER, str(Path(__file__).resolve().parents[2]), str(root)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_launcher_exit_leaves_host_running(tmp_path):
    launched = _launch_detached_host(tmp_path)
    support = Path(launched["support"])
    try:
        marker = json.loads((support / "generic-host.json").read_text(encoding="utf-8"))
        ready = json.loads((support / "generic-host.ready.json").read_text(encoding="utf-8"))
        assert marker["pid"] == launched["pid"]
        assert marker["process_birth_id"] == launched["birth"]
        assert ready["pid"] == launched["pid"] and ready["process_birth_id"] == launched["birth"]
        assert host_bootstrap._host_pid_alive(launched["pid"])
    finally:
        if host_bootstrap._host_pid_alive(launched["pid"]):
            try:
                os.killpg(launched["pid"], signal.SIGKILL)
            except OSError:
                pass
        assert _gone(launched["pid"], 10)


@pytest.mark.darwin_native
def test_later_ordinary_down_from_separate_process(tmp_path):
    """A later process holds no retained handle; without the L12 request channel down must refuse.

    The success branch (host exit plus fresh, complete, independent coverage)
    is not implemented: it needs the 38-L11/L12 internal request channel.
    """
    launched = _launch_detached_host(tmp_path)
    support = Path(launched["support"])
    state = json.loads((support / "generic-host.json").read_text(encoding="utf-8"))
    code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from astrid.services import prepare_pack_host_shutdown
stop = prepare_pack_host_shutdown(
    support_root=Path({str(support)!r}),
    source_checkout=Path({state["source_checkout"]!r}),
    runtime_instance_id={state["runtime_instance_id"]!r})
try:
    stop()
except Exception as error:
    print(type(error).__name__)
    raise
print("SUCCESS")
"""
    try:
        result = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        assert "SUCCESS" not in result.stdout, "a later process signalled a launcher-exited host"
        assert "PackHostBootstrapError" in result.stdout
    finally:
        if host_bootstrap._host_pid_alive(launched["pid"]):
            try:
                os.killpg(launched["pid"], signal.SIGKILL)
            except OSError:
                pass
        assert _gone(launched["pid"], 10)
