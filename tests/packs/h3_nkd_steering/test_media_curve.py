"""CS-4: execute the installed companion through the real CPU Comfy node.

The existing D18 disposable Runtime transport is the only fixture boundary.
Both actions run as registered pack workers; the Comfy server executes the
real pinned node, without model weights, a GPU, or a replacement executor.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from importlib.metadata import PackageNotFoundError, version
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import wave

import pytest

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import install_group
from tests.core.execution.test_generic_host_child_bridge_d18 import world, digest, resource
from tests.core.pack.test_transaction import Repository, accepted_refresh

pytestmark = pytest.mark.engine_deps
ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests/fixtures/h3_nkd_package"
PACK = FIXTURE / "h3_nkd_steering"
CORE = ROOT / "astrid/packs"
ACTION = "h3_nkd_steering.media_curve"
CHILD = "vibecomfy.run"
VIBE_REV = "9d176376d809e08d4208d1521c205dc69696c92f"
NKD_REV = "c157722a2b484d80dee6b6d3f166c90d9ec197b8"
COMFY_REV = "6bfaacc67c2103481e5f0c84d75257cd0581d86a"


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def _clean_pin(path, revision):
    assert _git(path, "rev-parse", "HEAD") == revision
    assert _git(path, "status", "--porcelain", "--untracked-files=no") == ""


def _pip(*args):
    # This is the disposable engine_deps interpreter, not an installed user
    # environment. Acquire only the pinned engine's test dependencies.
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                    "--no-input", *map(str, args)], check=True, timeout=360)


def _prepare_cpu_dependencies(tmp_path):
    engine = Path(os.environ["ASTRID_H3_TESTKIT_ENGINE"]).resolve()
    vibe = Path(os.environ["ASTRID_VIBECOMFY_CHECKOUT"]).resolve()
    _clean_pin(engine, COMFY_REV)
    _clean_pin(vibe, VIBE_REV)
    # The engine_deps setup uses a source checkout on PYTHONPATH. A real pack
    # install needs its distribution metadata too, not synthetic version facts.
    try:
        version("vibecomfy")
    except PackageNotFoundError:
        _pip("-e", vibe)
    import vibecomfy
    import torch

    assert Path(vibecomfy.__file__).resolve().is_relative_to(vibe)
    assert version("vibecomfy") == "2.8.0"
    assert torch.version.cuda is None and os.environ["CUDA_VISIBLE_DEVICES"] == ""
    try:
        audio_version = version("torchaudio")
    except PackageNotFoundError:
        audio_version = None
    if audio_version != "2.10.0+cpu":
        _pip("--index-url", "https://download.pytorch.org/whl/cpu", "torchaudio==2.10.0+cpu")
    # Full CPU server, unlike the tiny sampler probe, needs Comfy's HTTP/audio
    # dependencies. Keep every already-pinned engine package fixed.
    pins = json.loads((CORE / "h3_av/testkit/engine.json").read_text())["packages"]
    constraints = tmp_path / "engine-constraints.txt"
    constraints.write_text("".join(f"{key}=={value}\n" for key, value in {
        **pins, "torchaudio": "2.10.0+cpu"}.items()), encoding="utf-8")
    _pip("-c", constraints, "-r", engine / "requirements.txt")
    for key, value in pins.items():
        assert version(key) == value
    assert version("torchaudio") == "2.10.0+cpu"
    _clean_pin(engine, COMFY_REV)
    _clean_pin(vibe, VIBE_REV)
    return engine


def _read(url, route):
    with urllib.request.urlopen(url + route, timeout=4) as response:
        return json.load(response)


@contextmanager
def _cpu_server(engine, root):
    root.mkdir()
    node = root / "custom_nodes" / "ComfyUI-NKD-Basic-Tools"
    node.mkdir(parents=True)
    pin = json.loads((PACK / "node-source.json").read_text())
    assert pin["commit"] == NKD_REV
    assert pin["repository"] == "https://github.com/Nekodificador/ComfyUI-NKD-Basic-Tools.git"
    _git(node, "init", "-q")
    _git(node, "fetch", "--depth=1", pin["repository"], NKD_REV)
    _git(node, "checkout", "--detach", "FETCH_HEAD")
    _clean_pin(node, NKD_REV)
    # Only the selected pinned custom-node package is loaded.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    log = root / "comfy.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [sys.executable, str(engine / "main.py"), "--cpu", "--listen", "127.0.0.1",
             "--port", str(port), "--base-directory", str(root), "--disable-auto-launch",
             "--disable-all-custom-nodes", "--whitelist-custom-nodes", node.name,
             "--database-url", "sqlite:///:memory:"],
            cwd=engine, stdout=stream, stderr=subprocess.STDOUT,
            # PYTHONSAFEPATH remains enabled: explicitly select the verified
            # checkout, rather than relying on implicit script-directory imports.
            env={**os.environ, "CUDA_VISIBLE_DEVICES": "", "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": os.pathsep.join((str(engine), os.environ["ASTRID_VIBECOMFY_CHECKOUT"]))},
        )
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    schema = _read(url, "/object_info/NKDEventCurveAudio")
                    if "NKDEventCurveAudio" in schema:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(.5)
            else:
                pytest.fail("Pinned CPU Comfy/NKD did not become ready:\n" + log.read_text(errors="replace")[-16000:])
            assert "SaveAudio" in _read(url, "/object_info/SaveAudio")
            devices = _read(url, "/system_stats")["devices"]
            assert devices and all(str(row["type"]).lower() == "cpu" for row in devices), devices
            yield url, node
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            _clean_pin(node, NKD_REV)


def _install(tmp_path):
    receipt = json.loads((FIXTURE / "source.json").read_text())
    assert receipt["commit"] == "fb65468aaff918b06f45254ec78b8c71ff3580b2"
    assert {p.relative_to(PACK).as_posix() for p in PACK.rglob("*") if p.is_file()} == set(receipt["blobs"])
    for filename, sha in receipt["blobs"].items():
        data = (PACK / filename).read_bytes()
        assert hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == sha
    mirror = Repository(tmp_path / "poms-mirror")
    shutil.copytree(PACK, mirror.work / "packs" / PACK.name)
    mirror.publish()
    result = install_group(source=mirror.bare, revision=mirror.commit,
                           packs_root=Path.home() / "Astrid/packs",
                           python_packages={"vibecomfy": version("vibecomfy")},
                           packs={PACK.name: "packs/" + PACK.name},
                           expected_digests={PACK.name: pack_digest(PACK)},
                           consent=lambda preview: True, refresh=accepted_refresh)
    installed = result.paths[PACK.name]
    assert installed.resolve() != PACK.resolve()
    assert read_pin(installed / "PIN")["commit"] == mirror.commit
    assert pack_digest(installed) == pack_digest(PACK)
    return installed


def _claim(world, capability):
    with world.lock:
        body = {"executor_id": "worker", "capability_ids": [capability], "runtime_epoch": 1}
        queued = world.service.store.conn.execute(
            "SELECT id FROM tasks WHERE capability=? AND status='queued' LIMIT 1", (capability,)).fetchone()
        if queued is not None:
            target = world.service.store.effective_execution_target(queued["id"])
            if target is not None:
                body["target"] = target
        claim = world.service.claim_next(body, idempotency_key="cs4-claim-" + str(time.monotonic_ns()),
                                         identity=world.identity)
    if not claim:
        return None
    world.client._attempt_runtime_epochs[claim["attempt_id"]] = claim["runtime_epoch"]
    task = world.service.task(claim["task_id"])["task"]
    task.update(runtime_epoch=claim["runtime_epoch"], fence=claim["fence"], project_id=world.project,
                spec=claim["spec"], input_object_ids=claim["input_object_ids"],
                execution_binding=claim.get("execution_binding"), lease_id=claim["lease_id"], executor_id="worker")
    return claim, task


def _execute(host, claimed):
    claim, task = claimed
    return host.run_task(task, lease_token=claim["lease_id"],
                         attempt_id=claim["attempt_id"], fence=claim["fence"])


def _outputs(world, task):
    rows, cursor = world.client.generated.list_managed_outputs(task)
    assert cursor is None
    return [resource(row) for row in rows]


def _bytes(world, row):
    data = world.service.cas.path_for(row["digest"].removeprefix("sha256:")).read_bytes()
    assert digest(data) == row["digest"] and len(data) == row["size"]
    return data


@pytest.mark.timeout(900)
def test_independently_installed_action_executes_pinned_cpu_curve(world, tmp_path, monkeypatch):
    engine = _prepare_cpu_dependencies(tmp_path)
    # The D18 fixture's direct Runtime service supplies the real epoch, since
    # it has no HTTP daemon health identity; no action/engine path is mocked.
    monkeypatch.setattr(world.client, "health", lambda **kwargs: world.service.health())
    roots = [CORE / "h3_av", CORE / "vibecomfy"]
    absent = GenericPackHost(pack_roots=roots, client=world.client)
    absent.discover()
    assert ACTION not in absent.capabilities
    installed = _install(tmp_path)
    roots = [installed, *roots]
    attempt_root = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=roots, client=world.client, executor_id="worker",
                           max_concurrency=2, attempt_root=attempt_root)
    host.discover()
    assert {ACTION, CHILD} <= set(host.capabilities)
    assert host.capabilities[ACTION].source_root == installed.resolve()
    host.admit("executor", ACTION)
    for cid in (ACTION, CHILD):
        world.service.register_capability({"capability_id": cid,
            "definition_digest": host.capabilities[cid].capability_digest})
    world.service.register_executor({"executor_id": "worker", "capabilities": [ACTION, CHILD],
                                     "max_concurrency": 2}, idempotency_key="cs4-register")
    points = [[0, 0], [.2, 0], [.35, .8, True], [.65, .8, True], [.8, 0], [1, 0]]
    points_bytes = json.dumps({"points": points}, sort_keys=True).encode()
    points_id = digest(points_bytes)
    world.service.ingest(world.project, points_bytes, media_type="application/json",
                         original_name="points.json", idempotency_key="cs4-points")
    descriptor = {"object_id": points_id, "digest": points_id, "filename": "points.json"}
    policy = {"capabilities": [{"capability_id": CHILD,
                                "capability_digest": host.capabilities[CHILD].capability_digest}],
              "targets": [{"kind": "default"}], "input_object_ids": [points_id],
              "limits": {"max_children": 1, "max_active_children": 1,
                         "max_derived_objects": 8, "max_derived_bytes": 8 * 1024 * 1024,
                         "max_child_inputs": 8, "max_child_bytes": 8 * 1024 * 1024}}
    with _cpu_server(engine, tmp_path / "comfy") as (url, node):
        world.service.create_task({"project": world.project, "capability_id": ACTION,
            "capability_digest": host.capabilities[ACTION].capability_digest,
            "input_object_ids": [points_id], "spec": {"inputs": {"mode": "W", "length": 2,
                "fps": 24, "strength": .5, "offset": 0, "points": descriptor, "comfy_url": url}},
            "child_delegation": policy, "idempotency_key": "cs4-parent"}, enforce_readiness=True)
        parent = _claim(world, ACTION)
        assert parent is not None
        worker = GenericPackHost(pack_roots=roots, client=world.client, executor_id="worker",
                                 max_concurrency=2, attempt_root=attempt_root)
        worker.discover()

        def run_child():
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                claimed = _claim(world, CHILD)
                if claimed is not None:
                    _execute(worker, claimed)
                    return claimed[0]["task_id"]
                time.sleep(.05)
            raise AssertionError("Installed curve action did not admit its VibeComfy child")

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_child)
            try:
                _execute(host, parent)
            except BaseException:
                if future.done():
                    future.result()
                raise
            child_id = future.result(timeout=90)
        parent_id = parent[0]["task_id"]
        assert world.service.task(parent_id)["task"]["status"] == "completed"
        assert world.service.task(child_id)["task"]["status"] == "completed"

        rows = _outputs(world, parent_id)
        audio, = [r for r in rows if r.get("output_port") == "audio"]
        provenance, = [r for r in rows if r.get("output_port") == "provenance"]
        assert audio["media_type"] == "audio/wav"
        wav_bytes = _bytes(world, audio)
        doc = json.loads(_bytes(world, provenance))
        assert doc["node_commit"] == _git(node, "rev-parse", "HEAD") == NKD_REV
        assert doc["node"] == "NKDEventCurveAudio" and doc["mode"] == "W"
        assert doc["curve"]["points"] == points
        assert doc["curve"]["source_sha256"] == points_id.removeprefix("sha256:")
        assert doc["wav_sha256"] == audio["digest"].removeprefix("sha256:")

        child_audio, = [r for r in _outputs(world, child_id)
                        if r.get("output_port") == "vibecomfy_run"
                        and r.get("media_type", "").startswith("audio/")]
        assert doc["child_audio_digest"] == child_audio["digest"]
        flac = tmp_path / "child.flac"
        flac.write_bytes(_bytes(world, child_audio))
        decoded = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i", str(flac),
                                           "-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "s16le", "-"])
        with wave.open(io.BytesIO(wav_bytes), "rb") as stream:
            assert (stream.getframerate(), stream.getnframes(), stream.getnchannels(),
                    stream.getsampwidth()) == (32000, 64000, 2, 2)
            pcm = stream.readframes(64000)
        assert pcm == decoded
        import numpy as np
        samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2).astype(np.float64)
        rms = lambda frames: float(np.sqrt(np.mean(frames ** 2)))
        active = rms(samples[25600:38400])
        edges = max(rms(samples[:3200]), rms(samples[-3200:]))
        assert active > 100 and active > 5 * max(edges, 1), (active, edges)
        assert doc["audio"] == {"sample_rate": 32000, "samples": 64000, "channels": 2}

        # Confirm actual server history, not a file-format stand-in or a
        # direct call of the upstream Python node outside the action graph.
        history = _read(url, "/history")
        completed = [row for row in history.values()
                     if row.get("status", {}).get("completed")]
        assert len(completed) == 1
        graph = completed[0]["prompt"][2]
        event, = [row for row in graph.values() if row["class_type"] == "NKDEventCurveAudio"]
        assert event["inputs"]["guide"] == "W Guide"
        assert event["inputs"]["length"] == 48 and event["inputs"]["fps"] == 24
        assert json.loads(event["inputs"]["curve"])["points"] == points
        assert {row["class_type"] for row in graph.values()} == {"NKDEventCurveAudio", "SaveAudio"}
        print(json.dumps({"action": ACTION, "parent_task": parent_id, "child_task": child_id,
            "node_commit": NKD_REV, "vibecomfy_commit": VIBE_REV, "comfy_commit": COMFY_REV,
            "wav_digest": audio["digest"], "child_audio_digest": child_audio["digest"],
            "samples": 64000, "sample_rate": 32000, "active_rms": active, "edge_rms": edges,
            "managed_provenance_digest": provenance["digest"]}, sort_keys=True))
