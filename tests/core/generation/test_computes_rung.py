"""94-F: all seven rungs through the real public SDK, CLI and E classifier."""
import copy
import json
import os
import subprocess
import sys
from dataclasses import replace
from types import ModuleType

import pytest

from astrid.core.generation import cli, gpu_environment as gpu, preflight, settings, target_launch, targets
from astrid.sdk.generation import GenerationFacade, GenerationInputError
from tests.core.generation.environment_states import snapshot
from tests.core.generation.test_desktop_rungs import installation_for
from tests.core.generation.test_generate_targets_desktop import scenario, URL, OTHER
from tests.core.generation.test_gpu_compute_probe import report, OTHER as SECOND_GPU, failed
from tests.core.generation.test_gpu_compute_probe import r11_import_environment


OPS = ["matmul_fp32", "matmul_fp16"]


def r112_live_torch_references(monkeypatch, torch):
    """CPU fixture for the already-loaded references of a selected process."""
    monkeypatch.setitem(sys.modules, "torch", torch)
    for name in ("comfy.model_management", "comfy.utils"):
        module = ModuleType(name)
        module.torch = torch
        monkeypatch.setitem(sys.modules, name, module)


def _compute(facade=None, **kwargs):
    return (facade or GenerationFacade()).targets(
        through="computes", compute_device="cuda:1", required_operations=OPS, **kwargs)


@pytest.fixture
def selected(monkeypatch, tmp_path, scenario):
    state, _ = scenario
    state["installations"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: "linux")
    root = tmp_path / "selected"
    root.mkdir()
    python = root / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"selected python fixture")
    python.chmod(0o755)
    app = root / "main.py"
    app.write_bytes(b"selected app")
    argv = (str(python), "-I", str(app), "--port", "8000")
    targets.save_target(targets.TargetRecord(
        layout="git", endpoint=URL, root=str(root), python=str(python),
        facts={"launch_app": str(app), "launch_argv": list(argv)}))
    process = target_launch.ProcessObservation(
        os.getpid(), "boot:1", argv, str(root.resolve()), str(python.resolve()))
    torch = ModuleType("torch")
    r112_live_torch_references(monkeypatch, torch)
    state = {"listener": process, "changes": {}, "runs": [], "device": 1,
             "change_after_probe": False, "after_probe": lambda: None,
             "environment": b"CUDA_VISIBLE_DEVICES=2,3\0CUDA_DEVICE_ORDER=PCI_BUS_ID\0"}

    class Observer:
        def listeners(self, endpoint, *, deadline):
            assert endpoint == URL
            return (state["listener"],)

        def process(self, pid, *, deadline):
            assert pid == state["listener"].pid
            return state["listener"]

        def _read(self, path, limit):
            assert str(path) == f"/proc/{state['listener'].pid}/environ"
            return state["environment"]

    monkeypatch.setattr(target_launch, "ProcLaunchObserver", Observer)
    monkeypatch.setattr(preflight, "_comfy_get_json", lambda url, path:
                        {"system": {"comfyui_version": "0.3"},
                         "devices": [{"type": "cuda", "index": state["device"]}]}
                        if path == "/system_stats" else {"ExampleNode": {}})
    def probe(executable, *, device, backend, required_operations, environ, cwd, torch_module):
        assert executable == str(python) and device == "cuda:1" and backend == "cuda"
        assert cwd == str(root)
        assert torch_module is torch
        assert list(required_operations) == OPS
        assert environ["CUDA_VISIBLE_DEVICES"] == "2,3"
        assert environ["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"

        def run(*args, **kwargs):
            state["runs"].append((args, kwargs))
            raw = report(required=OPS, **{
                "interpreter": str(python), "device": device, "devices": [SECOND_GPU],
                "cuda_visible_devices": environ["CUDA_VISIBLE_DEVICES"],
                "cuda_device_order": environ["CUDA_DEVICE_ORDER"], **state["changes"]})
            if state["change_after_probe"]:
                state["listener"] = replace(process, birth_id="boot:2")
            state["after_probe"]()
            return subprocess.CompletedProcess([], 0, json.dumps(raw), "")

        # The native/module boundary and numeric execution are controlled here,
        # as in the original fixture. Keep the real E receipt classifier. The
        # real live-process numerical path has a separate CPU/procfs control.
        completed = run([executable], env=environ, cwd=cwd)
        evidence = gpu.classify_compute(
            json.loads(completed.stdout), python=executable, device=device, backend=backend,
            required_operations=required_operations, environ=environ)
        evidence.update(execution_kind="selected_process", execution_pid=process.pid)
        return evidence

    monkeypatch.setattr(gpu, "probe_compute", probe)
    return state


def test_pass_selected_numeric_probe_and_cli(selected, tmp_path, generation_settings_store, capsys):
    facade = GenerationFacade()
    before = snapshot(tmp_path), copy.deepcopy(generation_settings_store.documents)
    assert facade.targets()["ladder"]["through"] == "compatible"
    assert selected["runs"] == []
    payload = _compute(facade)
    assert payload["status"] == "ready" and payload["next_action"] is None
    assert payload["ladder"]["through"] == "computes"
    rungs = payload["ladder"]["rungs"]
    assert len(rungs) == 7
    assert [r["state"] for r in rungs] == ["observed"] * 5 + ["unchecked"] * 2
    assert rungs[4]["observation"]["ok"] is True
    assert cli.main(["targets", "--through", "computes", "--compute-device", "cuda:1",
                     "--required-operation", OPS[0], "--required-operation", OPS[1], "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert len(selected["runs"]) == 2
    assert (snapshot(tmp_path), generation_settings_store.documents) == before


def test_actual_e_failure_stops_at_compute(selected):
    selected["changes"] = {"ok": False, "operations": {}, "error": failed(message="out of memory")}
    payload = _compute()
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "computes"
    rungs = payload["ladder"]["rungs"]
    assert rungs[4]["state"] == "failed" and rungs[4]["reason"] == "out_of_memory"
    assert all(r["state"] == "unchecked" for r in rungs[5:])
    action = payload["next_action"]
    assert action["alternative"] is None
    assert action["then_argv"][:3] == ["astrid", "generate", "targets"]
    assert "--compute-device" in action["then_argv"]


@pytest.mark.parametrize("condition", ["wrong_listener", "wrong_device", "changed_after_probe", "windows"])
def test_unverified_binding_never_positive(selected, monkeypatch, condition):
    if condition == "wrong_listener":
        selected["listener"] = replace(selected["listener"], executable="/wrong/python")
    elif condition == "wrong_device":
        selected["device"] = 0
    elif condition == "changed_after_probe":
        selected["change_after_probe"] = True
    else:
        monkeypatch.setattr(preflight, "_platform", lambda: "win32")
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert payload["status"] == "blocked"
    assert rung["state"] == "unchecked"
    assert rung["reason"] == ("compute_binding_changed" if condition == "changed_after_probe"
                              else "interpreter_binding_unverified")
    assert len(selected["runs"]) == (1 if condition == "changed_after_probe" else 0)


@pytest.mark.parametrize("installation", ["closed", "denied", "ambiguous", "wrong_responder", "wrong_install"])
def test_earlier_stop_preserves_p93_action(scenario, monkeypatch, installation):
    state, _ = scenario
    state["installations"] = [installation_for(installation)]
    monkeypatch.setattr(gpu, "probe_compute", lambda *a, **kw: pytest.fail("earlier rung stopped"))
    facade = GenerationFacade()
    old = facade.targets(placement=URL)
    payload = _compute(facade, placement=URL)
    assert payload["ladder"]["stopped_at"] == old["ladder"]["stopped_at"]
    assert payload["next_action"] == old["next_action"]
    assert payload["ladder"]["rungs"][4]["state"] == "unchecked"


def test_unbound_proposal_keeps_attach_consent(scenario, monkeypatch):
    monkeypatch.setattr(gpu, "probe_compute", lambda *a, **kw: pytest.fail("not selected"))
    facade = GenerationFacade()
    old = facade.targets()
    payload = _compute(facade)
    assert payload["next_action"] == old["next_action"]
    assert payload["next_action"]["requires_consent"] == "attach_existing"
    assert payload["ladder"]["rungs"][4]["reason"] == "selection_required"


@pytest.mark.parametrize("os_name,backend,reason", [
    ("linux", "cuda", "interpreter_required"), ("darwin", "mps", "backend_owned_elsewhere")])
def test_unknown_origin_or_mps_remains_compatible(scenario, monkeypatch, os_name, backend, reason):
    state, _ = scenario
    state["installations"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: os_name)
    monkeypatch.setattr(preflight, "_comfy_get_json", lambda url, path:
                        {"system": {"comfyui_version": "0.3"}, "devices": []}
                        if path == "/system_stats" else {"ExampleNode": {}})
    monkeypatch.setattr(gpu, "probe_compute", lambda *a, **kw: pytest.fail("unknown origin"))
    facade = GenerationFacade()
    assert facade.targets(placement=OTHER)["status"] == "ready"
    payload = _compute(facade, placement=OTHER, compute_backend=backend)
    assert payload["ladder"]["rungs"][4]["reason"] == reason
    assert payload["ladder"]["rungs"][4]["state"] == "unchecked"
    assert payload["next_action"]["alternative"] is None


def test_sm_120_public_action_recommends_manual_recovery(selected):
    selected["changes"] = {
        "ok": False,
        "devices": [{"index": 1, "name": "NVIDIA RTX 5070 Ti", "capability": [12, 0]}],
        "arch_list": ["sm_50", "sm_90"],
        "operations": {"matmul_fp32": False},
        "numeric_outputs": {},
        "error": failed("matmul_fp32", "CUDA error: no kernel image is available"),
    }
    payload = _compute()
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "computes"
    rung = payload["ladder"]["rungs"][4]
    assert rung["state"] == "failed" and rung["reason"] == "wheel_arch_mismatch"
    evidence = rung["observation"]
    assert evidence["ok"] is False
    assert "no usable kernels" in evidence["message"] and "sm_120" in evidence["message"]
    assert evidence["selected_device"] == selected["changes"]["devices"][0]
    assert evidence["operations"] == {"matmul_fp32": False}
    assert evidence["numeric_outputs"] == {}
    action = payload["next_action"]
    assert action["who"] == "person"
    assert action["argv"] is None
    assert action["alternative"] is None
    assert action["step"] == (
        "Manually configure the selected ComfyUI environment with a PyTorch build "
        "for CUDA 12.8 or newer that supports this GPU. Keep the same selected target when rechecking."
    )
    assert action["then_argv"] == [
        "astrid", "generate", "targets", "--placement", "auto",
        "--through", "computes", "--compute-backend", "cuda",
        "--compute-device", "cuda:1", "--required-operation", OPS[0],
        "--required-operation", OPS[1], "--json",
    ]
    assert all(r["state"] == "unchecked" for r in payload["ladder"]["rungs"][5:])
    assert len(selected["runs"]) == 1


def test_compute_summary_is_bounded_to_observed_rung(selected):
    payload = _compute()
    assert "passed the 2 required compute checks" in payload["summary"]
    assert "Workflow readiness and delivery have not been checked." in payload["summary"]


def test_runtime_selection_uses_only_matching_native_launch_facts(selected, tmp_path, generation_settings_store):
    settings.set_placement(URL)
    before = snapshot(tmp_path), copy.deepcopy(generation_settings_store.documents)
    facade = GenerationFacade()
    default = facade.targets()
    assert default["target"]["python"] is None
    assert default["placement"]["source"] == "settings"
    payload = _compute(facade)
    assert payload["placement"] == default["placement"]
    assert payload["target"] == default["target"]
    assert payload["ladder"]["rungs"][4]["state"] == "observed"
    assert len(selected["runs"]) == 1
    assert (snapshot(tmp_path), generation_settings_store.documents) == before


def test_explicit_endpoint_does_not_borrow_cached_launch_facts(selected):
    payload = _compute(placement=URL)
    assert payload["ladder"]["rungs"][4]["reason"] == "interpreter_required"
    assert selected["runs"] == []


def test_runtime_selection_change_invalidates_positive_compute(selected):
    settings.set_placement(URL)
    selected["after_probe"] = lambda: settings.set_placement(OTHER)
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert len(selected["runs"]) == 1
    assert payload["status"] == "blocked"
    assert rung["state"] == "unchecked" and rung["reason"] == "compute_selection_changed"
    assert rung["observation"] is None
    assert payload["next_action"]["alternative"] is None


def test_isolated_probe_refuses_different_python_import_environment(selected):
    selected["environment"] += b"PYTHONPATH=/another/torch\0"
    payload = _compute()
    assert payload["ladder"]["rungs"][4]["reason"] == "interpreter_binding_unverified"
    assert selected["runs"] == []


@pytest.mark.parametrize("change,cause", [
    ({"ok": False, "cuda": None, "operations": {}, "devices": []}, "cpu_only_wheel"),
    ({"ok": False, "operations": {},
      "error": failed(message="CUDA error: no kernel image is available")}, "wheel_arch_mismatch"),
    ({"numeric_outputs": {}}, "operation_failed"),
])
def test_selected_e_diagnostic_is_not_api_compatibility(selected, change, cause):
    selected["changes"] = change
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert payload["status"] == "blocked" and payload["ladder"]["stopped_at"] == "computes"
    assert rung["state"] == "failed" and rung["reason"] == cause
    assert rung["observation"]["ok"] is False
    assert payload["next_action"]["alternative"] is None
    assert len(selected["runs"]) == 1


@pytest.mark.parametrize("kwargs", [
    {"save": True}, {"placement": "runpod"}, {"placement": "managed"},
])
def test_compute_never_saves_or_probes_other_owners(selected, kwargs, tmp_path, generation_settings_store):
    before = snapshot(tmp_path), copy.deepcopy(generation_settings_store.documents)
    with pytest.raises(GenerationInputError):
        _compute(**kwargs)
    assert selected["runs"] == []
    assert (snapshot(tmp_path), generation_settings_store.documents) == before


@pytest.mark.parametrize("fails", [False, True])
def test_landed_transfer_gate_consumes_real_f_observation(selected, fails, tmp_path):
    from types import SimpleNamespace

    from astrid.core.generation import asset_gaps

    settings.set_placement(URL)
    if fails:
        selected["changes"] = {
            "ok": False, "operations": {}, "error": failed(message="out of memory"),
        }
    before = snapshot(tmp_path)
    client = SimpleNamespace(target=SimpleNamespace(kind="attached"))
    plan = {"target": URL, "entry": "test-entry", "mode": "test-mode"}
    request = {"entry": plan["entry"], "mode": plan["mode"], "device": "cuda:1",
               "backend": "cuda", "required_operations": OPS}
    if fails:
        with pytest.raises(asset_gaps.AttachedDownloadRefused) as caught:
            asset_gaps._compute_gate(client, plan, compute_request=request)
        assert caught.value.code == "compute_failed"
        assert "Nothing was downloaded." in str(caught.value)
    else:
        asset_gaps._compute_gate(client, plan, compute_request=request)
    assert len(selected["runs"]) == 1
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("python_flags,app_flags", [
    ((), ()), (("-s",), ()), (("-E",), ()), (("-s", "-E"), ()),
    ((), ("-I",)),  # An application argument is not Python isolation.
])
def test_r11_nonisolated_native_imports_never_become_observed(selected, python_flags, app_flags):
    record = targets.read_target()
    argv = (record.python, *python_flags, record.facts["launch_app"], "--port", "8000", *app_flags)
    targets.save_target(replace(record, facts={**record.facts, "launch_argv": list(argv)}))
    selected["listener"] = replace(selected["listener"], argv=argv)
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert payload["status"] == "blocked"
    assert [row["state"] for row in payload["ladder"]["rungs"][:4]] == ["observed"] * 4
    assert rung["state"] == "unchecked" and rung["reason"] == "interpreter_binding_unverified"
    assert rung["observation"] is None
    assert "isolated (-I) import mode" in rung["message"]
    action = payload["next_action"]
    assert action["who"] == "person" and action["argv"] is None
    assert "Keep the endpoint" in action["step"] and "manually" in action["step"]
    assert action["alternative"] is None and action["then_argv"] is None
    assert selected["runs"] == []


def test_r11_saved_isolation_does_not_replace_native_argv(selected):
    process = selected["listener"]
    selected["listener"] = replace(process, argv=tuple(arg for arg in process.argv if arg != "-I"))
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert rung["state"] == "unchecked" and rung["reason"] == "interpreter_binding_unverified"
    assert rung["observation"] is None and selected["runs"] == []


def test_r11_isolation_with_redundant_and_io_flags_retains_numeric_checks(selected):
    record = targets.read_target()
    argv = (record.python, "-s", "-I", "-E", "-u", "-B", record.facts["launch_app"],
            "--port", "8000")
    targets.save_target(replace(record, facts={**record.facts, "launch_argv": list(argv)}))
    selected["listener"] = replace(selected["listener"], argv=argv)
    payload = _compute()
    evidence = payload["ladder"]["rungs"][4]["observation"]
    assert payload["status"] == "ready" and evidence["ok"] is True
    assert evidence["operations"] == dict.fromkeys(OPS, True)
    assert evidence["numeric_outputs"] == {name: [[2., 7.], [6., 15.]] for name in OPS}
    assert len(selected["runs"]) == 1


@pytest.fixture
def r11_selected_import_environment(monkeypatch, scenario, r11_import_environment):
    """Real imported Torch arithmetic; native and HTTP observations stay CPU fixtures."""
    import importlib.util
    from types import SimpleNamespace

    environment = r11_import_environment
    scenario[0]["installations"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: "linux")
    monkeypatch.chdir(environment.root)
    for name in ("CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "VIRTUAL_ENV"):
        monkeypatch.setenv(name, environment.environment[name])
    spec = importlib.util.spec_from_file_location("torch", environment.isolated_torch)
    torch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(torch)
    r112_live_torch_references(monkeypatch, torch)
    state = {"process": None, "calls": []}

    def select(*flags):
        argv = (sys.executable, *flags, str(environment.app), "--port", "8000")
        targets.save_target(targets.TargetRecord(
            layout="git", endpoint=URL, root=str(environment.root), python=sys.executable,
            facts={"launch_app": str(environment.app), "launch_argv": list(argv)}))
        state["process"] = target_launch.ProcessObservation(
            os.getpid(), "r11:1", argv, str(environment.root.resolve()), os.path.realpath(sys.executable))
        settings.set_placement(URL)

    class Observer:
        def listeners(self, endpoint, *, deadline):
            assert endpoint == URL
            return (state["process"],)

        def process(self, pid, *, deadline):
            assert pid == state["process"].pid
            return state["process"]

        def _read(self, path, limit):
            assert str(path) == f"/proc/{state['process'].pid}/environ"
            return b"".join(f"{key}={value}\0".encode() for key, value in environment.environment.items())

    monkeypatch.setattr(target_launch, "ProcLaunchObserver", Observer)
    monkeypatch.setattr(preflight, "_comfy_get_json", lambda url, path:
                        {"system": {"comfyui_version": "0.3"},
                         "devices": [{"type": "cuda", "index": 0}]}
                        if path == "/system_stats" else {"ExampleNode": {}})
    real_probe = gpu.probe_compute

    def probe(*args, **kwargs):
        state["calls"].append((args, kwargs))
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(gpu, "probe_compute", probe)
    select()
    return SimpleNamespace(environment=environment, state=state, select=select)


def test_r11_real_ordinary_import_cannot_borrow_isolated_success(r11_selected_import_environment):
    selected = r11_selected_import_environment
    environment = selected.environment
    assert environment.ordinary["origin"] != environment.isolated["origin"]
    assert environment.ordinary["torch"] == environment.isolated["torch"]
    assert "no kernel image" in environment.ordinary["error"]
    assert environment.isolated["numeric"] == [[2., 7.], [6., 15.]]
    before = snapshot(environment.root)
    payload = GenerationFacade().targets(
        through="computes", compute_device="cuda:0", required_operations=["matmul_fp32"])
    rung = payload["ladder"]["rungs"][4]
    assert payload["status"] == "blocked" and payload["ladder"]["stopped_at"] == "computes"
    assert rung["state"] == "unchecked" and rung["observation"] is None
    assert "Torch may differ" in payload["next_action"]["step"]
    assert selected.state["calls"] == []
    assert snapshot(environment.root) == before


def test_r11_real_isolated_import_is_a_valid_positive_control(r11_selected_import_environment):
    selected = r11_selected_import_environment
    selected.select("-I")
    record = targets.read_target()
    placement = settings.placement_default()
    payload = GenerationFacade().targets(
        through="computes", compute_device="cuda:0", required_operations=["matmul_fp32"])
    rung = payload["ladder"]["rungs"][4]
    assert payload["status"] == "ready" and payload["next_action"] is None
    assert rung["state"] == "observed" and rung["observation"]["ok"] is True
    assert rung["observation"]["torch"] == selected.environment.isolated["torch"]
    assert rung["observation"]["numeric_outputs"] == {
        "matmul_fp32": selected.environment.isolated["numeric"]}
    assert rung["observation"]["operations"] == {"matmul_fp32": True}
    assert all(row["state"] == "unchecked" for row in payload["ladder"]["rungs"][5:])
    assert len(selected.state["calls"]) == 1
    assert selected.state["calls"][0][1]["cwd"] == str(selected.environment.root)
    assert selected.state["calls"][0][1]["environ"] == selected.environment.environment
    assert targets.read_target() == record and settings.placement_default() == placement


# The compatible prefix and target/placement are controlled preconditions here.
# Native process/socket identity, HTTP, imports, arithmetic, the compute rung and
# transfer gate execute through the installed product in a real live process.
# The application and Torch packages remain CPU stand-ins, not real ComfyUI/CUDA.
_R112_LIVE_APPLICATION = '''
import json, os, runpy, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

root = Path.cwd()
prestartup = root / "custom_nodes" / "fixture" / "prestartup_script.py"
if prestartup.exists():
    runpy.run_path(str(prestartup))
import torch
for name in ("comfy.model_management", "comfy.utils"):
    module = ModuleType(name)
    module.torch = torch
    sys.modules[name] = module

from astrid.core.generation import asset_gaps, gpu_environment, preflight, settings, targets

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        payload = ({"system": {"comfyui_version": "r112-fixture"},
                    "devices": [{"type": "cuda", "index": 0}]}
                   if self.path == "/system_stats" else {"ExampleNode": {}})
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

port = int(sys.argv[sys.argv.index("--port") + 1])
endpoint = f"http://127.0.0.1:{port}"
server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    record = targets.TargetRecord(
        layout="git", endpoint=endpoint, root=str(root), python=sys.executable,
        facts={"launch_app": str(root / "main.py"),
               "launch_argv": [sys.executable, "-I", str(root / "main.py"), "--port", str(port)]})
    selection = targets.TargetSelection(record, "global", True)
    prefix = preflight.new_ladder("compatible")
    for name in ("installed", "reachable", "identified", "compatible"):
        prefix = preflight.with_rung(prefix, name, "observed", observation={"endpoint": endpoint})
    request = {"device": "cuda:0", "backend": "cuda", "required_operations": ["matmul_fp32"]}
    live = {"pid": os.getpid(), "origin": torch.__file__, "torch": torch.__version__,
            "isolated": bool(sys.flags.isolated)}
    try:
        inputs = [torch.tensor(values, dtype=torch.float32).to(device="cuda:0", dtype=torch.float32)
                  for values in ([[1., 2.], [3., 4.]], [[2., 1.], [0., 3.]])]
        live["numeric"] = torch.matmul(*inputs).tolist()
    except RuntimeError as exc:
        live["error"] = str(exc)
    before = (list(sys.argv), os.getcwd(), dict(os.environ), sys.stdout, torch.cuda.current_device())
    ladder = preflight.observe_compute_rung(prefix, selection, **request)
    action = preflight.compute_next_action(ladder, prior_action=None, placement=endpoint, **request)
    placement = {"kind": "attached", "endpoint": endpoint}
    plan = {"target": endpoint, "entry": "entry", "mode": "mode"}
    client = SimpleNamespace(target=SimpleNamespace(url=endpoint, kind="attached"))
    with patch.object(targets, "read_target", return_value=record), \
         patch.object(settings, "placement_default", return_value=placement), \
         patch.object(preflight, "inspect_existing_selection", return_value=(selection, prefix, None, None)):
        try:
            asset_gaps._compute_gate(client, plan, compute_request={"entry": "entry", "mode": "mode", **request})
            gate = "allowed"
        except asset_gaps.AttachedDownloadRefused as exc:
            gate = exc.code
    after = (list(sys.argv), os.getcwd(), dict(os.environ), sys.stdout, torch.cuda.current_device())
    print("R112_READY " + json.dumps({"live": live, "ladder": ladder, "action": action,
                                     "gate": gate, "context_unchanged": before == after,
                                     "source_files": [preflight.__file__, gpu_environment.__file__,
                                                      asset_gaps.__file__]}), flush=True)
    sys.stdin.read(1)
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
'''


@pytest.fixture
def r112_live_import_process(r11_import_environment):
    """Own a real isolated listener, including its supported prestartup step."""
    import selectors
    import socket
    import time
    from pathlib import Path
    from types import SimpleNamespace

    from astrid.core.generation import asset_gaps

    if not sys.platform.startswith("linux"):
        pytest.skip("the selected native observer is Linux procfs")
    environment = r11_import_environment
    children = []

    def launch(*, prestartup):
        script = environment.root / "custom_nodes" / "fixture" / "prestartup_script.py"
        if prestartup:
            script.parent.mkdir(parents=True)
            script.write_text("import os, sys\nsys.path.insert(0, os.getcwd())\n", encoding="utf-8")
        environment.app.write_text(_R112_LIVE_APPLICATION, encoding="utf-8")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        argv = [str(environment.python), "-I", str(environment.app), "--port", str(port)]
        child = subprocess.Popen(argv, cwd=environment.root, env=environment.environment,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        children.append(child)
        output = b""
        deadline = time.monotonic() + 30
        with selectors.DefaultSelector() as waiter:
            waiter.register(child.stdout, selectors.EVENT_READ)
            while b"R112_READY " not in output or not output.endswith(b"\n"):
                if time.monotonic() >= deadline:
                    pytest.fail(f"live fixture did not become ready: {output.decode(errors='replace')}")
                if waiter.select(timeout=0.5):
                    chunk = os.read(child.stdout.fileno(), 4096)
                    if not chunk:
                        pytest.fail(f"live fixture exited: {output.decode(errors='replace')}")
                    output += chunk
                    assert len(output) <= 65536
        ready = json.loads(next(line.removeprefix(b"R112_READY ") for line in output.splitlines()
                                if line.startswith(b"R112_READY ")))
        assert [Path(path).resolve() for path in ready["source_files"]] == [
            Path(module.__file__).resolve() for module in (preflight, gpu, asset_gaps)]
        record = targets.TargetRecord(
            layout="git", endpoint=endpoint, root=str(environment.root), python=str(environment.python),
            facts={"launch_app": str(environment.app), "launch_argv": argv})
        prefix = preflight.new_ladder("compatible")
        for name in ("installed", "reachable", "identified", "compatible"):
            prefix = preflight.with_rung(prefix, name, "observed", observation={"endpoint": endpoint})
        return SimpleNamespace(environment=environment, process=child, ready=ready, record=record,
                               endpoint=endpoint, selection=targets.TargetSelection(record, "global", True),
                               prefix=prefix)

    try:
        yield launch
    finally:
        for child in children:
            try:
                child.communicate(input=b"\n", timeout=5)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate(timeout=5)


def test_r112_live_prestartup_mismatch_cannot_borrow_isolated_success(r112_live_import_process, monkeypatch):
    import time

    selected = r112_live_import_process(prestartup=True)
    live = selected.ready["live"]
    environment = selected.environment
    assert live["isolated"] is True and live["pid"] == selected.process.pid
    assert live["origin"] == str(environment.ordinary_torch)
    assert live["torch"] == environment.isolated["torch"]
    assert "no kernel image" in live["error"] and "numeric" not in live
    native = target_launch.ProcLaunchObserver().listeners(selected.endpoint, deadline=time.monotonic() + 5)
    assert len(native) == 1 and native[0].pid == selected.process.pid
    assert native[0].argv == tuple(selected.record.facts["launch_argv"])
    assert native[0].root == str(environment.root.resolve())
    assert native[0].executable == str(environment.python.resolve())
    diagnostic = gpu.probe_compute(str(environment.python), device="cuda:0",
                                   required_operations=["matmul_fp32"],
                                   environ=environment.environment, cwd=environment.root)
    assert diagnostic["ok"] is True and diagnostic["execution_kind"] == "isolated_child"
    assert diagnostic["torch"] == live["torch"]
    assert diagnostic["numeric_outputs"] == {"matmul_fp32": [[2., 7.], [6., 15.]]}
    monkeypatch.setattr(gpu, "probe_compute", lambda *a, **kw: pytest.fail("external imports are unestablished"))
    request = {"device": "cuda:0", "backend": "cuda", "required_operations": ["matmul_fp32"]}
    ladder = preflight.observe_compute_rung(selected.prefix, selected.selection, **request)
    rung = ladder["rungs"][4]
    assert rung["state"] == "unchecked" and rung["observation"] is None
    assert rung["reason"] == "interpreter_binding_unverified"
    action = preflight.compute_next_action(ladder, prior_action=None, placement=selected.endpoint, **request)
    assert action["who"] == "person" and action["argv"] is None and action["alternative"] is None
    assert "application/prestartup" in action["step"] and "manually" in action["step"]
    assert all(row["state"] == "unchecked" for row in ladder["rungs"][5:])
    # Inside that actual selected process, the same loaded Torch fails; no
    # independent interpreter can replace its result with a successful one.
    self_rung = selected.ready["ladder"]["rungs"][4]
    assert self_rung["state"] == "failed" and self_rung["reason"] == "wheel_arch_mismatch"
    assert self_rung["observation"]["execution_pid"] == selected.process.pid
    assert self_rung["observation"]["operations"] == {"matmul_fp32": False}
    assert self_rung["observation"]["numeric_outputs"] == {}
    assert selected.ready["gate"] == "compute_failed" and selected.ready["context_unchanged"]


def test_r112_actual_selected_process_is_a_justified_positive_control(r112_live_import_process, monkeypatch):
    selected = r112_live_import_process(prestartup=False)
    live = selected.ready["live"]
    assert live["pid"] == selected.process.pid and live["isolated"] is True
    assert live["origin"] == str(selected.environment.isolated_torch)
    assert live["numeric"] == [[2., 7.], [6., 15.]] and "error" not in live
    rung = selected.ready["ladder"]["rungs"][4]
    assert rung["state"] == "observed" and rung["observation"]["ok"] is True
    evidence = rung["observation"]
    assert evidence["execution_kind"] == "selected_process" and evidence["execution_pid"] == live["pid"]
    assert evidence["requested_interpreter"] == str(selected.environment.python)
    assert evidence["device"] == "cuda:0" and evidence["required_operations"] == ["matmul_fp32"]
    assert evidence["operations"] == {"matmul_fp32": True}
    assert evidence["numeric_outputs"] == {"matmul_fp32": live["numeric"]}
    assert selected.ready["action"] is None and selected.ready["gate"] == "allowed"
    assert selected.ready["context_unchanged"] is True
    assert all(row["state"] == "unchecked" for row in selected.ready["ladder"]["rungs"][5:])
    # Even the known-good fixture is not attestable from a separate Agent.
    monkeypatch.setattr(gpu, "probe_compute", lambda *a, **kw: pytest.fail("no external live witness"))
    external = preflight.observe_compute_rung(selected.prefix, selected.selection, device="cuda:0",
                                              backend="cuda", required_operations=["matmul_fp32"])
    assert external["rungs"][4]["state"] == "unchecked"
    assert external["rungs"][4]["reason"] == "interpreter_binding_unverified"


@pytest.mark.parametrize("missing", ["torch", "comfy.utils", "comfy.model_management", "different_reference"])
def test_r112_unestablished_live_torch_references_fail_closed(selected, monkeypatch, missing):
    if missing == "different_reference":
        monkeypatch.setattr(sys.modules["comfy.utils"], "torch", ModuleType("other_torch"))
    else:
        monkeypatch.delitem(sys.modules, missing)
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert rung["state"] == "unchecked" and rung["reason"] == "interpreter_binding_unverified"
    assert rung["observation"] is None and selected["runs"] == []
    assert "already-loaded ComfyUI Torch references" in payload["next_action"]["step"]


def test_r112_live_torch_replacement_invalidates_numeric_receipt(selected, monkeypatch):
    selected["after_probe"] = lambda: r112_live_torch_references(monkeypatch, ModuleType("torch"))
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert rung["state"] == "unchecked" and rung["reason"] == "compute_binding_changed"
    assert rung["observation"] is None and len(selected["runs"]) == 1


@pytest.mark.parametrize("receipt", [
    {"execution_kind": "isolated_child"}, {"execution_pid": -1},
])
def test_r112_independent_or_wrong_process_receipt_cannot_promote(selected, monkeypatch, receipt):
    real_probe = gpu.probe_compute

    def probe(*args, **kwargs):
        return {**real_probe(*args, **kwargs), **receipt}

    monkeypatch.setattr(gpu, "probe_compute", probe)
    payload = _compute()
    rung = payload["ladder"]["rungs"][4]
    assert rung["state"] == "unchecked" and rung["reason"] == "interpreter_binding_unverified"
    assert rung["observation"] is None and len(selected["runs"]) == 1
    assert "did not come from the selected running process" in payload["next_action"]["step"]
