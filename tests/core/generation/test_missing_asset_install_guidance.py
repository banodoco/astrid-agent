"""Missing-node and missing-model fixtures prove the install action to take.

A download plan blocked by a missing node, and a listing row blocked by a
missing model or node on the attached ComfyUI, must name the concrete action:
install a named custom node pack (its repository and clone commands) in
custom_nodes and restart, update ComfyUI for a core node, or put a named
model file in its named folder on your ComfyUI, then retry. Generic advice
("install them", "provide the required nodes and models") is not enough.
"""
from __future__ import annotations

import pytest
from vibecomfy.node_packs import CustomNodePack
from vibecomfy.workflow import VibeNode, VibeWorkflow, WorkflowSource

from astrid.core.generation import asset_gaps, entries, listing
from astrid.core.generation.asset_gaps import AttachedDownloadRefused, plan_attached_model_download
from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient
from astrid.core.generation.preflight import GenerationReadinessError
from astrid.core.model_catalog.registry import ModelRegistry
from tests.core.generation.backends.test_comfy_model_resolution import target_info

URL = "http://127.0.0.1:8188"
FAKE_PACK = CustomNodePack(
    name="ComfyUI-Fake", repo="https://github.com/example/ComfyUI-Fake.git",
    classes=frozenset({"VAELoader"}),
)
ENTRY = "qwen-image-2.1-turbo"
FILES = {
    "UNETLoader": ("unet_name", "qwen_image_2.1_turbo_int8_convrot.safetensors"),
    "CLIPLoader": ("clip_name", "qwen3vl_8b_int8_convrot.safetensors"),
    "VAELoader": ("vae_name", "qwen_image_2.1_vae_bf16.safetensors"),
}
FOLDER_FOR = {"UNETLoader": "diffusion_models", "CLIPLoader": "text_encoders", "VAELoader": "vae"}


@pytest.fixture
def fake_pack(monkeypatch):
    """Only VAELoader comes from a locked custom pack; every other loader is core."""
    def resolve(class_types, *, lockfile_path=None):
        return [FAKE_PACK] if set(class_types) & FAKE_PACK.classes else []

    monkeypatch.setattr("vibecomfy.node_packs.resolve_node_packs", resolve)


def _empty_choice_schema():
    schema = target_info("t2i", vaes=(), unets=())
    for cls, (field, _name) in FILES.items():
        schema[cls]["input"]["required"][field] = [[]]
    return schema


def _folders(tmp_path):
    root = tmp_path / "ComfyUI" / "models"
    folders = {}
    for key in ("diffusion_models", "text_encoders", "vae"):
        (root / key).mkdir(parents=True)
        folders[key] = [str(root / key)]
    return root, folders


def _serve_folders(monkeypatch, folders):
    def request_json(self, path, payload=None, **_):
        if path == "/internal/folder_paths":
            return folders
        raise AssertionError(f"unexpected target operation: {path}")

    monkeypatch.setattr(ComfyTargetClient, "request_json", request_json)


# --- Missing node: the attached download plan refuses before writing anything ---

def test_download_plan_missing_nodes_names_pack_clone_and_core_update(monkeypatch, fake_pack):
    def request_json(self, path, payload=None, **_):
        if path == "/object_info":
            return {}  # none of z-image's loader nodes are on this ComfyUI
        raise AssertionError(f"unexpected target operation: {path}")

    monkeypatch.setattr(ComfyTargetClient, "request_json", request_json)
    client = ComfyTargetClient(ComfyTarget(URL, "attached"))
    with pytest.raises(AttachedDownloadRefused) as caught:
        plan_attached_model_download(client, "z-image", "t2i", sources={})
    assert caught.value.code == "missing_node"
    text = str(caught.value)
    # Custom-pack node: where it comes from and the exact install commands.
    assert "VAELoader" in text and "ComfyUI-Fake" in text
    assert "https://github.com/example/ComfyUI-Fake.git" in text
    assert "git clone https://github.com/example/ComfyUI-Fake.git" in text
    assert "custom_nodes" in text and "restart ComfyUI yourself" in text
    # The missing_node_pack code maps each node to its next install action:
    # a core node (no pack) to updating ComfyUI, a packed node to cloning
    # its pack. Assert the code-to-action mapping, not the exact sentence.
    readiness = asset_gaps.attached_asset_readiness(
        "z-image", nodes=["CLIPLoader", "UNETLoader", "VAELoader"])
    by_node = {issue["details"]["node"]: issue for issue in readiness["issues"]}
    assert set(by_node) == {"CLIPLoader", "UNETLoader", "VAELoader"}
    assert all(issue["code"] == "missing_node_pack" for issue in readiness["issues"])
    for node in ("CLIPLoader", "UNETLoader"):
        assert by_node[node]["details"]["pack"] is None
        assert "update ComfyUI" in by_node[node]["message"]
        assert node in text  # the refusal names the node whose update is needed
    assert by_node["VAELoader"]["details"]["pack"] == "ComfyUI-Fake"
    clone = by_node["VAELoader"]["details"]["commands"][0]
    assert clone[:3] == ["git", "clone", FAKE_PACK.repo]
    assert text.endswith("Nothing was downloaded.")
    assert "align" not in text


# --- Missing model: listing rows name the file and the folder it belongs in ---

def test_listing_missing_models_fix_names_each_file_and_folder(monkeypatch, tmp_path):
    registry = ModelRegistry.load_default()
    _entry, mode = registry.get_by_mode(ENTRY, "t2i")
    spec = mode.backends.get("local")
    root, folders = _folders(tmp_path)
    _serve_folders(monkeypatch, folders)
    schema = _empty_choice_schema()
    client = listing._InventoryClient(ComfyTarget(URL, "attached"), schema)
    row = {"id": ENTRY, "source": "catalog", "mode": "t2i", "template": spec.template}
    result = listing._local_readiness(row, registry, client.target, schema, client)
    assert result["ready"] is False
    assert result["reason"] == "required models missing or ambiguous"
    assert result["missing_roles"] == ["diffusion", "text_encoder", "vae"]
    fix = result["fix"]
    for cls, (_field, name) in FILES.items():
        assert name in fix
        assert str(root / FOLDER_FOR[cls]) in fix
    assert "Put " in fix and "then retry" in fix
    assert "align" not in fix


def test_ready_template_missing_node_fix_names_update_action(monkeypatch, tmp_path, fake_pack):
    registry = ModelRegistry.load_default()
    root, folders = _folders(tmp_path)
    _serve_folders(monkeypatch, folders)
    schema = _empty_choice_schema()
    del schema["VAELoader"]  # the catalog VAE loader node itself is absent
    client = listing._InventoryClient(ComfyTarget(URL, "attached"), schema)
    row = {"id": ENTRY, "source": "ready-template", "registry_id": ENTRY, "mode": "t2i"}
    result = listing._local_readiness(row, registry, client.target, schema, client)
    assert result["ready"] is False
    assert result["reason"] == "required models missing or ambiguous"
    fix = result["fix"]
    assert "VAELoader" in fix and "ComfyUI-Fake" in fix
    assert "https://github.com/example/ComfyUI-Fake.git" in fix
    assert "git clone" in fix and "restart ComfyUI yourself" in fix
    assert "align" not in fix


def test_user_entry_fix_names_every_missing_node_and_model(monkeypatch, tmp_path):
    workflow = VibeWorkflow("entry", WorkflowSource("entry"))
    workflow.nodes["1"] = VibeNode("1", "UNETLoader", inputs={"unet_name": "chosen.safetensors"})
    workflow.nodes["2"] = VibeNode("2", "AstridDefinitelyMissingNode")
    entry = {"id": "mine", "kind": "image", "modes": ["t2i"], "bundle": str(tmp_path / "workflow.py"),
             "needs": [{"role": "diffusion_model", "class_type": "UNETLoader", "field": "unet_name",
                        "value": "chosen.safetensors"}], "binds": {}, "defaults": {}}
    monkeypatch.setattr(entries, "user_entries", lambda: [entry])
    monkeypatch.setattr("astrid.packs.vibecomfy.production_engine.load_workflow_path",
                        lambda *args, **kwargs: type("Loaded", (), {
                            "resolved": type("Resolved", (), {"workflow": workflow})})())
    row = dict(id="mine", source="user-entry", template=entry["bundle"], mode="t2i", reason="")
    target = ComfyTarget(URL, "attached")
    schema = {"UNETLoader": {"input": {"required": {"unet_name": [["other.safetensors"]]}}}}
    result = listing._local_readiness(row, ModelRegistry([]), target, schema)
    assert not result["ready"]
    assert "AstridDefinitelyMissingNode" in result["reason"]
    fix = result["fix"]
    # Each error code maps to its next install action, and the fix names the
    # target of every coded action: install the missing node on the target,
    # or supply the missing model file for its loader field. Assert the
    # code-to-action mapping, not the exact sentence.
    with pytest.raises(GenerationReadinessError) as caught:
        entries.target_schema(entry, workflow, listing._InventoryClient(target, schema))
    coded = {
        (issue["code"],
         issue["details"]["node"] if issue["code"] == "missing_node_pack" else issue["details"]["model"])
        for issue in caught.value.readiness["issues"]
    }
    assert ("missing_node_pack", "AstridDefinitelyMissingNode") in coded
    assert ("missing_model", "chosen.safetensors") in coded
    for code, action_target in coded:
        assert action_target in fix, code
    assert "UNETLoader.unet_name" in fix
