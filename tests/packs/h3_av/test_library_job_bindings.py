"""CS-17: path-free contribution admission and the CPU worker's typed input."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import wave

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest
from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import (
    host_provider_inputs, snapshot_for_job, thaw,
)
from astrid.packs.h3_av.shared.generation import LIMITS, native_runtime_requirements
from astrid.packs.h3_av.shared.prepare import (
    _native_host_lock_identity, _native_model_pins, _native_workflow_sources, prepare_request,
)
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.vibecomfy.actions.run.run import _stage_managed_asset_manifest
from tests.core.pack.test_transaction import Repository, accepted_refresh, install
from tests.packs.h3_av.test_socket_assembly import _api, _socket_provider
from tests.fixtures.h3_testkit import palette_nodes
from tests.packs.toy_library.test_library_intent import _fields


@pytest.fixture
def toy_inputs(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    repo = Repository(tmp_path / "source")
    shutil.copyfile(palette_nodes.__file__, repo.work / "nodes.py")
    pin = repo.publish()
    repo.write_pack("toy_library", "palette bytes", dependencies=("h3_av",))
    pack = repo.work / "packs/toy_library"
    data = (pack / "payload.txt").read_bytes()
    fields = _fields(hashlib.sha256(data).hexdigest())
    fields["entries"]["sample"]["metadata"]["asset_type"] = "PALETTE"
    declaration = pack / "extensions/h3_av.library/sample.yaml"
    declaration.parent.mkdir(parents=True)
    declaration.write_text(yaml.safe_dump({"api": 1, "summary": "A test palette.",
        "example": "Choose a palette.", "version": "1.0.0", "status": "experimental",
        "effects": "none", **fields}))
    manifest = yaml.safe_load((pack / "pack.yaml").read_text())
    manifest["resources"] = [{"kind": "asset", "path": "payload.txt"},
                             {"kind": "extension", "path": "extensions/h3_av.library/sample.yaml"}]
    (pack / "pack.yaml").write_text(yaml.safe_dump(manifest))
    repo.publish()
    collection = Path.home() / "Astrid/packs"
    result = install(repo, collection, packs={"toy_library": "packs/toy_library"},
                     expected_digests={"toy_library": pack_digest(pack)},
                     consent=lambda _preview: True, refresh=accepted_refresh)
    host = host_provider_inputs(comfyui_facts(ExtensionRegistry().load()))
    provider = _socket_provider("model")
    fields = thaw(provider.fields)
    fields["ports"].update(sample="PALETTE", curve="AUDIO")
    fields["parameters_schema"]["properties"].update(sample={}, curve={})
    row = fields["lowerings"][0]
    fields["nodes"][0]["classes"].append("ToyPaletteLoader")
    fields["nodes"][0]["commit"] = row["node"]["commit"] = pin
    row["inputs"]["sample"] = {"admitted_asset": "sample", "expected_type": "PALETTE",
        "loader": {**row["node"], "class": "ToyPaletteLoader", "input": "file", "output": "palette"}}
    row["inputs"]["curve"] = {"audio_occurrence": "curve"}
    from astrid.packs.h3_av.shared import engine_facts
    native = engine_facts.facts()
    sources = {**native.custom_node_sources(), "toy-nodes": SimpleNamespace(
        repository=row["node"]["repository"], revision=pin)}
    monkeypatch.setattr(engine_facts, "_FACTS", replace(native, custom_node_sources=lambda: sources))
    inputs = replace(host, contributions=(replace(provider, fields=fields),), selected=(provider.id,),
        parameters={provider.id: {"sample": {"contribution": "toy_library.sample", "entry": "sample"},
                                  "curve": {"occurrence": "sound"}}})
    return SimpleNamespace(inputs=inputs, repo=repo, collection=collection, root=result.paths["toy_library"])


def _audio_job(root):
    path = root / "sound.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(b"".join(frame.to_bytes(2, "little") * 2000 for frame in range(72)))
    request = normalize_request({"version": 2, "duration": 2, "prompt": "A sound.",
        "output": {"size": [64, 64]}, "settings": {"turbo": {"enabled": False}},
        "media": [{"id": "sound", "asset": "track", "modality": "audio", "role": "reference",
                   "range": [0.5, 2.5]}]})
    return prepare_request(request, asset_map={"track": str(path)})


def _admit(prepared, inputs, root):
    assets = list(prepared["assets"])
    job = dict(prepared["job"])
    def retain(name, data, receipt):
        path = root / name
        path.write_bytes(data)
        assets.append({"asset": name, "status": "resolved", "path": str(path),
                       "size": receipt["size"], "sha256": receipt["sha256"]})
    models = _native_model_pins(job)
    snapshot = snapshot_for_job(LIMITS, job, inputs,
        occurrence_bindings=prepared["occurrence_bindings"], prepared_assets=assets, retain=retain,
        native_models=models, native_runtime=native_runtime_requirements(),
        native_workflow_sources=_native_workflow_sources(job),
        native_host_lock_identity=_native_host_lock_identity(models))
    job["contribution_snapshot"] = {"document": snapshot.as_dict(), "digest": snapshot.digest}
    bindings = {"assets": assets, "occurrence_bindings": prepared["occurrence_bindings"],
                "request_digest": prepared["request_digest"]}
    return job, bindings


def test_installed_library_and_audio_reach_typed_worker_inputs(tmp_path, toy_inputs):
    prepared = _audio_job(tmp_path)
    unselected = replace(toy_inputs.inputs, selected=(), parameters={})
    baseline = _admit(prepared, unselected, tmp_path)[0]
    job, bindings = _admit(prepared, toy_inputs.inputs, tmp_path)
    install(toy_inputs.repo, toy_inputs.collection, packs={}, remove=("toy_library",), refresh=accepted_refresh)
    removed = host_provider_inputs(comfyui_facts(ExtensionRegistry().load()))
    assert not removed.libraries
    assert _admit(prepared, replace(unselected, libraries=removed.libraries), tmp_path)[0] == baseline
    with pytest.raises(ValueError, match="unavailable|absent"):
        _admit(prepared, toy_inputs.inputs, tmp_path)
    compiled = compile_job(job, bindings, tmp_path / "out")
    graph = _api(compiled)
    archive = compiled["managed_assets"]
    staged = _stage_managed_asset_manifest(archive["path"], readiness_profile=None, output_root=tmp_path)
    model = next(row for row in graph.values() if row["class_type"] == "FixtureModel")
    loader_id, port = model["inputs"]["sample"]
    assert port == 0 and graph[loader_id]["class_type"] == "ToyPaletteLoader"
    member = graph[loader_id]["inputs"]["file"]
    assert member == Path(member).name == staged.bindings[loader_id]
    provider = toy_inputs.inputs.contributions[0]
    pin = provider.fields["nodes"][0]["commit"]
    source = subprocess.check_output(["git", "-C", str(toy_inputs.repo.work), "show", f"{pin}:nodes.py"])
    assert source == Path(palette_nodes.__file__).read_bytes()
    nodes = palette_nodes.NODE_CLASS_MAPPINGS
    loader = nodes[graph[loader_id]["class_type"]](tmp_path / "engine-input")
    handle, = loader.load(**graph[loader_id]["inputs"])
    result, = nodes[model["class_type"]]().apply("cpu-model", handle, model["inputs"]["amount"])
    assert result["palette"] == b"palette bytes"
    receipts = {row["binding"]: row for row in staged.manifest["assets"]}
    assert receipts[loader_id]["binding_type"] == "PALETTE"
    audio_id, port = model["inputs"]["curve"]
    assert graph[audio_id]["class_type"] == "LoadAudio" and port == 0
    assert receipts[audio_id]["binding_type"] == "AUDIO"
    with wave.open(str(tmp_path / "engine-input" / graph[audio_id]["inputs"]["audio"])) as stream:
        frame_map = compiled["socket_assembly"]["frame_map"]
        assert stream.getframerate() == 48000 and stream.getnframes() == len(frame_map) * 2000
        for frame in frame_map:
            expected = frame + 12 if frame < 48 else 0
            assert stream.readframes(2000) == expected.to_bytes(2, "little") * 2000
    # The worker must compare type with the independently retained input identity even
    # when all byte identities agree, before it constructs an engine preparation.
    from astrid.core.generation.local_job import JobInputError
    from astrid.packs.vibecomfy import local_job, production_engine
    from astrid.packs.vibecomfy.asset_manifest import execution_asset_identity
    workflow = Path(compiled["workflow"]["workflow.py"]["path"])
    identity = production_engine.loaded_workflow_execution_identity(
        production_engine.load_workflow_path(workflow, tmp_path / "load"))
    expected_assets = {name: execution_asset_identity(record) for name, record in receipts.items()}
    expected_assets[loader_id]["binding_type"] = "CURVE"
    expected = {"managed_assets": expected_assets,
                "workflow_inputs": {k: v for k, v in compiled["workflow_inputs"].items() if k not in receipts}}
    with pytest.raises(JobInputError, match="selected execution inputs differ from admitted compilation"):
        local_job.run_owned_action(workflow, tmp_path / "type-change", task_identity="toy-task",
            attempt_identity="toy-attempt", align="check", managed_assets=archive["path"],
            expected_execution_identity=identity, expected_execution_inputs=json.dumps(expected))



def test_invalid_selections_refuse_during_job_admission(tmp_path, toy_inputs):
    prepared = _audio_job(tmp_path)
    inputs = toy_inputs.inputs
    provider, = inputs.contributions
    reference = {"contribution": "toy_library.sample", "entry": "sample"}
    def selected(parameters, **overrides):
        return replace(inputs, parameters={provider.id: parameters}, **overrides)

    library, = inputs.libraries
    for selection, message in (
        (selected({"sample": "payload.txt"}), "contribution ID and entry ID"),
        (selected({"sample": {**reference, "path": "/tmp/payload"}}), "contribution ID and entry ID"),
        (selected({"sample": {**reference, "entry": "payload.txt"}}), "contribution ID and entry ID"),
        (selected({"sample": {**reference, "entry": "absent"}}), "absent or has the wrong"),
        (selected({"sample": reference}, libraries=()), "absent or ambiguous"),
        (selected({"sample": reference}, libraries=(library, library)), "absent or ambiguous"),
        (selected({"sample": reference, "curve": {"occurrence": "absent"}}), "audio occurrence is absent"),
        (selected({"sample": reference, "curve": "sound.wav"}), "explicit audio occurrence"),
    ):
        with pytest.raises(ValueError, match=message):
            _admit(prepared, selection, tmp_path)
    stale = thaw(library)
    stale["provenance"]["group_identity"]["committedRevision"] += 1
    with pytest.raises(ValueError, match="admission changed"):
        _admit(prepared, selected({"sample": reference}, libraries=(stale,)), tmp_path)
    wrong = thaw(library)
    wrong["fields"]["entries"]["sample"]["metadata"]["asset_type"] = "CURVE"
    with pytest.raises(ValueError, match="wrong asset type"):
        _admit(prepared, selected({"sample": reference}, libraries=(wrong,)), tmp_path)
    stale = thaw(library)
    stale["provenance"]["digest"] = "0" * 12
    with pytest.raises(ValueError, match="admission changed"):
        _admit(prepared, selected({"sample": reference}, libraries=(stale,)), tmp_path)
    loop = _socket_provider("loop")
    with pytest.raises(ValueError, match="loop with its own arrangement"):
        _admit(prepared, replace(inputs, contributions=(provider, loop), selected=(provider.id, loop.id)), tmp_path)
    job, bindings = _admit(prepared, inputs, tmp_path)
    bound = next(asset for asset in bindings["assets"] if asset["asset"].startswith("provider_asset_"))
    Path(bound["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed after preparation|admitted asset"):
        compile_job(job, bindings, tmp_path / "changed")
    (toy_inputs.root / "payload.txt").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="admission changed|unavailable"):
        _admit(prepared, inputs, tmp_path)
