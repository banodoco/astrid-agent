"""LM-3 real pinned Runtime: object import, catalog registration, native placement."""
from __future__ import annotations

import argparse
import hashlib
import json

import pytest
from PIL import Image

from astrid.core.cli.domain_media import _cmd_import
from astrid.sdk import AstridClient
from astrid.sdk.timeline.sync import TimelineSession
from tests.helpers.runtime import vendored_runtime_commit


@pytest.mark.integration
def test_real_runtime_cli_import_handle_placement(real_runtime, tmp_path, capsys):
    pin = vendored_runtime_commit()
    assert pin == "59a4bb28c645a7df7aea710c90494ed313c728b4"
    daemon = real_runtime(commit=pin, authoring_profile="astrid")
    service = daemon.service
    project = service.create_project(
        {"slug": "lm3", "name": "LM-3"}, idempotency_key="lm3-project")["id"]
    client = AstridClient.open(
        endpoint=daemon.endpoint, credential=daemon.credential_path,
        realm_id=service.realm["id"], actor_id="owner", client_name="lm3-proof",
        client_version="1", protocol_version="workspace.v1",
    )
    try:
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
    finally:
        client.close()
