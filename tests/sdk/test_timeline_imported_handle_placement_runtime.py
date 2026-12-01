"""LM-3 real pinned Runtime: object import, catalog registration, native placement."""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
from pathlib import Path

import pytest
from PIL import Image

from astrid.core.cli.domain_media import _cmd_import
from astrid.sdk import AstridClient
from astrid.sdk.timeline.sync import TimelineSession
from tests.helpers.runtime import runtime_checkout, vendored_runtime_commit


@pytest.mark.integration
def test_real_runtime_cli_import_handle_placement(real_runtime, tmp_path, capsys, record_property):
    pin = vendored_runtime_commit()
    pinned_root = runtime_checkout(pin)
    daemon = real_runtime(commit=pin, authoring_profile="astrid")
    service = daemon.service
    # pytest can preload Runtime from the installed package before the archive
    # is added to sys.path. Bind the actual daemon/service code to the exact
    # Git archive rather than trusting the fixture's requested commit alone.
    loaded_root = Path(inspect.getfile(type(daemon))).resolve().parent
    assert Path(inspect.getfile(type(service))).resolve() == loaded_root / "service.py"
    pinned_package = pinned_root / "runtime_protocol"
    for expected in pinned_package.rglob("*"):
        if expected.is_file():
            actual = loaded_root / expected.relative_to(pinned_package)
            assert actual.is_file() and actual.read_bytes() == expected.read_bytes(), (
                f"running Runtime differs from locked commit {pin}: {actual}"
            )
    project = service.create_project(
        {"slug": "lm3", "name": "LM-3"}, idempotency_key="lm3-project")["id"]
    with AstridClient.open(
        endpoint=daemon.endpoint, credential=daemon.credential_path,
        realm_id=service.realm["id"], actor_id="owner", client_name="lm3-proof",
        client_version="1", protocol_version="workspace.v1",
    ) as client:
        created = client.timelines.create_empty(project=project, timeline_id="main",
                                                idempotency_key="lm3-timeline")
        assert created.ok, created.error
        source = tmp_path / "My picture.png"
        Image.new("RGB", (4, 3), "red").save(source)
        digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
        size = source.stat().st_size
        assert _cmd_import(argparse.Namespace(client=client, path=str(source), project=project,
                           realm="managed_local", idempotency_key="lm3-object", json=True)) == 0
        envelope = json.loads(capsys.readouterr().out)
        assert set(envelope) == {"ok", "data", "error", "receipt", "idempotency_key"}
        assert envelope["ok"] and envelope["error"] is None and envelope["receipt"]
        assert envelope["idempotency_key"] == "lm3-object"
        assert envelope["data"]["object_id"] == digest
        assert envelope["data"]["filename"] == source.name
        assert envelope["data"]["media_type"] == "image/png"
        assert "generation_id" not in envelope["data"] and "variant_id" not in envelope["data"]
        source.unlink()
        assert service.list_generations(project)["items"] == []
        session = TimelineSession.open(project, "main", client=client, outbox_path=tmp_path / "outbox.json")
        result = session.add_media(digest, on=0, duration=1, clip_id="placed",
                                   idempotency_key="lm3-place")
        assert result["data"]["status"] == "accepted"
        rows = service.list_generations(project)["items"]
        assert len(rows) == 1
        variants = service.list_variants(rows[0]["generation_id"])["items"]
        assert len(variants) == 1 and variants[0]["object_id"] == digest
        params = rows[0]["metadata"]["params"]
        assert (params["filename"], params["mime_type"], params["size"]) == ("My picture.png", "image/png", size)
        revision = result["data"]["accepted_revision_id"]
        parent = service.get_project_parent_composition_revision(project, "main", revision)["payload"]
        assert any(clip["id"] == "placed" and clip["asset"] == variants[0]["variant_id"]
                   for clip in parent.get("clips", parent.get("config", {}).get("clips", [])))
        assert session.add_media(digest, on=0, duration=1, clip_id="placed",
                                 idempotency_key="lm3-place")["receipt"] == result["receipt"]
        assert len(service.list_generations(project)["items"]) == 1
    record_property("runtime_commit", pin)
    with capsys.disabled():
        print(f"LM-3 real Runtime integration: runtime_commit={pin}")
