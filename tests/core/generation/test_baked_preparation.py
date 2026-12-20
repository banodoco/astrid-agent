"""The sealed-image preparation: manifest sealing, refusal and report contract."""
from __future__ import annotations

import hashlib
import http.server
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from astrid.core.foundation.paths import venv_python
from astrid.core.generation import baked_preparation, managed_preparation, target_inventory
from astrid.core.generation.baked_preparation import (
    BAKED_SCHEMA,
    BakedEnginePreparation,
    read_manifest,
    write_baked_manifest,
)
from astrid.core.generation.engine_contracts import IntegrityError
from astrid.core.generation.engine_preparation import (
    BAKED,
    EnginePreparation,
    engine_preparation_for,
)
from astrid.core.generation.managed_preparation import digest, read_preparation


class _ObjectInfoServer:
    """One loopback ``/object_info`` payload, served the way a real engine serves it."""

    def __init__(self, classes: dict[str, object]):
        outer = self
        self.payload = json.dumps(classes, sort_keys=True).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/object_info":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.payload)))
                self.end_headers()
                self.wfile.write(outer.payload)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    comfy_root = tmp_path / "runtime" / "ComfyUI"
    comfy_root.mkdir(parents=True)
    models_root = tmp_path / "models"
    models_root.mkdir()
    return comfy_root, models_root



def _staged_workflow(tmp_path: Path) -> Path:
    """The staged member an admitted attempt executes; preparation requires it to be a plain file."""
    workflow = tmp_path / "workflow.py"
    workflow.write_text("# staged\n", encoding="utf-8")
    return workflow

def _sleeping_argv() -> list[str]:
    return [sys.executable, "-c", "import time; time.sleep(120)"]

def _free_port() -> int:
    """A loopback port nothing listens on, for the paths that must never reach an engine."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _write(tmp_path: Path, *, port: int = 8188, argv: list[str] | None = None,
           required_nodes: list[str] | None = None, object_info_sha256: str | None = None) -> Path:
    comfy_root, models_root = _roots(tmp_path)
    return write_baked_manifest(tmp_path / "baked.json", comfy_root=comfy_root, models_root=models_root,
                                port=port, argv=_sleeping_argv() if argv is None else argv,
                                required_nodes=required_nodes, object_info_sha256=object_info_sha256)


def _resealed(body: dict) -> dict:
    """Re-seal a tampered body, so only the rule under test can refuse it."""
    body = {key: value for key, value in body.items() if key != "bundle_sha256"}
    body["bundle_sha256"] = digest(body)
    return body


def _tamper(source: Path, destination: Path, mutate, *, reseal: bool = True) -> Path:
    body = json.loads(source.read_text(encoding="utf-8"))
    mutate(body)
    destination.write_text(json.dumps(_resealed(body) if reseal else body), encoding="utf-8")
    return destination


def test_manifest_round_trips_and_binds_packaged_pins(tmp_path):
    manifest = json.loads(_write(tmp_path).read_text(encoding="utf-8"))
    assert manifest["schema"] == BAKED_SCHEMA
    assert manifest["engine"] == "comfyui"
    assert manifest["pins_sha256"] == hashlib.sha256(
        (Path(baked_preparation.__file__).resolve().parents[2] / "packs/runpod/pins.json").read_bytes()
    ).hexdigest()
    assert manifest["start"]["host"] == "127.0.0.1"
    assert manifest["health"]["path"] == "/object_info"
    assert manifest["bundle_sha256"] == digest({key: value for key, value in manifest.items()
                                               if key != "bundle_sha256"})
    assert read_manifest(tmp_path / "baked.json") == manifest


def test_manifest_seal_detects_any_edit(tmp_path):
    source = _write(tmp_path)
    tampered = _tamper(source, tmp_path / "tampered.json", lambda body: body.update(comfy_root="/other"),
                       reseal=False)
    with pytest.raises(IntegrityError, match="seal"):
        read_manifest(tampered)


def test_manifest_binds_the_packaged_recipe(tmp_path):
    source = _write(tmp_path)
    tampered = _tamper(source, tmp_path / "recipe.json", lambda body: body.update(recipe_sha256="0" * 64))
    with pytest.raises(IntegrityError, match="another recipe"):
        read_manifest(tampered)


def test_manifest_binds_the_packaged_pins(tmp_path):
    source = _write(tmp_path)
    tampered = _tamper(source, tmp_path / "pins.json", lambda body: body.update(pins_sha256="1" * 64))
    with pytest.raises(IntegrityError, match="pins"):
        read_manifest(tampered)


def test_manifest_refuses_a_non_loopback_engine(tmp_path):
    source = _write(tmp_path)
    tampered = _tamper(source, tmp_path / "host.json",
                       lambda body: body["start"].update(host="0.0.0.0"))
    with pytest.raises(IntegrityError, match="loopback"):
        read_manifest(tampered)


@pytest.mark.parametrize("port", [80, 0, 65536, "8188"])
def test_manifest_refuses_a_bad_port(tmp_path, port):
    source = _write(tmp_path)
    tampered = _tamper(source, tmp_path / "port.json", lambda body: body["start"].update(port=port))
    with pytest.raises(IntegrityError, match="port"):
        read_manifest(tampered)


def test_manifest_refuses_unknown_or_forged_shapes(tmp_path):
    source = _write(tmp_path)
    extra = _tamper(source, tmp_path / "extra.json", lambda body: body.update(endpoint="http://evil"))
    with pytest.raises(IntegrityError, match="shape"):
        read_manifest(extra)
    injected = _tamper(source, tmp_path / "argv.json",
                       lambda body: body["start"].update(argv=[sys.executable, "--listen", "0.0.0.0"]))
    with pytest.raises(IntegrityError, match="command"):
        read_manifest(injected)
    relative = _tamper(source, tmp_path / "relative.json",
                       lambda body: body["start"].update(argv=["python", "main.py"]))
    with pytest.raises(IntegrityError, match="command"):
        read_manifest(relative)


def test_manifest_refuses_symlinks_directories_and_relative_paths(tmp_path):
    source = _write(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(source)
    with pytest.raises(IntegrityError, match="symlink"):
        read_manifest(link)
    with pytest.raises(IntegrityError, match="unreadable"):
        read_manifest(tmp_path / "missing.json")
    with pytest.raises(IntegrityError, match="regular file"):
        read_manifest(tmp_path)
    with pytest.raises(IntegrityError, match="absolute"):
        read_manifest(Path("baked.json"))
    with pytest.raises(ValueError, match="manifest path"):
        engine_preparation_for(BAKED, task="t", attempt="a", mode="check", deadline=1e18,
                               cancelled=lambda: False, scratch=tmp_path / "scratch")


def test_write_refuses_a_non_loopback_or_unbuilt_image(tmp_path):
    comfy_root, models_root = _roots(tmp_path)
    with pytest.raises(IntegrityError, match="loopback"):
        write_baked_manifest(tmp_path / "host.json", comfy_root=comfy_root, models_root=models_root,
                             host="0.0.0.0", argv=_sleeping_argv())
    with pytest.raises(IntegrityError, match="port"):
        write_baked_manifest(tmp_path / "port.json", comfy_root=comfy_root, models_root=models_root,
                             port=70000, argv=_sleeping_argv())
    with pytest.raises(IntegrityError, match="models_root"):
        write_baked_manifest(tmp_path / "models.json", comfy_root=comfy_root,
                             models_root=tmp_path / "absent", argv=_sleeping_argv())
    with pytest.raises(IntegrityError, match="loopback or model flags"):
        write_baked_manifest(tmp_path / "flags.json", comfy_root=comfy_root, models_root=models_root,
                             argv=[sys.executable, "main.py", "--models-directory", str(models_root)])


def test_manifest_from_the_packaged_recipe_resolves_its_own_placeholders(tmp_path):
    """A build that states no command gets the recipe's, minus the flags preparation owns."""
    comfy_root, models_root = _roots(tmp_path)
    manifest = read_manifest(write_baked_manifest(tmp_path / "recipe.json", comfy_root=comfy_root,
                                                  models_root=models_root))
    assert manifest["start"]["argv"] == [str(venv_python(tmp_path / "runtime" / "venv")),
                                         "main.py", "--use-ck-attention", "--disable-comfy-compiler"]
    assert manifest["start"]["port"] == 8188
    assert manifest["health"]["required_nodes"] == ["MiniMaxH3ReferenceToVideo", "UNETLoader",
                                                    "VAELoader", "VHS_VideoCombine", "Apply Whisper"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(IntegrityError, match=r"no value for \{python\}"):
        write_baked_manifest(tmp_path / "elsewhere.json", comfy_root=elsewhere, models_root=models_root)


def test_factory_selects_the_manifest_preparation(tmp_path):
    manifest = _write(tmp_path)
    preparation = engine_preparation_for(BAKED, task="task", attempt="attempt", mode="check",
                                         deadline=1e18, cancelled=lambda: False,
                                         scratch=tmp_path / "scratch", baked_manifest=str(manifest))
    assert isinstance(preparation, BakedEnginePreparation)
    assert isinstance(preparation, EnginePreparation)
    assert preparation.root == str(tmp_path / "runtime" / "ComfyUI")
    assert preparation.recipe.engine == "comfyui"
    assert preparation.report is None
    with pytest.raises(ValueError, match="unknown engine preparation kind"):
        engine_preparation_for("modal", task="task", attempt="attempt", mode="check", deadline=1e18,
                               cancelled=lambda: False, scratch=tmp_path / "scratch")
    with pytest.raises(ValueError, match="align mode"):
        engine_preparation_for(BAKED, task="task", attempt="attempt", mode="verify", deadline=1e18,
                               cancelled=lambda: False, scratch=tmp_path / "scratch",
                               baked_manifest=str(manifest))


def test_start_command_is_loopback_and_manifest_owned(tmp_path, monkeypatch):
    """The caller never supplies an engine URL: the command is the manifest's, plus loopback."""
    started: list[list[str]] = []

    class Started:
        returncode = None

        def poll(self):
            return None

    def record(argv, **kwargs):
        started.append(list(argv))
        return Started()

    monkeypatch.setattr(baked_preparation.subprocess, "Popen", record)
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"],
                          object_info_sha256=hashlib.sha256(engine.payload).hexdigest())
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False,
                                             scratch=tmp_path / "scratch", manifest_path=manifest)
        report = preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity",
                                     inputs=None, canonical_workflow=None,
                                     input_digests={"workflow": "a" * 64})
    assert started == [[*_sleeping_argv(), "--listen", "127.0.0.1", "--port", str(engine.port),
                        "--models-directory", str(tmp_path / "models")]]
    assert report["endpoint"] == f"http://127.0.0.1:{engine.port}"
    assert report["placement"] == "managed"


@pytest.mark.parametrize("mode", ["check", "align", "trust"])
def test_prepare_emits_a_report_the_managed_contract_accepts(tmp_path, monkeypatch, mode):
    monkeypatch.delenv("ASTRID_ALIGN", raising=False)
    monkeypatch.setenv("ASTRID_ALIGN", mode)
    workflow = tmp_path / "workflow.py"
    workflow.write_text("# staged\n", encoding="utf-8")
    with _ObjectInfoServer({"Present": {}, "Also Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present", "Also Present"],
                          object_info_sha256=hashlib.sha256(engine.payload).hexdigest())
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode=mode,
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        report = preparation.prepare(workflow, execution_identity="identity", inputs=None,
                                     canonical_workflow=None,
                                     input_digests={"workflow": hashlib.sha256(
                                         workflow.read_bytes()).hexdigest()})
        assert preparation.report == report
        assert report["health"]["object_info_sha256"] == hashlib.sha256(engine.payload).hexdigest()
        with managed_preparation.preparation_scope(report):
            read_back = read_preparation(task="task", attempt="attempt", endpoint=report["endpoint"],
                                        execution_identity="identity",
                                        inputs={"workflow": workflow})
        assert read_back == report
        # A report this attempt did not produce is refused, not reconciled.
        with managed_preparation.preparation_scope(report):
            with pytest.raises(ValueError):
                read_preparation(task="task", attempt="other", endpoint=report["endpoint"])
        preparation.close(execution_root=tmp_path / "out")
    assert target_inventory.POD_ALIGN.get() is None


def test_prepare_refuses_a_missing_declared_node(tmp_path):
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present", "Absent"])
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        with pytest.raises(IntegrityError, match="Absent"):
            preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                                canonical_workflow=None, input_digests={"workflow": "a" * 64})
    assert preparation.report is None
    assert preparation.process is None


def test_prepare_refuses_a_drifted_object_index_and_stops_the_child(tmp_path):
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"],
                          object_info_sha256="b" * 64)
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        with pytest.raises(IntegrityError, match="sealed image"):
            preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                                canonical_workflow=None, input_digests={"workflow": "a" * 64})
    assert preparation.process is None


def test_prepare_refuses_a_missing_workflow_or_digest_set(tmp_path):
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"])
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        with pytest.raises(IntegrityError, match="staged workflow"):
            preparation.prepare(tmp_path / "absent.py", execution_identity="identity", inputs=None,
                                canonical_workflow=None, input_digests={"workflow": "a" * 64})
        with pytest.raises(ValueError, match="staged workflow members"):
            preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                                canonical_workflow=None, input_digests={"extra": "a" * 64})
        with pytest.raises(ValueError, match="digest per staged member"):
            preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                                canonical_workflow=None, input_digests={"workflow": "not-a-digest"})


def test_deadline_and_cancellation_are_bounded(tmp_path):
    manifest = _write(tmp_path, port=_free_port())  # nothing listens on this port
    workflow = tmp_path / "workflow.py"
    workflow.write_text("# staged\n", encoding="utf-8")
    preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                         deadline=time.monotonic() + 0.05,
                                         cancelled=lambda: False, scratch=tmp_path / "scratch",
                                         manifest_path=manifest)
    with pytest.raises(Exception, match="deadline"):
        preparation.prepare(workflow, execution_identity="identity", inputs=None, canonical_workflow=None,
                            input_digests={"workflow": "a" * 64})
    # A preparation that exceeded its bound never leaves its engine listening.
    assert preparation.process is None
    cancelled = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                       deadline=time.monotonic() + 10_000,
                                       cancelled=lambda: True, scratch=tmp_path / "scratch2",
                                       manifest_path=manifest)
    with pytest.raises(Exception, match="cancelled"):
        cancelled.prepare(workflow, execution_identity="identity", inputs=None, canonical_workflow=None,
                          input_digests={"workflow": "a" * 64})
    assert cancelled.process is None


def test_close_terminates_the_engine_it_started(tmp_path):
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"])
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                            canonical_workflow=None, input_digests={"workflow": "a" * 64})
        child = preparation.process
        assert child is not None and child.poll() is None
        preparation.close(execution_root=tmp_path / "out", worker_drained=True)
        assert preparation.process is None
        assert child.poll() is not None
        preparation.close()  # idempotent: a second close owns nothing
    assert (tmp_path / "scratch" / "baked-engine.log").is_file()


def test_engine_exit_during_preparation_is_reported(tmp_path):
    manifest = _write(tmp_path, port=_free_port(), argv=[sys.executable, "-c", "raise SystemExit(3)"])
    workflow = tmp_path / "workflow.py"
    workflow.write_text("# staged\n", encoding="utf-8")
    preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                         deadline=time.monotonic() + 10_000,
                                         cancelled=lambda: False, scratch=tmp_path / "scratch",
                                         manifest_path=manifest)
    with pytest.raises(IntegrityError, match="exited during preparation"):
        preparation.prepare(workflow, execution_identity="identity", inputs=None, canonical_workflow=None,
                            input_digests={"workflow": "a" * 64})
    assert preparation.process is None


def test_report_inputs_must_match_the_attempt_files(tmp_path):
    workflow = tmp_path / "workflow.py"
    workflow.write_text("# staged\n", encoding="utf-8")
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"])
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        with pytest.raises(ValueError, match="execution identity"):
            preparation.prepare(workflow, execution_identity="", inputs=None, canonical_workflow=None,
                                input_digests={"workflow": "a" * 64})
        report = preparation.prepare(
            workflow, execution_identity="identity", inputs=None, canonical_workflow=None,
            input_digests={"workflow": hashlib.sha256(workflow.read_bytes()).hexdigest()})
        with managed_preparation.preparation_scope(report):
            read_preparation(task="task", attempt="attempt", endpoint=report["endpoint"],
                             execution_identity="identity", inputs={"workflow": workflow})
            other = tmp_path / "other.py"
            other.write_text("# other\n", encoding="utf-8")
            with pytest.raises(ValueError, match="input bytes differ"):
                read_preparation(task="task", attempt="attempt", endpoint=report["endpoint"],
                                 execution_identity="identity", inputs={"workflow": other})
            with pytest.raises(ValueError, match="differs from this attempt"):
                read_preparation(task="task", attempt="attempt", endpoint=report["endpoint"],
                                 execution_identity="other")
        preparation.close()


def test_subprocess_is_a_real_child_of_this_process(tmp_path):
    """Keep the close() contract honest: preparation stops its own process, not a mock's."""
    with _ObjectInfoServer({"Present": {}}) as engine:
        manifest = _write(tmp_path, port=engine.port, required_nodes=["Present"])
        preparation = BakedEnginePreparation(task="task", attempt="attempt", mode="check",
                                             deadline=time.monotonic() + 10_000,
                                             cancelled=lambda: False, scratch=tmp_path / "scratch",
                                             manifest_path=manifest)
        preparation.prepare(_staged_workflow(tmp_path), execution_identity="identity", inputs=None,
                            canonical_workflow=None, input_digests={"workflow": "a" * 64})
        child = preparation.process
        assert isinstance(child, subprocess.Popen)
        assert child.poll() is None
        preparation.close()
        assert child.poll() is not None
