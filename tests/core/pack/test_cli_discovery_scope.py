import json
import os
from pathlib import Path

from astrid.core import gateway
from astrid.core.pack import discovery, loader
from astrid.packs.timeline import cli_visualize


def _fixture(tmp_path, monkeypatch):
    root = tmp_path / "packs"
    pack = root / "demo"
    pack.mkdir(parents=True)
    manifest = pack / "pack.yaml"
    manifest.write_text(json.dumps({
        "schema_version": 3, "id": "demo", "name": "Demo", "version": "1.0.0", "pack_api": "2.0",
        "documentation": {"kind": "none", "reason": "Metadata fixture."},
    }))
    monkeypatch.setattr(loader, "packs_root", lambda: root)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    return manifest


def test_render_command_reuses_discovery_and_next_command_starts_fresh(tmp_path, monkeypatch):
    manifest = _fixture(tmp_path, monkeypatch)
    calls = []
    original = loader.load_pack_manifest

    def counted(path, *args, **kwargs):
        if path == manifest:
            calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(loader, "load_pack_manifest", counted)
    def render(args):
        assert args == ["render", "main"]
        for _ in range(3):
            discovery.discover_pack_metadata(project_root=tmp_path)
        return 0
    monkeypatch.setattr(gateway._gateway_dispatch, "_dispatch_timelines", render)
    monkeypatch.setitem(gateway._gateway_dispatch._TOP_LEVEL_HANDLERS, "timelines", render)
    assert gateway.main(["timelines", "render", "main"]) == 0
    assert len(calls) == 1
    assert gateway.main(["timelines", "render", "main"]) == 0
    assert len(calls) == 2


def test_same_size_restored_mtime_edit_invalidates_scope(tmp_path, monkeypatch):
    manifest = _fixture(tmp_path, monkeypatch)
    with discovery.pack_discovery_scope():
        first = discovery.discover_pack_metadata(project_root=tmp_path)
        assert next(item.pack.name for item in first if item.id == "demo") == "Demo"
        stat = manifest.stat()
        content = manifest.read_text().replace('"Demo"', '"Dema"')
        manifest.write_text(content)
        os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        second = discovery.discover_pack_metadata(project_root=tmp_path)
        assert next(item.pack.name for item in second if item.id == "demo") == "Dema"


def test_visualize_command_reuses_discovery_and_next_command_starts_fresh(tmp_path, monkeypatch):
    manifest = _fixture(tmp_path, monkeypatch)
    calls = []
    original = loader.load_pack_manifest

    def counted(path, *args, **kwargs):
        if path == manifest:
            calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(loader, "load_pack_manifest", counted)
    def layers():
        for _ in range(3):
            discovery.discover_pack_metadata(project_root=tmp_path)
        return "layers"

    monkeypatch.setattr(cli_visualize, "_cli", lambda: object())
    from astrid.packs.rendering.actions.timeline_visualize import layers as layer_module
    monkeypatch.setattr(layer_module, "layer_help", layers)
    parsed = type("Parsed", (), {"list_layers": True})()
    assert cli_visualize.cmd_visualize(parsed) == 0
    assert len(calls) == 1
    assert cli_visualize.cmd_visualize(parsed) == 0
    assert len(calls) == 2
