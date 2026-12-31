from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest

from astrid.core.generation import listing
from astrid.core.model_catalog.registry import ModelRegistry
from scripts.gen_capability_index import _in_repo_packs_only

EXACT_VAE = r"FLUX1\ae.safetensors"
TURBO_UNET = "z_image_turbo_bf16.safetensors"
SENTINEL = "synthetic-secret-must-not-appear"


def test_local_foley_inventory_and_text_project_license(monkeypatch, capsys):
    monkeypatch.setattr(listing, '_targets', lambda: [])
    rows = listing.generation_rows('audio')
    row = next(row for row in rows if row['id'] == 'audio/hunyuan_video_foley')
    assert (row['kind'], row['mode'], row['backend']) == ('audio', 'sfx', 'local')
    assert 'license_notice' not in row
    monkeypatch.setattr(listing, 'generation_rows', lambda kind: [row])
    assert listing.main(['list', '--kind', 'audio']) == 0
    text = capsys.readouterr().out
    assert row['id'] in text
    assert 'Tencent Hunyuan Community license excludes the EU, UK, and South Korea.' not in text


def _row(**changes):
    """Synthetic row for declaration/cloud CLI tests, independent of the catalog."""
    return {
        **dict(id="example-image", kind="image", mode="t2i", backend="cloud",
               template="", source="catalog", availability="available", reason=""),
        **changes,
    }


@pytest.fixture(scope="module")
def catalog_snapshot():
    """Capture real registry and repo-local pack discovery once for this suite."""
    with _in_repo_packs_only():
        return ModelRegistry.load_default(), listing.discover()


@pytest.fixture(autouse=True)
def use_catalog_snapshot(monkeypatch, catalog_snapshot):
    registry, discovery = catalog_snapshot
    monkeypatch.setattr(ModelRegistry, "load_default", classmethod(lambda cls: registry))
    monkeypatch.setattr(listing, "discover", lambda: discovery)


def _target_info(mode="t2i", *, vaes=(EXACT_VAE,), unets=(TURBO_UNET,)):
    """Build a realistic object_info using the pinned template's node schemas."""
    from tests.core.generation.backends.test_comfy_model_resolution import target_info

    return target_info(mode, vaes=vaes, unets=unets)


@pytest.fixture
def comfy(monkeypatch):
    """A fake Windows ComfyUI discovered through the real loopback scanner."""
    class Handler(BaseHTTPRequestHandler):
        schema = _target_info()
        requests = []

        def do_GET(self):
            type(self).requests.append(("GET", self.path))
            if self.path == "/system_stats":
                body = {"system": {"os": "win32", "argv": []}, "devices": []}
            elif self.path == "/internal/folder_paths":
                body = {"custom_nodes": [r"C:\ComfyUI\custom_nodes"]}
            elif self.path == "/userdata?dir=workflows":
                body = []
            elif self.path == "/object_info":
                body = self.schema
            else:
                self.send_error(404)
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            type(self).requests.append(("POST", self.path))
            self.send_error(405)

        def log_message(self, *args):
            pass

    Handler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    from astrid.packs.vibecomfy import local

    monkeypatch.setattr(local, "_bounded_pinokio_discovery", lambda *args: (None, {}, [], []))
    scan = local.scan
    monkeypatch.setattr(local, "scan", lambda ports: scan([server.server_port]))
    yield server, Handler
    server.shutdown()
    thread.join()
    server.server_close()


def _turbo_rows():
    registry = ModelRegistry.load_default()
    canonical = [row for row in listing.catalog_rows()
                 if row.get("source") == "catalog-alias"
                 and row.get("registry_id") == "z-image"
                 and row.get("mode") in {"t2i", "i2i"}]
    assert canonical, "catalog_rows must expose the z-image-turbo alias backed by z-image"
    for row in canonical:
        mode = registry.get("z-image").modes[row["mode"]]
        assert row["template"] == mode.backends["local"].template
    return canonical


def _readiness_row(mode):
    rows = listing.generation_rows("image")
    return next(row for row in rows
                if row.get("source") == "catalog-alias"
                and row.get("registry_id") == "z-image"
                and row.get("mode") == mode
                and row.get("backend") == "local")


@pytest.mark.parametrize("mode", ["t2i", "i2i"])
def test_discovered_windows_target_resolves_real_turbo_roles(comfy, mode):
    comfy[1].schema = _target_info(mode)
    rows = _turbo_rows()
    assert any(row["mode"] == mode and row["template"] == (
        "image/z_image_turbo" if mode == "t2i" else "image/z_image_img2img"
    ) for row in rows)

    row = _readiness_row(mode)
    assert row["id"] == "z-image-turbo"
    assert row["target"] == f"http://127.0.0.1:{comfy[0].server_port}"
    assert row["target_kind"] == "attached"
    assert row["ready"] is True
    assert row["readiness_scope"] == "target_inventory"
    assert row["models_present"] == [EXACT_VAE, "qwen_3_4b.safetensors", TURBO_UNET]
    assert row["model_roles"] == {
        "diffusion": TURBO_UNET,
        "text_encoder": "qwen_3_4b.safetensors",
        "vae": EXACT_VAE,
    }
    assert row["model_bytes"] == "unverified_target_inventory"
    assert comfy[1].requests.count(("GET", "/object_info")) >= 1
    assert all(method == "GET" for method, _ in comfy[1].requests)
    assert not any(path in {"/prompt", "/queue"} for _, path in comfy[1].requests)


@pytest.mark.parametrize(
    ("unets", "vaes", "missing"),
    [
        (("z_image_bf16.safetensors",), (EXACT_VAE,), ["diffusion"]),
        ((TURBO_UNET,), ("FLUX1/ae.safetensors",), ["vae"]),
        ((TURBO_UNET,), (), ["vae"]),
        ((TURBO_UNET,), ("ae.safetensors", EXACT_VAE), ["vae"]),
    ],
)
def test_base_missing_and_ambiguous_models_fail_closed(comfy, unets, vaes, missing):
    comfy[1].schema = _target_info(unets=unets, vaes=vaes)
    row = _readiness_row("t2i")
    assert row["ready"] is False
    assert row["reason"] == "required models missing or ambiguous"
    assert row["missing_roles"] == missing
    assert row["fix"]


def test_target_probe_is_single_snapshot_and_never_starts_or_submits(comfy, monkeypatch):
    from astrid.core.generation.engine_custody import LinuxEngineServiceClient

    supervisor_call = Mock(side_effect=AssertionError("readiness called the engine supervisor"))
    monkeypatch.setattr(LinuxEngineServiceClient, "call", supervisor_call)
    _readiness_row("t2i")
    object_info = [path for method, path in comfy[1].requests
                   if method == "GET" and path == "/object_info"]
    assert len(object_info) == 1
    assert all(method == "GET" for method, _ in comfy[1].requests)
    assert not any(path in {"/prompt", "/queue", "/shutdown"}
                   for _, path in comfy[1].requests)
    supervisor_call.assert_not_called()


def test_no_target_and_malformed_probe_preserve_unready_rows(monkeypatch, comfy):
    actual_targets = listing._targets
    monkeypatch.setattr(listing, "_targets", lambda: [])
    no_target = _readiness_row("t2i")
    assert no_target["ready"] is False
    assert isinstance(no_target["target"], str)
    assert "target" in no_target["reason"].lower()

    monkeypatch.setattr(listing, "_targets", actual_targets)
    # The discovered target stays visible when its inventory is not an object.
    comfy[1].schema = ["malformed object_info"]
    row = _readiness_row("t2i")
    assert row["ready"] is False
    assert row["target"] == f"http://127.0.0.1:{comfy[0].server_port}"


def test_missing_vae_loader_and_none_object_info_fail_closed_with_fix(comfy):
    schema = _target_info()
    del schema["VAELoader"]
    comfy[1].schema = schema
    row = _readiness_row("t2i")
    assert row["ready"] is False
    assert row["fix"]

    comfy[1].schema = None
    row = _readiness_row("t2i")
    assert row["ready"] is False
    assert row["fix"]


def test_unknown_model_roles_fail_closed_without_claiming_readiness(comfy, monkeypatch):
    rows = _turbo_rows()
    target = next(row for row in rows if row["mode"] == "t2i")
    changed = dict(target, registry_id="unknown-model", id="unknown-model")
    monkeypatch.setattr(listing, "catalog_rows", lambda: [changed])
    row = listing.generation_rows("image")[0]
    assert row["ready"] is False
    assert row.get("model_roles", {}) == {}


def test_stale_direct_image_aliases_are_not_represented_as_resolved_turbo(comfy):
    rows = listing.catalog_rows()
    assert any(row.get("source") == "catalog-alias"
               and row.get("registry_id") == "z-image"
               and row.get("template") == "image/z_image_turbo" for row in rows)
    stale = [row for row in rows if row.get("source") == "direct-image"
             and row.get("template") == "image/z_image"]
    assert not any(row.get("registry_id") == "z-image" for row in stale)


def test_catalog_has_no_duplicate_entries():
    rows = listing.catalog_rows()
    identities = [(row["id"], row["kind"], row["mode"], row["backend"], row["template"])
                  for row in rows]
    assert len(identities) == len(set(identities))


def test_probe_failure_keeps_target_without_echoing_endpoint_error(comfy, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("untrusted endpoint details must stay private")

    monkeypatch.setattr(listing.ComfyTargetClient, "request_json", fail)
    row = _readiness_row("t2i")
    assert row["target"] == f"http://127.0.0.1:{comfy[0].server_port}"
    assert row["ready"] is False and row["fix"]
    assert "probe unavailable" in row["reason"]
    assert "untrusted endpoint" not in json.dumps(row)


def test_cloud_presence_only_json_and_filter(monkeypatch, capsys):
    monkeypatch.setattr(listing, "catalog_rows", lambda: [
        _row(id="cloud-model"), _row(kind="video", id="video-model"),
    ])
    monkeypatch.setattr(listing, "_targets", Mock(side_effect=AssertionError("cloud listing probed targets")))
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("ASTRID_ENV_FILE", raising=False)
    assert listing.main(["list", "--kind", "image", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1 and rows[0]["reason"] == "no key"
    assert "FAL_KEY" in rows[0]["fix"]
    monkeypatch.setenv("FAL_KEY", SENTINEL)
    listing.main(["list", "--json"])
    text = capsys.readouterr().out
    assert SENTINEL not in text
    assert all(row["ready"] for row in json.loads(text))


def _cloud_rows(monkeypatch, backend="cloud"):
    monkeypatch.setattr(listing, "catalog_rows", lambda: [_row(id="provider", backend=backend)])
    monkeypatch.setattr(listing, "_targets", Mock(side_effect=AssertionError("cloud listing probed targets")))


@pytest.mark.parametrize(
    ("backend", "key_name"),
    [("cloud", "FAL_KEY"), ("wavespeed", "WAVESPEED_API_KEY")],
)
def test_cloud_readiness_resolves_the_shared_file_before_the_raw_environment(
    monkeypatch, tmp_path, backend, key_name,
):
    """A4/C5: readiness follows the resolver, so a shared-file-only key is present."""
    shared = tmp_path / "astrid.env"
    monkeypatch.setenv("ASTRID_ENV_FILE", str(shared))
    monkeypatch.delenv(key_name, raising=False)
    _cloud_rows(monkeypatch, backend)

    shared.write_text(f"{key_name}={SENTINEL}\n", encoding="utf-8")
    present = listing.generation_rows("image")[0]
    assert present["ready"] is True
    assert present["readiness_scope"] == "key_presence" and present["reason"] == "key present"
    assert present["fix"] == ""
    assert SENTINEL not in json.dumps(present)

    monkeypatch.delenv("ASTRID_ENV_FILE", raising=False)
    monkeypatch.setenv(key_name, SENTINEL)
    environment_only = listing.generation_rows("image")[0]
    assert environment_only["ready"] is True
    assert SENTINEL not in json.dumps(environment_only)


@pytest.mark.parametrize(
    ("backend", "key_name"),
    [("cloud", "FAL_KEY"), ("wavespeed", "WAVESPEED_API_KEY")],
)
def test_cloud_readiness_treats_blank_shared_values_as_missing(monkeypatch, tmp_path, backend, key_name):
    shared = tmp_path / "astrid.env"
    shared.write_text(f"{key_name}=   \n", encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(shared))
    monkeypatch.delenv(key_name, raising=False)
    _cloud_rows(monkeypatch, backend)

    missing = listing.generation_rows("image")[0]
    assert missing["ready"] is False and missing["reason"] == "no key"
    assert key_name in missing["fix"] and "astrid.env" in missing["fix"]

    # A blank shared value is not a credential: the next tier still resolves.
    monkeypatch.setenv(key_name, SENTINEL)
    assert listing.generation_rows("image")[0]["ready"] is True

    monkeypatch.delenv(key_name, raising=False)
    shared.write_text("", encoding="utf-8")
    absent = listing.generation_rows("image")[0]
    assert absent["ready"] is False and key_name in absent["fix"]


def test_cloud_readiness_resolves_each_distinct_key_once_per_listing(monkeypatch, tmp_path):
    calls: list[str] = []
    real = listing.load_api_key

    def counting(name, *args, **kwargs):
        calls.append(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(listing, "load_api_key", counting)
    monkeypatch.setenv("ASTRID_ENV_FILE", str(tmp_path / "astrid.env"))
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("WAVESPEED_API_KEY", raising=False)
    monkeypatch.setattr(listing, "catalog_rows", lambda: [
        _row(id="cloud-a"), _row(id="cloud-b", mode="i2i"),
        _row(id="wavespeed-a", backend="wavespeed"),
    ])
    assert all(not row["ready"] for row in listing.generation_rows())
    assert calls == ["FAL_KEY", "WAVESPEED_API_KEY"]


def test_cloud_readiness_output_never_echoes_a_resolved_value(monkeypatch, tmp_path, capsys):
    shared = tmp_path / "astrid.env"
    shared.write_text(f"FAL_KEY={SENTINEL}\nWAVESPEED_API_KEY={SENTINEL}\n", encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(shared))
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("WAVESPEED_API_KEY", raising=False)
    monkeypatch.setattr(listing, "catalog_rows", lambda: [
        _row(id="cloud-a"), _row(id="wavespeed-a", backend="wavespeed"),
    ])
    monkeypatch.setattr(listing, "_targets", Mock(side_effect=AssertionError("cloud listing probed targets")))

    assert listing.main(["list", "--json"]) == 0
    assert listing.main(["list"]) == 0
    printed = capsys.readouterr().out
    assert SENTINEL not in printed
    assert all(row["ready"] for row in json.loads(printed.splitlines()[0]))


def test_kind_filter_rejects_unknown_value(capsys):
    with pytest.raises(SystemExit) as raised:
        listing.main(["list", "--kind", "model"])
    assert raised.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_unavailable_and_fixture_declarations(monkeypatch):
    records = [
        _row(id="unavailable", backend="", availability="unavailable", reason="not implemented"),
        _row(id="fixture", kind="fixture", backend="", availability="fixture-only", reason="fixture-only route"),
    ]
    monkeypatch.setattr(listing, "catalog_rows", lambda: records)
    rows = listing.generation_rows()
    assert all(not row["ready"] and row["fix"] for row in rows)
    assert {row["availability"] for row in rows} == {"unavailable", "fixture-only"}


def test_gateway_and_console_dispatch(monkeypatch, capsys):
    from astrid import console
    from astrid.core import gateway

    monkeypatch.setattr(listing, "generation_rows", lambda kind=None: [])
    assert console.main(["generate", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert gateway.main(["generate", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_real_registry_consumes_availability_and_cloud(monkeypatch):
    from scripts.gen_capability_index import _in_repo_packs_only
    from tests.core.generation.availability_fixtures import declare_wan_actions_unqualified

    declaration = declare_wan_actions_unqualified(monkeypatch)
    monkeypatch.setattr(listing, "_targets", lambda: [])
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("ASTRID_ENV_FILE", raising=False)
    with _in_repo_packs_only():
        rows = listing.generation_rows()
    unavailable = next(row for row in rows if row["id"] == "video_editing.thumbnail_maker")
    assert unavailable["availability"] == "unavailable" and not unavailable["ready"]
    assert "not implemented" in unavailable["reason"]
    for route in declaration["fixture_only_routes"]:
        fixture = next(row for row in rows if row["id"] == route)
        assert fixture["availability"] == "fixture-only" and not fixture["ready"]
    cloud = next(row for row in rows if row["id"] == "z-image" and row["backend"] == "cloud")
    assert not cloud["ready"] and cloud["reason"] == "no key" and "FAL_KEY" in cloud["fix"]


def test_text_and_json_listings_are_deterministic(monkeypatch, capsys):
    rows = [_row(id="z-model"), _row(id="a-model")]
    monkeypatch.setattr(listing, "catalog_rows", lambda: rows)
    monkeypatch.setattr(listing, "_targets", lambda: [])
    listing.main(["list", "--json"])
    first_json = capsys.readouterr().out
    listing.main(["list", "--json"])
    assert capsys.readouterr().out == first_json
    decoded = json.loads(first_json)
    assert [row["id"] for row in decoded] == ["a-model", "z-model"]
    listing.main(["list"])
    first_text = capsys.readouterr().out
    listing.main(["list"])
    assert capsys.readouterr().out == first_text


def test_wan_catalog_rows_and_animate_actions_are_unavailable(monkeypatch):
    from tests.core.generation.availability_fixtures import UNQUALIFIED_ACTIONS, declare_wan_actions_unqualified
    declare_wan_actions_unqualified(monkeypatch)
    rows = listing.catalog_rows()
    wan = [row for row in rows if row['id'] == 'wan-2.2']
    assert wan and all(row['availability'] == 'unavailable' and row['reason'] for row in wan)
    templates = [row for row in rows if row['source'] == 'ready-template' and row['id'].startswith('video/wan')]
    assert templates and all(row['availability'] == 'unavailable' and row['reason'] for row in templates)
    for action in UNQUALIFIED_ACTIONS:
        assert any(row['id'] == action and row['availability'] == 'unavailable' for row in rows)


def test_qualified_fake_model_remains_available(monkeypatch):
    from astrid.core.generation import availability
    declaration = dict(availability.availability_declaration())
    declaration['models'] = {**declaration['models'], 'wan-2.2': {'available': True}}
    # catalog_rows holds a directly imported declaration function.
    for module in (availability, listing):
        monkeypatch.setattr(module, 'availability_declaration', lambda: declaration)
    rows = [row for row in listing.catalog_rows() if row['id'] == 'wan-2.2']
    assert rows and all(row['availability'] == 'available' for row in rows)


def test_declared_qualified_synthetic_action_is_retained(monkeypatch):
    from tests.core.generation.availability_fixtures import declare_wan_actions_unqualified
    declare_wan_actions_unqualified(monkeypatch, {'synthetic.qualified': {'available': True}})
    rows = listing.catalog_rows()
    qualified = next(row for row in rows if row['id'] == 'synthetic.qualified')
    assert qualified['source'] == 'action' and qualified['availability'] == 'available'
    for row in rows:
        if row['id'] in ('wan-2.2', 'wan2gp.generate_video', 'video_editing.animate_image',
                          'vibecomfy.character_animation'):
            assert row['availability'] == 'unavailable'
            assert row['reason'] and row['fix']


def test_many_missing_model_rows_on_one_attached_target_read_the_folder_list_once(comfy, monkeypatch):
    from astrid.core.generation.backends.comfy_target import ComfyTargetClient

    comfy[1].schema = _target_info(unets=(), vaes=())
    folder_reads = []
    real_request_json = ComfyTargetClient.request_json

    def counting(self, path, payload=None, **kwargs):
        if path == "/internal/folder_paths":
            folder_reads.append(self.target.url)
        return real_request_json(self, path, payload, **kwargs)

    monkeypatch.setattr(ComfyTargetClient, "request_json", counting)
    rows = [row for row in listing.generation_rows("image")
            if row.get("backend") == "local" and row.get("registry_id") == "z-image" and row.get("ready") is False]
    assert len(rows) >= 2
    assert len(folder_reads) == 1
