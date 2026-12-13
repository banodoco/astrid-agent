"""CS-9 (engine_deps lane): the composed run with the real pinned CPU node.

The toolkit-owned points document, installed from its own source beside the
CS-11 NKD receipt, is fed to the installed curve action's existing ``points``
input on the pinned CPU ComfyUI (6bfaacc) and NKD node (c157722a), exactly as
CS-4's ``test_media_curve`` runs it. The settled WAV then fills the other
toolkit's recipe, which H3 lowers through its one compiler. Controller side;
worker custody stays a claim on Plan 116 P1-C1..C3. Runs only on the hosted
engine_deps job (ASTRID_H3_TESTKIT_ENGINE, CPU torch wheels).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import time

import pytest

from astrid.core.execution.generic_host import GenericPackHost
from tests.core.execution.test_generic_host_child_bridge_d18 import world, digest  # noqa: F401
from tests.packs.h3_nkd_steering.test_composed_toolkits import (
    CONTINUE, POINTS, RECIPE, SOURCE, TOOLKITS, compile_recipe, install_toolkits,
    installed_points, isolated, media, toolkit_mirror,  # noqa: F401
)
from tests.packs.h3_nkd_steering.test_media_curve import (
    ACTION, CHILD, CORE, NKD_REV, _bytes, _claim, _cpu_server, _execute, _install,
    _outputs, _prepare_cpu_dependencies,
)

pytestmark = pytest.mark.engine_deps


@pytest.mark.timeout(900)
def test_toolkit_points_drive_pinned_cpu_curve_into_toolkit_recipe(
        world, isolated, media, tmp_path, monkeypatch):
    engine = _prepare_cpu_dependencies(tmp_path)
    monkeypatch.setattr(world.client, "health", lambda **kwargs: world.service.health())
    nkd = _install(tmp_path)
    install_toolkits(toolkit_mirror(tmp_path), TOOLKITS)
    points = installed_points()
    roots = [nkd, CORE / "h3_av", CORE / "vibecomfy"]
    attempt_root = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=roots, client=world.client, executor_id="worker",
                           max_concurrency=2, attempt_root=attempt_root)
    host.discover()
    assert host.capabilities[ACTION].source_root == nkd.resolve()
    # Toolkits are data only: they add no action capability.
    assert not [cid for cid in host.capabilities if cid.split(".", 1)[0] in TOOLKITS]
    host.admit("executor", ACTION)
    for cid in (ACTION, CHILD):
        world.service.register_capability({"capability_id": cid,
            "definition_digest": host.capabilities[cid].capability_digest})
    world.service.register_executor({"executor_id": "worker", "capabilities": [ACTION, CHILD],
                                     "max_concurrency": 2}, idempotency_key="cs9-register")
    points_bytes = points.read_bytes()
    points_id = digest(points_bytes)
    world.service.ingest(world.project, points_bytes, media_type="application/json",
                         original_name=points.name, idempotency_key="cs9-points")
    descriptor = {"object_id": points_id, "digest": points_id, "filename": points.name}
    policy = {"capabilities": [{"capability_id": CHILD,
                                "capability_digest": host.capabilities[CHILD].capability_digest}],
              "targets": [{"kind": "default"}], "input_object_ids": [points_id],
              "limits": {"max_children": 1, "max_active_children": 1,
                         "max_derived_objects": 8, "max_derived_bytes": 8 * 1024 * 1024,
                         "max_child_inputs": 8, "max_child_bytes": 8 * 1024 * 1024}}
    with _cpu_server(engine, tmp_path / "comfy") as (url, node):
        world.service.create_task({"project": world.project, "capability_id": ACTION,
            "capability_digest": host.capabilities[ACTION].capability_digest,
            "input_object_ids": [points_id], "spec": {"inputs": {"mode": "W", "length": 1,
                "fps": 24, "strength": .5, "offset": 0, "points": descriptor, "comfy_url": url}},
            "child_delegation": policy, "idempotency_key": "cs9-parent"}, enforce_readiness=True)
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
        doc = json.loads(_bytes(world, provenance))
        assert doc["node_commit"] == NKD_REV and doc["node"] == "NKDEventCurveAudio"
        assert doc["curve"]["points"] == json.loads(points_bytes)["points"]
        assert doc["curve"]["source_sha256"] == points_id.removeprefix("sha256:")
        assert doc["audio"] == {"sample_rate": 32000, "samples": 32000, "channels": 2}
        wav = tmp_path / "curve.wav"
        wav.write_bytes(_bytes(world, audio))

    # The settled curve WAV fills the other toolkit's recipe; H3 lowers it.
    shot = [*SOURCE, {"use": "layout", "media": "cue", "at": 48}]
    request, seen = compile_recipe(RECIPE, CONTINUE, shot, {**media, "cue": str(wav)},
                                   tmp_path, monkeypatch, "engine")
    assert "continuation" not in request
    guide, = seen["view"]["guides"]
    assert (guide["status"], guide["resolved_frame"], guide["source_range"]) == ("soft", 48, [0, 48000])
    assert not {row["class_type"] for row in seen["graph"].values()} & {"NKDEventCurveAudio", "NKDMiniMaxGuides"}
    print(json.dumps({"toolkit": POINTS, "points_digest": points_id, "wav_digest": audio["digest"],
                      "parent_task": parent_id, "child_task": child_id, "node_commit": NKD_REV,
                      "recipe_job_digest": seen["view"]["job_digest"]}, sort_keys=True))
