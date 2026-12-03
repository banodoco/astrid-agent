from __future__ import annotations

import json
import sys
from pathlib import Path

import jsonschema
import pytest

from astrid.services import service_declaration


def test_declaration_matches_runtime_contract_with_space_containing_paths(tmp_path, monkeypatch):
    source = tmp_path / "agent checkout"
    root = tmp_path / "workspace data"
    python = str(tmp_path / "python environment" / "python")
    bun = str(tmp_path / "Bun tools" / "bun")
    program = str(tmp_path / "custom Astrid program")
    monkeypatch.setenv("ASTRID_INSTALL_PROGRAM_ROOT", program)
    monkeypatch.setenv("ASTRID_INSTALL_UV", str(tmp_path / "bootstrap/uv"))
    declaration = service_declaration(source_checkout=source, data_root=root, python=python, bun=bun)
    schema = json.loads((Path(__file__).parent / "fixtures" / "services.schema.json").read_text())
    jsonschema.validate(declaration, schema)
    host, chat = declaration["services"]
    assert host["env"]["ASTRID_INSTALL_PROGRAM_ROOT"] == program
    assert host["env"]["ASTRID_INSTALL_UV"] == str(tmp_path / "bootstrap/uv")
    assert chat["env"]["ASTRID_INSTALL_PROGRAM_ROOT"] == program
    assert host["argv"][0] == python
    assert host["argv"][host["argv"].index("--source-checkout") + 1] == str(source)
    assert host["argv"][host["argv"].index("--support-root") + 1] == str(root / "runtime")
    assert chat["argv"] == [bun, str(Path(__file__).parents[1] / "astrid/chat/service.mjs")]
    assert chat["env"]["ASTRID_WORKSPACE_DISCOVERY"] == str(root / "runtime/discovery.json")
    assert host["argv"][1:4] == ["-X", "utf8", "-m"]
    assert chat["env"]["ASTRID_SUPPORT_ROOT"] == str(root)
    assert chat["env"]["ASTRID_ACP_CWD"] == str(root / "chat")
    assert chat["env"]["ASTRID_ACP_LOCAL_MEDIA_ONLY"] == "1"
    assert chat["env"]["ASTRID_SERVICE_PYTHON"] == python
    expected_command = str(Path(python).with_name("astrid.exe")) if sys.platform == "win32" else "astrid"
    assert chat["env"]["ASTRID_ACP_COMMAND"] == expected_command
    assert {row["restart"] for row in declaration["services"]} == {"always"}


def test_declaration_requires_absolute_interpreters_and_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("astrid.services.shutil.which", lambda _: None)
    with pytest.raises(ValueError, match="Bun 1.3.14"):
        service_declaration(source_checkout=tmp_path, data_root=tmp_path)
    with pytest.raises(ValueError, match="must be absolute"):
        service_declaration(source_checkout=Path("relative"), data_root=tmp_path)
    with pytest.raises(ValueError, match="interpreters must be absolute"):
        service_declaration(source_checkout=tmp_path, data_root=tmp_path, bun="bun")


def test_declaration_retains_the_existing_chat_store_and_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRID_ACP_CWD", str(tmp_path / "previous app cwd"))
    monkeypatch.setenv("ASTRID_ACP_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("ASTRID_ACP_PROFILE", "existing-profile")
    monkeypatch.setenv("ASTRID_ACP_COMMAND", str(tmp_path / "installed astrid"))
    declaration = service_declaration(source_checkout=tmp_path, data_root=tmp_path,
        python=str(tmp_path / "python"), bun=str(tmp_path / "bun"))
    chat = declaration["services"][1]["env"]
    assert chat["ASTRID_ACP_CWD"] == str(tmp_path / "previous app cwd")
    assert chat["ASTRID_ACP_SESSION_DIR"] == str(tmp_path / "sessions")
    assert chat["ASTRID_ACP_PROFILE"] == "existing-profile"
    assert chat["ASTRID_ACP_COMMAND"] == str(tmp_path / "installed astrid")
    assert "ASTRID_ACP_BRIDGE_TOKEN" not in chat


def test_declaration_binds_installed_product_to_pinned_nonwheel_resources(tmp_path, monkeypatch):
    values = {
        "ASTRID_HOST_EXECUTION_PROFILE": "installed",
        "ASTRID_SOURCE_PROVENANCE_ROOT": str(tmp_path / "a"),
        "ASTRID_REMOTION_PROJECT_DIR": str(tmp_path / "a/remotion"),
        "ASTRID_TIMELINE_SCHEMA_PYTHONPATH": str(tmp_path / "py/Lib/site-packages/astrid/core/timeline/schema/timeline-config.schema.json"),
        "ASTRID_CAPABILITY_MATRIX_PATH": str(tmp_path / "a/config/astrid-beta-capabilities.json"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    declaration = service_declaration(
        source_checkout=tmp_path / "py/Lib/site-packages", data_root=tmp_path / "data",
        python=str(tmp_path / "py/Scripts/python.exe"), bun=str(tmp_path / "bun.exe"),
    )
    host, chat = declaration["services"]
    assert host["argv"][host["argv"].index("--source-checkout") + 1] == str(tmp_path / "py/Lib/site-packages")
    assert all(host["env"][key] == value for key, value in values.items())
    assert not any(key in chat["env"] for key in values)


def test_windows_chat_binds_to_selected_launcher_and_preserves_override(tmp_path, monkeypatch):
    monkeypatch.setattr("astrid.services.sys.platform", "win32")
    monkeypatch.delenv("ASTRID_ACP_COMMAND", raising=False)
    python = tmp_path / "selected version" / "py" / "Scripts" / "python.exe"
    monkeypatch.setenv("PATH", str(tmp_path / "old version" / "Scripts"))
    options = dict(source_checkout=tmp_path, data_root=tmp_path,
                   python=str(python), bun=str(tmp_path / "bun.exe"))
    chat = service_declaration(**options)["services"][1]["env"]
    assert chat["ASTRID_ACP_COMMAND"] == str(python.with_name("astrid.exe"))
    override = str(tmp_path / "custom agent" / "astrid.cmd")
    monkeypatch.setenv("ASTRID_ACP_COMMAND", override)
    assert service_declaration(**options)["services"][1]["env"]["ASTRID_ACP_COMMAND"] == override


def test_unmanaged_host_shutdown_retires_with_the_locked_support_root(tmp_path, monkeypatch):
    from astrid.sdk import host_bootstrap as hosts
    from astrid.services import prepare_pack_host_shutdown

    support = (tmp_path / "support").resolve()
    support.mkdir()
    source = (tmp_path / "source").resolve()
    source.mkdir()
    from runtime_protocol import platform

    state = {"pid": 4242, "runtime_instance_id": "rt-1", "support_root": str(support), "source_checkout": str(source)}
    (support / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    calls: dict[str, object] = {}
    # Alive until the old host is terminated, then gone.
    monkeypatch.setattr(platform, "process_identity",
                        lambda _pid: None if "terminated" in calls else {"pid": 4242, "birth_id": "b1"})
    monkeypatch.setattr(platform, "process_birth_matches", lambda *_a: True)
    monkeypatch.setattr(hosts, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(hosts, "_terminate_old_host", lambda value, **_kw: calls.setdefault("terminated", value))
    monkeypatch.setattr(hosts, "_retire_host_locked", lambda value, root, **_kw: calls.update(retired=(value, root)))

    stop = prepare_pack_host_shutdown(support_root=support, source_checkout=source, runtime_instance_id="rt-1")
    stop()

    assert calls["terminated"] == state
    assert calls["retired"] == (state, support)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux transaction pidfd")
@pytest.mark.parametrize("case", ["complete", "preflight-refused", "fence-refused", "replaced",
                                  "closed-before-stop", "gone", "survivor", "uncertain", "reused",
                                  "exit-race", "fresh-gone", "changed-command", "auth-error", "second-survivor", "second-uncertain", "gone-then-reused", "stop-refused", "managed", "legacy"])
def test_shutdown_transaction_scope(tmp_path, monkeypatch, case):
    from runtime_protocol import linux_process_binding, platform

    from astrid import services
    from astrid.sdk import host_bootstrap as hosts

    state = {"pid": 42, "process_birth_id": "b", "process_birth_clock": {"original": True},
             "runtime_instance_id": "rt", "support_root": str(tmp_path), "source_checkout": str(tmp_path)}
    if case == "managed":
        state["runtime_service_launch_id"] = "service-owned"
    marker = tmp_path / "generic-host.json"
    marker.write_text(json.dumps(state))
    events = []
    gone_cases = {"gone", "closed-before-stop", "survivor", "uncertain", "second-survivor", "second-uncertain", "gone-then-reused"}
    ready = tmp_path / "generic-host.ready.json"
    ready.write_text(json.dumps(dict(state, status="ready")))
    class Root:
        birth_id = "b"
        def __enter__(self):
            events.append("open")
            return self
        def __exit__(self, *_):
            events.append("close")
        def exited(self):
            return case != "closed-before-stop"
        def verify(self, *, process_group, session_id):
            assert process_group == session_id == 42
            assert events[-1] != "close"
            events.append("verify")
            if "fence" in events:
                if case == "exit-race":
                    events.append("exit-race")
                    raise linux_process_binding.LinuxTransactionRootExited("confirmed exit")
                if case == "auth-error":
                    raise linux_process_binding.LinuxBindingError("identity differs")
    root = Root()
    monkeypatch.setattr(linux_process_binding.TransactionBoundRoot, "open_before_authentication",
                        lambda *_args, **_kwargs: root)
    def authenticate(*_):
        events.append("status")
        if case == "preflight-refused":
            return "foreign"
        if "fence" in events:
            if events[events.index("fence"):].count("status") >= 2:
                if case == "changed-command":
                    return "foreign"
                if case == "fresh-gone":
                    return "gone"
            if case == "reused" or (case == "gone-then-reused" and "empty" in events):
                return "reused"
            if case in gone_cases or "exit-race" in events:
                return "gone"
        return "ours"
    def identity(*_):
        if "term" in events or (case in gone_cases | {"managed", "exit-race", "fresh-gone"} and "fence" in events):
            return None
        return dict(pid=42, birth_id="b")
    monkeypatch.setattr(hosts, "_registered_host_status", authenticate)
    monkeypatch.setattr(platform, "process_identity", identity)
    monkeypatch.setattr(platform, "process_birth_matches", lambda a,b: a == b)
    from astrid.core.execution import process_group
    monkeypatch.setattr(process_group, "linux_birth_scope", lambda b: ("10", "boot", "1"))
    stop_original = hosts._stop_group
    retire_original = hosts._retire_host_locked
    def stop_group(pid, **options):
        if options.get("no_signal"):
            assert options.get("bound_root") is None
            return stop_original(pid, **options)
        assert pid == state["pid"] and options["checked_members"] and options["checked_signal"]
        if case == "legacy":
            assert options.get("bound_root") is None
        else:
            assert options["bound_root"] is root and options["bound_term_only"]
            assert events[-1] == "verify"
        events.append("term")
        if case == "stop-refused":
            raise hosts.PackHostBootstrapError("stop refused")
    def survivors(pid, **fields):
        assert pid == 42
        # The original status-gone path uses its existing ordinary census.
        assert fields == dict(leader_birth="b", leader_clocks={(42, "b"): {"original": True}})
        if case == "uncertain" or (case == "second-uncertain" and "empty" in events):
            raise hosts.PackHostBootstrapError("census incomplete")
        present = case == "survivor" or (case == "second-survivor" and "empty" in events)
        events.append("empty")
        return [100] if present else []
    def retire(record, support, **opts):
        if opts.get("no_signal"):
            return retire_original(record, support, **opts)
        events.append("retire")
    monkeypatch.setattr(hosts, "_group_survivors", survivors)
    monkeypatch.setattr(hosts, "signal_observed_group", lambda *a, **kw: pytest.fail("unauthorized signal"))
    monkeypatch.setattr(hosts, "_stop_group", stop_group)
    monkeypatch.setattr(hosts, "_retire_host_locked", retire)
    selection = dict(support_root=tmp_path, source_checkout=tmp_path, runtime_instance_id="rt")
    if case == "legacy":
        services.prepare_pack_host_shutdown(**selection)()
    else:
        def run():
            with services.prepared_pack_host_shutdown(**selection) as stop:
                events.append("fence")
                if case == "fence-refused":
                    raise hosts.PackHostBootstrapError("fence refused")
                if case == "replaced":
                    marker.write_text(json.dumps(dict(state, pid=43)))
                stop()
        if case in ("complete", "managed", "gone", "exit-race", "fresh-gone"):
            run()
        else:
            failure = linux_process_binding.LinuxBindingError if case == "auth-error" else hosts.PackHostBootstrapError
            with pytest.raises(failure):
                run()
    if case not in ("legacy", "managed"):
        assert events[0] == "open" and events[-1] == "close" and events.count("close") == 1
    else:
        assert "open" not in events
    assert ("retire" in events) == (case in ("complete", "legacy"))
    assert ("term" in events) == (case in ("complete", "legacy", "stop-refused"))

    if case in gone_cases | {"reused", "exit-race", "auth-error", "fresh-gone", "changed-command"}:
        assert marker.exists() is (case not in ("gone", "exit-race", "fresh-gone"))
        assert ready.exists() is (case not in ("gone", "exit-race", "fresh-gone"))
    if case in ("gone", "exit-race", "fresh-gone"):
        assert events.count("empty") == 2
    if case == "auth-error":
        assert "empty" not in events
