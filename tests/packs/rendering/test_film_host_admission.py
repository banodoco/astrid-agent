"""RS1.3: frozen film owners retain the host's discovered source custody."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost, HostError
from astrid.core.foundation import paths
from astrid.core.pack import loader
from astrid.core.pack.discovery import discover_pack_metadata
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.imports import admit_renderer_source
from astrid.packs.rendering.actions.render import task_adapter
from tests.core import test_project_packs
from tests.packs.rendering.test_python_element_adapter import _write_pack
from tests.test_generic_host import FakeRuntime


class FilmRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.objects = {}

    def get_object(self, digest):
        return self.objects[digest]


def _support_pack(root: Path) -> None:
    root.mkdir()
    (root / "pack.yaml").write_text(json.dumps({
        "schema_version": 3, "pack_api": "2.0", "id": root.name,
        "name": "Film support fixture", "version": "0.1.0",
        "documentation": {"kind": "none", "reason": "Fixture."},
    }))
    (root / "support.py").write_text("VALUE = 1\n")


@pytest.fixture
def film_host(tmp_path, monkeypatch):
    # Model the existing host install-root discovery context. Project-root
    # selection is RS1.4; source/origin/digest gates themselves are unmodified.
    project = tmp_path / "project"
    bundled = project / "astrid" / "packs"
    bundled.mkdir(parents=True)
    local = _write_pack(bundled).rename(bundled / "local")
    for path in (local / "pack.yaml", *local.glob("rendering/elements/effects/*/element.yaml")):
        path.write_text(path.read_text().replace("py_fixture", "local"))
    manifest = json.loads((local / "pack.yaml").read_text())
    manifest["dependencies"]["packs"] = ["film_support"]
    (local / "pack.yaml").write_text(json.dumps(manifest))
    support = bundled / "film_support"
    _support_pack(support)
    _support_pack(bundled / "unrelated")
    shutil.copytree(Path(task_adapter.__file__).resolve().parents[2], bundled / "rendering",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    monkeypatch.setattr(loader, "packs_root", lambda: bundled)
    monkeypatch.setattr(paths, "REPO_ROOT", project)
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.delenv("ASTRID_SELECTED_PACK_MAP", raising=False)
    monkeypatch.delenv("ASTRID_VERIFIED_PACK_RELOCATIONS", raising=False)
    runtime = FilmRuntime()
    host = GenericPackHost(pack_roots=[project], client=runtime,
                           attempt_base=tmp_path / "attempts")
    host.discover()
    assert next(item for item in discover_pack_metadata(project_root=project)
                if item.id == "local").source_kind == "local"
    assert host._discovered_source_inventory[str(local)][0] == pack_digest(local)
    return SimpleNamespace(host=host, runtime=runtime, local=local, support=support,
                           record=host.capabilities["rendering.render"])


def _film_claim(world, *, owner="local"):
    snapshot = {"config": {"clips": [
        {"id": "film-element", "clipType": "effect", "track": "video", "from": 0, "to": 1,
         "elementRef": {"packId": owner, "kind": "effect", "id": "py-square"}},
        {"id": "native-title", "clipType": "text", "track": "video", "from": 1, "to": 2},
    ]}, "registry": {"assets": {}}}
    payload = json.dumps(snapshot, sort_keys=True).encode()
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    world.runtime.objects[digest[7:]] = payload
    return {"id": "film-task", "attempt_id": "film-attempt", "fence": 1,
            "capability": "rendering.render", "project_id": "film-project",
            "input_object_ids": [digest], "spec": {"spec": {"inputs": {
                "timeline_snapshot_ref": {"digest": digest, "source_kind": "revision"},
                "timeline_authority": {"project_id": "film-project", "timeline_id": "film-timeline",
                                       "parent_revision_id": "film-revision", "config_version": 1},
            }}}}


def test_film_claim_selects_local_python_owner_and_only_its_closure(film_host, monkeypatch):
    world = film_host
    claim = _film_claim(world)
    selected = world.host._selected_pack_map(world.record, task_data=claim)
    assert set(selected) == {"rendering", "local", "film_support"}
    assert selected["local"] == {"root": str(world.local), "source_digest": pack_digest(world.local)}
    assert selected["film_support"]["source_digest"] == pack_digest(world.support)
    monkeypatch.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps(selected))
    source = admit_renderer_source(world.local)
    assert source.source_digest == selected["local"]["source_digest"]
    assert source.root == world.local
    # No fixture refreshes admission when the adapter reads its source.
    (world.local / "rendering/python/square.py").write_text("raise RuntimeError('changed')\n")
    with pytest.raises(ValueError, match="admitted capability source digest changed"):
        admit_renderer_source(world.local)


def test_host_claim_passes_frozen_film_to_source_admission(film_host, tmp_path, monkeypatch):
    """The real claim handler must supply the film before any task can launch."""
    host = film_host.host
    claim = _film_claim(film_host)
    selected_maps = []
    select = host._selected_pack_map

    def observe(record, *, task_data=None):
        selected = select(record, task_data=task_data)
        selected_maps.append(selected)
        return selected

    class AdmissionComplete(Exception):
        pass

    def stop_after_source_admission():
        raise AdmissionComplete

    monkeypatch.setattr(host, "_selected_pack_map", observe)
    # This focused witness ends after the real capture/admission stage, before
    # registration/tool preflight or rendering. No admission check is replaced.
    monkeypatch.setattr(host, "_registration_admission_reason", stop_after_source_admission)
    with ExitStack() as captures, pytest.raises(AdmissionComplete):
        host._run_task_impl(claim, lease_token="film-lease", _terminal={
            "root": tmp_path / "attempt", "pack_captures": captures,
            "completion_call": lambda operation, *args, **kwargs: operation(*args, **kwargs),
        })
    assert len(selected_maps) == 1
    assert set(selected_maps[0]) == {"rendering", "local", "film_support"}
    assert selected_maps[0]["local"]["source_digest"] == pack_digest(film_host.local)
    assert not film_host.runtime.failures


def test_film_claim_refuses_undiscovered_owner(film_host):
    with pytest.raises(HostError, match="film renderer owner 'undiscovered' is not discovered"):
        film_host.host._selected_pack_map(film_host.record, task_data=_film_claim(film_host, owner="undiscovered"))


@pytest.mark.parametrize("changed", ["owner", "dependency"])
def test_film_claim_refuses_source_digest_mismatch(film_host, changed):
    claim = _film_claim(film_host)
    source = (film_host.local / "rendering/python/square.py" if changed == "owner"
              else film_host.support / "support.py")
    source.write_text(source.read_text() + "\n# edited after discovery\n")
    with pytest.raises(HostError, match="source digest mismatch"):
        film_host.host._selected_pack_map(film_host.record, task_data=claim)


@pytest.mark.parametrize("failure", ["unauthorized", "digest", "nonrevision"])
def test_film_claim_refuses_unverified_snapshot(film_host, failure):
    claim = _film_claim(film_host)
    ref = claim["spec"]["spec"]["inputs"]["timeline_snapshot_ref"]
    if failure == "unauthorized":
        claim["input_object_ids"] = []
        message = "not authorized by the claim"
    elif failure == "digest":
        film_host.runtime.objects[ref["digest"][7:]] += b" "
        message = "snapshot digest mismatch"
    else:
        ref["source_kind"] = "cas"
        message = "requires a frozen revision reference"
    with pytest.raises(HostError, match=message):
        film_host.host._selected_pack_map(film_host.record, task_data=claim)


def test_film_admission_does_not_widen_unbound_or_other_actions(film_host):
    host, record = film_host.host, film_host.record
    ordinary = host._selected_pack_map(record)
    assert set(ordinary) == {"rendering"}
    claim = _film_claim(film_host)
    unbound = copy.deepcopy(claim)
    del unbound["spec"]["spec"]["inputs"]["timeline_authority"]
    assert host._selected_pack_map(record, task_data=unbound) == ordinary
    other = SimpleNamespace(id="rendering.timeline_prepare_import", definition=record.definition)
    assert host._selected_pack_map(other, task_data=claim) == ordinary


# --- R325.1: an admitted project element is a film owner carried inside the
# frozen snapshot (``app[CARRIER]``), not a host-discovered filesystem pack.
# The exemption is per exact verified reference; any other ``elementRef`` and
# any missing or tampered CARRIER row keeps failing closed through the
# ordinary inventory + renderer-origin custody gates.

configured_project_pack = test_project_packs.configured


def _admitted_project_element(configured, project_id):
    """One real admitted project element and the frozen config that carries it."""
    import base64

    from astrid.core.element import project_packs
    from astrid.core.rendering import project_elements

    test_project_packs.seed(project_id)
    record = project_packs.admit_project_pack("realm", project_id)["elements"][0]
    ref = {key: record["descriptor"][key] for key in ("packId", "kind", "id", "revision")}

    def verified_document(project, pin):
        row = copy.deepcopy(configured.rows[project, pin["document_id"]])
        return {"pin": pin, "document": {**row, "project_id": project}}

    def verified_object(project, pin, object_id):
        row = configured.rows[project, pin["document_id"]]
        descriptor = next(a["snapshot_object"] for a in row["content"]["admissions"]
                          if a["snapshot_object"]["object_id"] == object_id)
        data = configured.media.objects[project, object_id]
        return {**descriptor, "bytes_base64": base64.b64encode(data).decode("ascii")}

    client = SimpleNamespace(documents=configured, media=configured.media)
    client.get_project_verified_document = verified_document
    client.get_project_verified_document_object = verified_object
    config = {"clips": [{"id": "film-element", "clipType": "effect-layer", "track": "video",
                         "from": 0, "to": 1, "elementRef": ref}]}
    return ref, project_elements.resolve_project_elements(config, project=project_id, client=client)


def _claim_for_config(world, config, *, project_id):
    snapshot = {"config": config, "registry": {"assets": {}}}
    payload = json.dumps(snapshot, sort_keys=True).encode()
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    world.runtime.objects[digest[7:]] = payload
    return {"id": "film-task", "attempt_id": "film-attempt", "fence": 1,
            "capability": "rendering.render", "project_id": project_id,
            "input_object_ids": [digest], "spec": {"spec": {"inputs": {
                "timeline_snapshot_ref": {"digest": digest, "source_kind": "revision"},
                "timeline_authority": {"project_id": project_id, "timeline_id": "film-timeline",
                                       "parent_revision_id": "film-revision", "config_version": 1},
            }}}}


def test_film_claim_exempts_verified_project_element_carrier(film_host, configured_project_pack):
    world = film_host
    ref, config = _admitted_project_element(configured_project_pack, "film-project")
    claim = _claim_for_config(world, config, project_id="film-project")
    selected = world.host._selected_pack_map(world.record, task_data=claim)
    assert set(selected) == {"rendering"}
    assert ref["packId"] not in selected


@pytest.mark.parametrize("failure", ["tampered", "unlisted", "absent", "other-project"])
def test_film_claim_refuses_unverified_project_element(
    film_host, configured_project_pack, failure,
):
    import base64

    from astrid.core.rendering.project_elements import CARRIER

    world = film_host
    ref, config = _admitted_project_element(configured_project_pack, "film-project")
    project_id = "film-project"
    if failure == "tampered":
        row = config["app"][CARRIER][0]
        row["snapshot"] = {**row["snapshot"],
                           "bytes_base64": base64.b64encode(b"tampered").decode("ascii")}
    elif failure == "unlisted":
        config["clips"][0]["elementRef"] = {**ref, "revision": "sha256:" + "0" * 64}
    elif failure == "absent":
        config["app"].pop(CARRIER)
    else:
        project_id = "other-project"
    claim = _claim_for_config(world, config, project_id=project_id)
    with pytest.raises(HostError, match="is not discovered"):
        world.host._selected_pack_map(world.record, task_data=claim)
