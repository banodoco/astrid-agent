"""RT-4 offline fixture. Real local project and installer, no generation job."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import zipfile
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from astrid.core.element.registry import clear_default_registry_cache
from astrid.core.generation import cli as generation_cli
from astrid.core.generation.preflight import GenerationReadinessError
from astrid.core.pack import retake_migration as retake
from astrid.core.pack.identity import read_pin
from astrid.core.pack.transaction import install_group, read_group
from astrid.sdk import shot_plan
from astrid.sdk.timeline import Timeline
from tests.editing_conformance.test_commit_runtime_m1 import open_client
from tests.helpers.retake import FIXTURE, RETAKE, SKILL_IDS, strip_embedded_retake
from tests.helpers.runtime import runtime_checkout, use_runtime
from tests.helpers.steerable_motion import HOST, host_packages, install_engine_facts
from tests.integrations.test_retake_consumer import CHECKLIST_KIND, LINE, TIMELINE, RecordedWorker
from tests.integrations.test_retake_upgrade import (
    CORE_ROOT, _forget_host, _no_host_on_the_import_path, _skill_ids,  # noqa: F401
)
from tests.packs.h3_av.stock_bundle import STOCK, StockSource, install, pinned_manifest

TITLE = "Scene 12 - Retake"
DOC = "doc-126-checklist"
CLOSE = "shot-closeup"
WIDE = "shot-wide"


def _ok(result):
    assert result.ok, result.as_dict()
    return result.data


def _video(path, color):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"color={color}:s=32x32:r=30:d=4", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _media_id(path):
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _timeline(client, project, outbox):
    return Timeline.open(project, TIMELINE, client=client, outbox_path=outbox)


def _picture(bundle, shot_id):
    internal = bundle["shots"][shot_id]["internal_timeline"]
    clip, = internal["clips"]
    return internal["registry"]["assets"][clip["asset"]]["media_id"]


def _new_project(daemon):
    return daemon.service.create_project({"slug": "proj-126", "name": TITLE})["id"]


def _seed_scene(client, project, outbox, source, voice, mask):
    _ok(client.timelines.create_empty(project=project, timeline_id=TIMELINE, name=TITLE,
                                      idempotency_key="rt4-create"))

    def populate(t):
        first = t.add_shot("12A close-up", at=0, duration=3, id=CLOSE, plan={
            "method": ["LM"], "line": LINE, "status": "take_ready",
            "inputs": {"references": [_media_id(source)], "masks": [mask],
                       "voice": {"media": voice, "range": [5.0, 8.0]}},
            "takes": [{"generation": "run-approved", "media": _media_id(source), "covers": ["LM"]}],
        })
        first.add(source, at=0, id="closeup-video", range=(0, 3))
        second = t.add_shot("12B wide", at=3, duration=1.5, id=WIDE, plan={"method": ["K"]})
        second.add(source, at=0, id="wide-video", range=(0, 1.5))

    result = _timeline(client, project, outbox).commit(populate, label="Seed the two RT-2 shots")
    assert result["status"] == "accepted", result
    return _timeline(client, project, outbox).bundle


def _resume(client, project, document):
    found = retake.ensure_checklist(client.documents, project, title=TITLE, content={})
    assert (found.status, found.document_id, found.kind) == ("reuse", DOC, CHECKLIST_KIND)
    assert _ok(client.documents.show(DOC, project=project)) == document
    assert _ok(client.documents.list(project, kind=CHECKLIST_KIND)) == [document]
    assert _ok(client.documents.list(project, kind=retake.CHECKLIST_KIND)) == []


# External mirrors are optional and only these immutable snapshots are read.
MERGES = {
    HOST: ("6e772d0a70afca70b4ac31a6c3e67760042a012d", "1331cca710c56d350073d6e9bcd3f52445db4b9d"),
    RETAKE: ("6e2e80c7eeddad01c755ea06e358e7811628acf5", "c503a2754d6ffd636aaddee45a7a2a70e08ff60a"),
}


def _record(event, **details):
    print("RT4 " + json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def _merged_tree(repo, pack, work):
    revision, tree = MERGES[pack]
    git = ["git", "-C", repo]
    assert subprocess.check_output(git + ["rev-parse", revision + "^{tree}"], text=True).strip() == tree
    # Match the flat EX-5 bundle. Only its pinned child packs are eligible.
    paths = ([":(exclude)subpacks", ":(exclude)tests", ":(exclude).gitignore"] if pack == HOST else [RETAKE])
    prefix = f"{HOST}/" if pack == HOST else ""
    files = subprocess.check_output(git + ["archive", "--format=zip", f"--prefix={prefix}", revision, *paths])
    with zipfile.ZipFile(io.BytesIO(files)) as archive:
        archive.extractall(work)


def _embedded(tmp_path):
    root, source = tmp_path / "packs", StockSource(tmp_path / "source")
    source.stage_stock()
    source.publish()  # local disposable file:// mirror only
    install(pinned_manifest(source, "plan-143/RT-3a"), root)
    assert set(read_group(root).paths) == set(STOCK)
    assert len(_skill_ids(root)) == 9
    _record("embedded", packs=sorted(STOCK), skills=sorted(_skill_ids(root)))
    return root, source


def _switch(root, source):
    host, retake_pack = os.getenv("RT4_HOST_REPO"), os.getenv("RT4_RETAKE_REPO")
    assert bool(host) == bool(retake_pack), "Provide both mirrors, or use both in-tree fixtures"
    if host:
        shutil.rmtree(source.work / HOST)
        _merged_tree(host, HOST, source.work)
        _merged_tree(retake_pack, RETAKE, source.work)
    else:
        shutil.copytree(FIXTURE / RETAKE, source.work / RETAKE)
    strip_embedded_retake(source.work / HOST)
    source.publish()
    manifest = source.manifest((*STOCK, RETAKE))
    install(manifest, root)
    assert set(read_group(root).paths) == {*STOCK, RETAKE}
    assert Counter(_skill_ids(root)) == Counter(SKILL_IDS)
    _record("installed", projection="merge trees + RT-3a extraction" if host else "fixtures + RT-3a extraction",
            digests={k: read_pin(root / k / "PIN")["digest"] for k in manifest["packs"]},
            skills=sorted(_skill_ids(root)))
    return root, source


def _import_tasks(client, project):
    # This profile persists the two timeline video imports as local tasks.
    # No generation or unfinished work is expected on either side of the CLI.
    tasks, cursor = _ok(client.tasks.list(project))
    assert cursor is None
    assert all(task["state"] == "succeeded" for task in tasks)
    assert all(task["capability_id"] == "runtime.media.import.v1" for task in tasks)
    return sorted(task["task_id"] for task in tasks)


def _redub(root, daemon, project, bundle, mask, voice, monkeypatch):
    occurrence, = [p["occurrence_id"] for p in bundle["placements"] if p["shot_id"] == CLOSE]
    with monkeypatch.context() as m:
        m.setenv("ASTRID_PACKS_PATH", str(root))
        clear_default_registry_cache()
        try:
            install_engine_facts(root)
            worker = RecordedWorker({})
            m.setattr(generation_cli, "_generate_facade", lambda: worker)
            m.setattr(generation_cli, "_open_client", lambda: open_client(daemon))
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                rc = generation_cli.main([
                    "video", "--entry", "h3", "--template", "h3:shot-fixed-audio-redub",
                    "--from-shot", occurrence, "--project", project, "--timeline", TIMELINE,
                    "--set", "duration=3", "--set", "during=[0,3]", "--set", "mask=" + json.dumps(mask),
                    "--dry-run", "--json"])
            assert rc == 0, output.getvalue()
        finally:
            clear_default_registry_cache()
            _forget_host(root)
    assert worker.jobs == []
    request, = worker.requests
    assert request["prompt"] == LINE
    assert request["media"][0]["asset"] == _picture(bundle, CLOSE)
    assert request["media"][0]["range"] == [0, 3]
    assert request["media"][1]["asset"] == voice
    assert request["media"][1]["range"] == [5, 8]
    _record("dry-run", occurrence=occurrence, source=request["media"][0]["asset"], voice=voice,
            voice_range=[5, 8], jobs=worker.jobs)


@pytest.mark.timeout(600)
def test_installed_retake_without_h3(tmp_path, monkeypatch):
    root, source = tmp_path / "packs", StockSource(tmp_path / "source")
    repo = os.getenv("RT4_RETAKE_REPO")
    if repo:
        _merged_tree(repo, RETAKE, source.work)
    else:
        shutil.copytree(FIXTURE / RETAKE, source.work / RETAKE)
    source.publish()
    install(source.manifest((RETAKE,)), root)
    assert set(read_group(root).paths) == {RETAKE}
    assert Counter(_skill_ids(root)) == Counter(SKILL_IDS)
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))
    worker = RecordedWorker({})
    monkeypatch.setattr(generation_cli, "_generate_facade", lambda: worker)
    with redirect_stdout(io.StringIO()) as listing:
        assert generation_cli.main(["templates", "list"]) == 0
    assert "h3:" not in listing.getvalue()
    with pytest.raises(GenerationReadinessError, match="unknown template") as refused:
        generation_cli.main(["templates", "show", "h3:shot-fixed-audio-redub"])
    assert worker.requests == [] and worker.jobs == []
    skill = (root / RETAKE / "docs" / "SKILL.md").read_text(encoding="utf-8")
    assert "Steerable Motion pack" in skill and "no `h3:` recipes" in skill
    _record("without-host", skills=sorted(_skill_ids(root)), error=str(refused.value),
            remedy="install Steerable Motion per retake/docs/SKILL.md",
            requests=worker.requests, jobs=worker.jobs)


@pytest.mark.ffmpeg
@pytest.mark.timeout(2000)
def test_installed_scene(tmp_path, real_runtime, monkeypatch):
    from PIL import Image

    root, source_repo = _embedded(tmp_path)

    monkeypatch.setenv("ASTRID_RUNTIME_CHECKOUT", str(runtime_checkout()))
    use_runtime()
    daemon = real_runtime(authoring_profile="astrid")
    client = open_client(daemon)
    project = _new_project(daemon)
    document = _ok(client.documents.create(
        project=project, document_id=DOC, kind=CHECKLIST_KIND,
        content={"title": TITLE, "items": [CLOSE, WIDE]}, idempotency_key="rt4-legacy-create"))
    outbox = tmp_path / "outbox.json"
    _resume(client, project, document)
    source = _video(tmp_path / "scene.mp4", "red")
    new_take = _video(tmp_path / "take.mp4", "blue")
    rejected = _video(tmp_path / "rejected.mp4", "green")
    audio = tmp_path / "voice.wav"
    mask = tmp_path / "mask.png"
    Image.new("L", (32, 32), 255).save(mask)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anullsrc=r=16000:cl=mono", "-t", "10", str(audio)], check=True)
    for path in (audio, mask, rejected):
        result = _ok(client.media.import_file(project=project, path=path))
        assert result["digest"] == _media_id(path), result
    voice_id = _media_id(audio)
    initial = _seed_scene(client, project, outbox, source, voice_id, _media_id(mask))
    assert _picture(initial, CLOSE) == _picture(initial, WIDE) == _media_id(source)
    _record("seeded", project=project, timeline=TIMELINE, document=DOC, picture=_media_id(source),
            revision=initial["base_parent"]["revision_id"], shots=sorted(initial["shots"]),
            occurrences=[p["occurrence_id"] for p in initial["placements"]])
    _switch(root, source_repo)
    _resume(client, project, document)
    assert _timeline(client, project, outbox).bundle == initial

    def plan(shot, **options):
        return _ok(shot_plan.set_plan(client, project, TIMELINE, shot, outbox_path=outbox, **options))

    edit = plan(CLOSE, patch={"status": "in_progress"}, add_takes=[{
        "generation": "fixture-rejected", "covers": ["LM"], "media": _media_id(rejected),
        "note": "creator rejected this fixture",
    }])
    assert CLOSE in _ok(shot_plan.list_plans(client, project, TIMELINE))["not_approved"]
    assert _picture(_timeline(client, project, outbox).bundle, CLOSE) == _media_id(source)
    assert edit["plan"]["status"] == "in_progress"
    _record("refused", revision=edit["revision_id"], generation="fixture-rejected",
            refused=_media_id(rejected), retained=_media_id(source))

    def place(t):
        t.clip("closeup-video").swap_asset(new_take)

    result = _timeline(client, project, outbox).commit(place, label="Explicitly accept fixture picture")
    assert result["status"] == "accepted", result
    after = _timeline(client, project, outbox).bundle
    assert _picture(after, CLOSE) == _media_id(new_take)
    approved = plan(CLOSE, patch={"status": "approved"}, add_takes=[{
        "generation": "fixture-picture", "covers": ["LM"], "media": _media_id(new_take),
        "note": "creator approved fixture-picture",
    }])
    assert _ok(shot_plan.show_plan(client, project, TIMELINE, CLOSE))["plan"] == approved["plan"]
    assert approved["plan"]["status"] == "approved"
    assert approved["plan"]["takes"][-1]["generation"] == "fixture-picture"
    _record("approved", revision=approved["revision_id"], generation="fixture-picture",
            picture=_media_id(new_take))
    kept = plan(WIDE, patch={"status": "approved"})
    assert "takes" not in kept["plan"]
    recorded = plan(WIDE, replace=True, patch={"method": ["V"], "status": "approved",
                   "inputs": {"voice": {"media": voice_id, "range": [8, 9.5]}}},
                    add_takes=[{"media": voice_id, "covers": ["V"], "range": [8, 9.5]}])
    assert recorded["plan"]["takes"][0]["media"] == voice_id
    _record("kept-and-voice", keep=kept["revision_id"], voice=recorded["revision_id"], media=voice_id)
    before_restart = _timeline(client, project, outbox).bundle
    assert _picture(before_restart, WIDE) == _media_id(source)
    assert before_restart["placements"] == initial["placements"]
    _resume(client, project, document)
    daemon.stop()
    opts = {"packs_root": root, "python_packages": host_packages(), "core_root": CORE_ROOT}
    pins = {k: read_pin(root / k / "PIN") for k in STOCK}
    install_group(source="", packs={}, remove=(RETAKE,), **opts)
    assert read_group(root).removals == (RETAKE,)
    assert set(read_group(root).paths) == set(STOCK)
    assert not _skill_ids(root)
    assert not (root / RETAKE).exists()
    _record("removed", packs=sorted(STOCK), document=DOC)
    daemon = real_runtime(authoring_profile="astrid")
    with open_client(daemon) as reopened:
        _resume(reopened, project, document)
        current = _timeline(reopened, project, outbox).bundle
        assert current == before_restart
        _record("reopened-without-retake", revision=current["base_parent"]["revision_id"], document=DOC)
    install_group(source=source_repo.bare.as_uri(), revision=source_repo.commit,
                  packs={RETAKE: RETAKE}, origin="user", **opts)
    assert read_group(root).removals == ()
    assert Counter(_skill_ids(root)) == Counter(SKILL_IDS)
    assert {k: read_pin(root / k / "PIN") for k in STOCK} == pins
    with open_client(daemon) as reopened:
        _resume(reopened, project, document)
        assert _timeline(reopened, project, outbox).bundle == before_restart
        before_dry_run = _import_tasks(reopened, project)
        _record("reinstalled", revision=current["base_parent"]["revision_id"], document=DOC,
                document_kind=CHECKLIST_KIND, document_version=document["version"], skills=sorted(_skill_ids(root)))
    _redub(root, daemon, project, current, _media_id(mask), voice_id, monkeypatch)
    with open_client(daemon) as checked:
        assert _import_tasks(checked, project) == before_dry_run
        assert _timeline(checked, project, outbox).bundle == before_restart
        _record("after-dry-run", project=project, unchanged_imports=before_dry_run,
                new_tasks=[], revision=current["base_parent"]["revision_id"])
