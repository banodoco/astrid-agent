"""CS-14 option A2: real CS-17 library custody, synthetic host source facts.

The stock generator is the ``steerable_motion`` snapshot host (``steerable_motion_host``).
The test graph and direct CPU loader import do NOT provision either Dials
node source, execute MAIDialRack, or constitute a CC-14 footprint receipt.
"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import wave

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation import entries
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest
from astrid.packs.vibecomfy.actions.run.run import _stage_managed_asset_manifest
from astrid.packs.vibecomfy.asset_manifest import require_asset_placement
from tests.core.pack.test_transaction import Repository, accepted_refresh, install
from tests.helpers.steerable_motion import HOST, host_dependency, import_module
from tests.packs.dials.test_dial_loader import loader

pytestmark = pytest.mark.engine_deps
FIXTURE = Path(__file__).parent / "fixtures"
RECEIPT = json.loads((FIXTURE / "source.json").read_text())
LOADER_PIN = "02b4e01a49f265da765d62a9c9d5459f64387893"
RACK_PIN = "a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c"
LOADER_REPO = "https://github.com/banodoco/poms_packs.git"
RACK_REPO = "https://github.com/matlowai/ComfyUI-Dials.git"
DIAL_INFO = {"version": 2, "description": "Synthetic calm to lively contrast",
             "negative": "calm", "positive": "lively",
             "neg": {"useful": 0.5, "overcook": 1.5},
             "pos": {"useful": 0.75, "overcook": 2.0},
             "evidence": "creator", "kind": "motion"}
REFERENCE = {"contribution": "dial_library.sample", "entry": "synthetic"}


def test_exact_owned_loader_and_rack_contract():
    assert RECEIPT["loader_source_commit"] == LOADER_PIN
    for name, blob in RECEIPT["blobs"].items():
        data = (FIXTURE / name).read_bytes()
        assert hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == blob
    source = RECEIPT["loader_source"]
    assert source["repository"] == LOADER_REPO and source["commit"] == LOADER_PIN
    assert source["subpath"] == "dials/comfy_nodes"
    assert source["git_blob"] == RECEIPT["blobs"]["loader/__init__.py"]
    assert source["status"] == "source_only_unprovisioned"
    sidecar = json.loads((FIXTURE / "rack.yaml").read_text())
    row, = sidecar["lowerings"]
    assert row["node"] == {"repository": RACK_REPO, "commit": RACK_PIN, "class": "MAIDialRack"}
    binding = row["inputs"]["dials.dial_0"]
    assert binding == {"admitted_asset": "dial_asset", "expected_type": "DIAL", "loader": {
        "repository": LOADER_REPO, "commit": LOADER_PIN, "class": "AstridDialsLoadAdmittedDial",
        "input": "file", "output": "dial"}}
    assert sidecar["ports"]["dials.dial_0"] == "DIAL"
    assert json.loads(row["inputs"]["rack"]["value"]) == [{"input": "dial_0", "strength": 1}]
    assert row["inputs"]["curve_audio"] == {"audio_occurrence": "curve"}
    assert "hold_map" not in row["inputs"]
    assert sidecar["capabilities"]["dials.rack"]["status"] == "unavailable"


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _audio_job(root, request_module):
    """A two-second mono ramp and its request, as the removed donor ``test_library_job_bindings`` built them."""
    path = root / "sound.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(b"".join(frame.to_bytes(2, "little") * 2000 for frame in range(72)))
    document = {"version": 2, "duration": 2, "prompt": "A sound.",
        "output": {"size": [64, 64]}, "settings": {"seed": 19, "turbo": {"enabled": False}},
        "media": [{"id": "sound", "asset": "track", "modality": "audio", "role": "reference",
                   "range": [0.5, 2.5]}]}
    (root / "request.json").write_text(json.dumps(document))
    return request_module.normalize_request(document), {"track": str(path)}


def _api(result):
    """The compiled graph in API form, as the removed donor ``test_socket_assembly`` read it."""
    from vibecomfy.cli_loader import load_workflow_any
    return load_workflow_any(result['workflow']['workflow.py']['path']).compile(
        'api', run_inputs=result['workflow_inputs'])


@pytest.fixture
def library_and_provider(tmp_path, steerable_motion_host):
    import torch
    from safetensors.torch import save

    host = SimpleNamespace(
        compile=import_module(steerable_motion_host, "generation.compile"),
        contributions=import_module(steerable_motion_host, "providers.contributions"),
        engine_facts=import_module(steerable_motion_host, "h3.engine_facts"),
        errors=import_module(steerable_motion_host, "generation.errors"),
        prepare=import_module(steerable_motion_host, "generation.prepare"),
        request=import_module(steerable_motion_host, "generation.request"),
    )
    repo = Repository(tmp_path / "source")
    repo.write_pack("dials", "test consumer", dependencies=(HOST,))
    consumer = repo.work / "packs/dials"
    sidecar = consumer / f"extensions/{HOST}.provider/rack.yaml"
    sidecar.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURE / "rack.yaml", sidecar)
    (consumer / "docs/templates").mkdir(parents=True)
    (consumer / "docs/SKILL.md").write_text("# Dial Rack\nFixture only.\n")
    (consumer / "docs/templates/steer-a-shot-with-a-dial.md").write_text("Fixture only.\n")
    manifest = yaml.safe_load((consumer / "pack.yaml").read_text())
    manifest["resources"] = [{"kind": "extension", "path": f"extensions/{HOST}.provider/rack.yaml"},
                             {"kind": "documentation", "path": "docs/SKILL.md"},
                             {"kind": "documentation", "path": "docs/templates/steer-a-shot-with-a-dial.md"}]
    _write_json(consumer / "pack.yaml", manifest)

    repo.write_pack("dial_library", "synthetic content only", dependencies=(HOST,))
    library = repo.work / "packs/dial_library"
    data = save({"diffusion_model.token_refiner.dials_shift": torch.tensor([0.25, -0.5], dtype=torch.bfloat16)},
                metadata={"model_family": "MiniMax H3", "name": "synthetic", "dial_info": json.dumps(DIAL_INFO)})
    (library / "synthetic.safetensors").write_bytes(data)
    declaration = {"api": 1, "summary": "Synthetic pinned dial content", "example": "Select by entry ID",
        "version": "1.0.0", "effects": "none", "status": "experimental",
        "intent": {"line": "Choose a synthetic dial", "choose_when": "A test contrast is useful",
                   "gives_up": "No trained dial or real worker claim"},
        "skill_section": "docs/SKILL.md#library", "templates": ["docs/template.md"],
        "entries": {"synthetic": {"asset": "synthetic.safetensors", "sha256": hashlib.sha256(data).hexdigest(),
                                   "license": "CC0-1.0", "metadata": {"asset_type": "DIAL", "dial_info": DIAL_INFO}}}}
    _write_json(library / f"extensions/{HOST}.library/sample.yaml", declaration)
    (library / "docs").mkdir()
    (library / "docs/SKILL.md").write_text("# Library\nSynthetic fixture.\n")
    (library / "docs/template.md").write_text("Choose synthetic.\n")
    manifest = yaml.safe_load((library / "pack.yaml").read_text())
    manifest["resources"] = [{"kind": "asset", "path": "synthetic.safetensors"},
                             {"kind": "extension", "path": f"extensions/{HOST}.library/sample.yaml"},
                             {"kind": "documentation", "path": "docs/SKILL.md"},
                             {"kind": "documentation", "path": "docs/template.md"}]
    _write_json(library / "pack.yaml", manifest)

    # Real external provider fixture bytes, not substituted provider metadata: the pinned NKD
    # companion. The retired experiments provider targets the retired point and is not installed.
    fixture_root = Path(__file__).resolve().parents[2] / "fixtures"
    preserved = {}
    for folder, name in (("nkd_package", "nkd"),):
        source_root = fixture_root / folder
        source_receipt = json.loads((source_root / "source.json").read_text())
        pack = repo.work / "packs" / name
        for relative, blob in source_receipt["blobs"].items():
            data_bytes = (source_root / name / relative).read_bytes()
            assert hashlib.sha1(f"blob {len(data_bytes)}\0".encode() + data_bytes).hexdigest() == blob
            target = pack / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data_bytes)
        preserved[name] = f"packs/{name}"
    repo.publish()

    collection = Path.home() / "Astrid/packs"
    roots = {**preserved, "dials": "packs/dials", "dial_library": "packs/dial_library"}
    def install_selected(packs, **kwargs):
        return install(repo, collection, packs=packs,
            expected_digests={key: pack_digest(repo.work / rel) for key, rel in packs.items()},
            consent=lambda _preview: True, refresh=accepted_refresh,
            **{**host_dependency(steerable_motion_host), **kwargs})
    install_selected(preserved)
    baseline = entries.describe_entry("h3", intent=True)
    normal = entries.describe_entry("h3")
    result = install_selected(roots)
    host_inputs = host.contributions.host_provider_inputs(comfyui_facts(ExtensionRegistry().load()))
    assert "dials.rack" in {p.id for p in host_inputs.contributions}
    assert len(host_inputs.libraries) == 1
    selected = replace(host_inputs, selected=("dials.rack",), parameters={"dials.rack": {
        "dial_asset": REFERENCE, "curve": {"occurrence": "sound"}}})
    return SimpleNamespace(repo=repo, collection=collection, roots=roots, preserved=preserved,
        baseline=baseline, normal=normal, inputs=selected, data=data, library=result.paths["dial_library"],
        declaration=declaration, install_selected=install_selected, host=host)


def _prepare(tmp_path, inputs, host):
    request, assets = _audio_job(tmp_path, host.request)
    return host.prepare.prepare_request(request, asset_map=assets, out_dir=tmp_path / "prepare", provider_inputs=inputs)


# The fixture and each body run several discovery passes; each one import-scans the external host.
@pytest.mark.timeout(600)
def test_dials_library_intent_removal_and_unprovisioned_typed_refusal(tmp_path, library_and_provider):
    fixture = library_and_provider
    host = fixture.host
    description = entries.describe_entry("h3", intent=True)
    items = {row["id"]: row for group in description["intent_index"] for row in group["contributions"]}
    assert items["dial_library.sample"]["library"] == fixture.declaration["entries"]
    assert items["dials.rack"]["capabilities"] == [{"kind": "dials.rack", "status": "unavailable"}]
    assert items["dial_library.sample"]["library"]["synthetic"]["metadata"]["dial_info"] == DIAL_INFO

    prepared = _prepare(tmp_path, fixture.inputs, host)
    document = prepared["job"]["contribution_snapshot"]["document"]
    receipt, = [v for v in document["asset_bindings"].values() if v["binding_type"] == "DIAL"]
    assert receipt["sha256"] == hashlib.sha256(fixture.data).hexdigest()
    assert receipt["size"] == len(fixture.data)
    assert (receipt["contribution"], receipt["entry"]) == (REFERENCE["contribution"], REFERENCE["entry"])
    assert "path" not in receipt
    assert not any(pin.repository in (LOADER_REPO, RACK_REPO) for pin in host.engine_facts.facts().custom_node_sources().values())
    output = tmp_path / "refused"
    with pytest.raises(host.errors.CompilationError, match="H3 admitted custom node sources drift") as error:
        host.compile.compile_job(prepared["job"], prepared, output)
    assert LOADER_REPO in str(error.value) and LOADER_PIN in str(error.value)
    assert not output.exists()

    # Removal reverts the real installed NKD and native intent and capability views.
    fixture.install_selected(fixture.preserved, remove=("dials", "dial_library"))
    assert entries.describe_entry("h3", intent=True) == fixture.baseline
    assert entries.describe_entry("h3") == fixture.normal


@pytest.mark.timeout(600)
def test_dials_cpu_binding_graph_and_loader_import_not_provisioning(tmp_path, monkeypatch, library_and_provider, loader):
    import folder_paths
    import torch
    from astrid.core.generation.engine_contracts import UnsupportedPlacement

    fixture = library_and_provider
    host = fixture.host
    engine_facts = host.engine_facts
    native = engine_facts.facts()
    sources = {**native.custom_node_sources(),
        "Astrid-Dials-Loader": SimpleNamespace(repository=LOADER_REPO, revision=LOADER_PIN),
        "ComfyUI-Dials": SimpleNamespace(repository=RACK_REPO, revision=RACK_PIN)}
    # Deliberately injected test-only facts, as in CS-17. This is NOT a host install receipt.
    monkeypatch.setattr(engine_facts, "_FACTS", replace(native, custom_node_sources=lambda: sources))
    prepared = _prepare(tmp_path, fixture.inputs, host)
    compiled = host.compile.compile_job(prepared["job"], prepared, tmp_path / "compiled")
    graph = _api(compiled)
    rack = next(row for row in graph.values() if row["class_type"] == "MAIDialRack")
    loader_id, port = rack["inputs"]["dials.dial_0"]
    assert port == 0 and graph[loader_id]["class_type"] == "AstridDialsLoadAdmittedDial"
    assert json.loads(rack["inputs"]["rack"]) == [{"input": "dial_0", "strength": 1}]
    assert "hold_map" not in rack["inputs"]
    archive = compiled["managed_assets"]
    with pytest.raises(UnsupportedPlacement, match="asset kind DIAL"):
        require_asset_placement("attached", archive["manifest"]["assets"])
    worker = tmp_path / "worker"
    staged = _stage_managed_asset_manifest(archive["path"], readiness_profile=None, output_root=worker)
    receipts = {row["binding"]: row for row in staged.manifest["assets"]}
    member = graph[loader_id]["inputs"]["file"]
    assert member == Path(member).name == staged.bindings[loader_id]
    assert receipts[loader_id]["binding_type"] == "DIAL"
    assert receipts[loader_id]["sha256"] == hashlib.sha256(fixture.data).hexdigest()
    node, _ = loader
    monkeypatch.setattr(folder_paths, "get_input_directory", lambda: str(worker / "engine-input"))
    dial, = node.load(member)
    assert dial["vec"].device.type == "cpu"
    assert torch.equal(dial["vec"], torch.tensor([0.25, -0.5]))
    assert (dial["target"], dial["mode"]) == ("token_refiner", "post")
    assert json.loads(dial["meta"]["dial_info"]) == DIAL_INFO
    assert (worker / "engine-input" / member).read_bytes() == fixture.data
    audio_id, audio_port = rack["inputs"]["curve_audio"]
    assert audio_port == 0 and graph[audio_id]["class_type"] == "LoadAudio"
    assert receipts[audio_id]["binding_type"] == "AUDIO"
    with wave.open(str(worker / "engine-input" / graph[audio_id]["inputs"]["audio"])) as stream:
        assert stream.getframerate() == 48000 and stream.getnchannels() == 1
        assert stream.readframes(stream.getnframes()) == b"".join(
            (frame + 12 if frame < 48 else 0).to_bytes(2, "little") * 2000
            for frame in compiled["socket_assembly"]["frame_map"])
    assert compiled["socket_assembly"]["receipt_labels"]["combination_status"] == "untested"


def test_invalid_library_selection_refuses_before_compile(tmp_path, library_and_provider):
    fixture = library_and_provider
    host = fixture.host
    for selection in ("synthetic.safetensors", {**REFERENCE, "path": "/tmp/dial"}, {**REFERENCE, "entry": "absent"}):
        inputs = replace(fixture.inputs, parameters={"dials.rack": {"dial_asset": selection}})
        with pytest.raises(ValueError, match="job parameters|absent or has the wrong"):
            _prepare(tmp_path, inputs, host)
    (fixture.library / "synthetic.safetensors").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="admission changed|unavailable"):
        _prepare(tmp_path, fixture.inputs, host)
