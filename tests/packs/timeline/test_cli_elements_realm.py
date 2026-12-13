"""``timelines elements`` must use the connected Runtime's realm.

The CLI is already talking to one Runtime, so omitting ``--realm`` must not
depend on the ``ASTRID_WORKSPACE_DISCOVERY`` launcher file. The realm comes
from the authenticated client identity; an explicit wrong ``--realm`` still
fails closed against that identity.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from astrid.core.element import project_packs as packs
from astrid.packs.timeline import cli
from astrid.sdk.contracts import DomainResult, ErrorObject


class FakeDocuments:
    def _identity(self):
        return {"realm_id": "realm", "actor_id": "actor", "endpoint": "http://127.0.0.1:1"}

    def show(self, document, *, project=None):
        return DomainResult.failure(ErrorObject("not_found", "missing", {}))


class FakeTimelines:
    def open_bundle(self, project, ref):
        bundle = {
            "base_parent": {"revision_id": "head-1"},
            "parent": {
                "clips": [
                    {
                        "id": "c1",
                        "at": 0,
                        "hold": 2,
                        "track": "V1",
                        "elementRef": {
                            "packId": "project_pack_x",
                            "id": "reveal",
                            "kind": "effect",
                            "revision": "sha256:" + "0" * 64,
                        },
                        "params": {"seed": 15},
                    }
                ]
            },
        }
        return DomainResult.success(
            {"project_id": "project", "timeline_id": "timeline", "bundle": bundle}
        )


@pytest.fixture
def hermetic_env(tmp_path, monkeypatch):
    monkeypatch.setenv(packs.ROOT_ENV, str(tmp_path / "user-data"))
    monkeypatch.setenv(packs.ARTIFACT_ENV, str(tmp_path / "build-cache"))
    monkeypatch.delenv("ASTRID_WORKSPACE_DISCOVERY", raising=False)


def _parsed(realm):
    client = SimpleNamespace(documents=FakeDocuments(), timelines=FakeTimelines())
    return SimpleNamespace(client=client, project="project", ref="timeline", realm=realm, json=True)


def test_elements_without_realm_uses_connected_runtime_realm(hermetic_env, capsys):
    code = cli._cmd_elements(_parsed(realm=None))
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    data = payload["data"]
    assert data["projectPack"]["realmId"] == "realm"
    assert data["timelineId"] == "timeline"
    assert data["expectedHead"] == "head-1"
    assert [row["clipId"] for row in data["elements"]] == ["c1"]
    assert data["elements"][0]["element"]["id"] == "reveal"
    assert data["elements"][0]["params"] == {"seed": 15}


def test_elements_with_wrong_realm_still_fails_closed(hermetic_env, capsys):
    code = cli._cmd_elements(_parsed(realm="other-realm"))
    payload = json.loads(capsys.readouterr().out)
    assert code != 0
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unavailable"
