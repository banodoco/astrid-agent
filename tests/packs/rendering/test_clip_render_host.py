"""CR-3d: SDK orchestration exposed to the host without browser authority."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_protocol.errors import LeaseError
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore
from runtime_protocol.timeline_commit_store import TimelineCommitStore, digest, request_identity
from runtime_protocol.timeline_commit_validation import validate_commit_value

from astrid.core.element.catalog import _element_revision
from astrid.core.element.registry import load_default_registry
from astrid.core.rendering.verified_source import SOURCE_ENV, PreparedTimelineInputs
from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
    CLIP_OUTPUTS,
    execute_clip_task,
)
from astrid.sdk.invocation import invoke_host_clip_render
from tests.packs.rendering.test_clip_render import _digest, _host_selection, _lease, _output
from tests.packs.rendering.test_python_element_adapter import (
    _clip,
    _element_only_timeline,
    _load,
    pack,
)


def _decode_webm(payload: bytes, path: Path) -> bytes:
    """Decoded RGBA frames of one VP9-alpha copy, through the libvpx decoder."""

    path.write_bytes(payload)
    return subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(path),
                           "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True,
                          capture_output=True).stdout


class ClipCase:
    def __init__(self, service, pack, tmp_path, monkeypatch):
        self.service, self.pack, self.tmp_path, self.monkeypatch = service, pack, tmp_path, monkeypatch
        self.project = service.create_project({"slug": "clip-http", "name": "Clip HTTP"}, idempotency_key="project")["id"]
        service.create_timeline(self.project, "timeline-1", idempotency_key="timeline")
        self.commits = TimelineCommitStore(service.store, validate_prepared=lambda value: validate_commit_value(value, "PreparedCommit"))
        self.commits.bootstrap(self.project, "timeline-1", authorize=lambda: None)
        _load(pack)
        definition = load_default_registry().get("effect", "py-square", pack_id="py_fixture")
        clip = _clip("clip-1", 2, track="video")
        clip.pop("hold")
        clip.update({"from": .2, "to": .6, "elementRef": {
            "packId": "py_fixture", "kind": "effect", "id": "py-square", "revision": _element_revision(definition),
        }})
        self.config = _element_only_timeline(clip)
        self.publish("revision-1")
        for cap in (CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY):
            service.register_capability({"capability_id": cap, "definition_digest": _digest(cap.encode())})
        for worker in ("worker-a", "worker-b"):
            service.register_executor({"executor_id": worker, "capabilities": [CLIP_CHECK_CAPABILITY, CLIP_COPY_CAPABILITY]},
                                      idempotency_key=worker)
        self.host, self.record = _host_selection(pack, b"")
        self.host.client = SimpleNamespace(get_object=lambda digest: service.object(digest)[1])
        self.client = SimpleNamespace(
            tasks=SimpleNamespace(show=lambda task: service._task_resource(service.task(task)),
                list=lambda project, **kw: (lambda p: (p["items"], p.get("next_cursor")))(service.list_project_tasks(project, **kw)),
                list_managed_outputs=service.managed_outputs),
            media=SimpleNamespace(read_bytes=lambda digest: service.object(digest)[1]),
        )

    def publish(self, revision):
        head = self.commits.head(self.project, "timeline-1")
        document = self.commits.revision_closure(self.project, "timeline-1", head["revision_id"])
        before = copy.deepcopy(document["parent_revision"]["payload"])
        payload = {"config": copy.deepcopy(self.config), "registry": {"assets": {}},
                   "clips": copy.deepcopy(self.config["clips"]), "occurrences": []}
        document["parent_revision"] = {"revision_id": revision, "payload": payload, "content_digest": digest(payload)}
        command = {"schema_version": 1, "op": "fixture.clip-source", "version": "1", "select": None, "args": {}}
        request = {"api_version": 1, "project_id": self.project, "timeline_id": "timeline-1",
                   "base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"], "commands": [command]}
        context = {"request": request, "invocation": {"operation": "commitTimeline",
                   "path": f"/v1/projects/{self.project}/timelines/timeline-1/commit", "body": copy.deepcopy(request)},
                   "idempotency_key": revision, "realm_id": self.service.realm["id"], "publisher": "clip-http-fixture"}
        context["request_hash"] = request_identity(context)
        record = {"ordinal": 0, "command": command, "writes": [
            {"ref": "parent", "path": [key], "before": {"state": "present", "value": before[key]},
             "after": {"state": "present", "value": value}} for key, value in payload.items()],
            "reads": [], "selections": [], "bindings": [], "created": [], "dependencies": [], "derived_writes": []}
        accepted = self.commits.accept(context, {
            "expected_head": head, "canonical_document": document, "document_digest": digest(document),
            "records": {"schema_version": 1, "commands": [record], "undo_of": [], "restored_from": None},
            "id_map": {}, "semantic_events": [], "provider_version": "clip-http-fixture", "compiler_version": "clip-http-fixture",
        }, authorize=lambda: None)
        assert accepted["data"]["status"] == "accepted"
        self.revision = revision
        self.snapshot = {"config": copy.deepcopy(self.config), "registry": {"assets": {}}}
        self.authority = {"project_id": self.project, "timeline_id": "timeline-1",
                          "parent_revision_id": revision, "parent_content_digest": digest(payload),
                          "config_version": self.service.get_project_timeline(self.project, "timeline-1")["version"]}

    def submit(self, capability, inputs, key):
        value = self.service.create_task({"project": self.project, "capability_id": capability,
            "capability_digest": _digest(capability.encode()), "input_object_ids": [],
            "idempotency_key": key, "spec": {"inputs": inputs}}, enforce_readiness=True)
        return self.service._task_resource(value)

    def request(self, key="request", *, lookup=False, quality="full"):
        return invoke_host_clip_render(self.client, snapshot=self.snapshot, authority=self.authority,
            clip="clip-1", submit=self.submit, idempotency_key=key, lookup_only=lookup, quality=quality)

    def claim(self, capability, *, worker="worker-a"):
        claim = self.service.claim_next({"executor_id": worker, "capability_ids": [capability],
            "runtime_epoch": self.service.health()["runtime_epoch"]})
        assert claim is not None and claim.get("attempt_id"), claim
        return claim

    def run_clip_task(self, capability, *, out, values=None):
        """Run the pack's real clip task once for the frozen inputs."""
        values = dict(self.frozen["values"] if values is None else values)
        identity = execute_clip_task(timeline=self.frozen["timeline"],
            assets_registry=self.frozen["assets_registry"], clip_id=values["clip"], out=out,
            mode="check" if capability == CLIP_CHECK_CAPABILITY else "render",
            expected_identity=values.get("expected_identity"), quality=values.get("quality", "full"))
        manifest = json.loads((out / "manifest.json").read_text())
        types = {"clip_identity": "application/json", "clip_copy": "video/webm", "contact_sheet": "image/png"}
        outputs = [_output(row["name"], (out / row["path"]).read_bytes(), row["path"], types[row["name"]], i)
                   for i, row in enumerate(manifest["outputs"])]
        return identity, outputs

    def execute(self, claim):
        task = self.service._task_resource(self.service.task(claim["task_id"]))
        capability = task["capability_id"]
        record = SimpleNamespace(id=capability, definition=self.record.definition)
        # Actual claim-owned frozen reference crosses the unchanged source,
        # origin, digest and materialization gates before the real renderer.
        selected = self.host._selected_pack_map(record, task_data=claim)
        attempt = self.tmp_path / claim["attempt_id"]
        attempt.mkdir()
        with self.monkeypatch.context() as environment:
            environment.setenv("ASTRID_SELECTED_PACK_MAP", json.dumps(selected))
            prepared = self.host._materialize_inputs(claim["spec"], attempt,
                                                    authorized_input_object_ids=claim["input_object_ids"])
            values = claim["spec"]["spec"]["inputs"]
            env = {}
            PreparedTimelineInputs.handoff_source(prepared, env)
            environment.setenv(SOURCE_ENV, env[SOURCE_ENV])
            self.frozen = {"timeline": Path(prepared["timeline"]),
                           "assets_registry": Path(prepared["assets_registry"]),
                           "values": dict(values),
                           "environment": {"ASTRID_SELECTED_PACK_MAP": json.dumps(selected),
                                           SOURCE_ENV: env[SOURCE_ENV]}}
            return self.run_clip_task(capability, out=attempt / "outputs")

    def regenerate_copy(self, *, quality, expected_identity):
        """Render the same frozen copy again, outside admission, into a fresh directory."""
        out = self.tmp_path / "regenerated-copy"
        out.mkdir()
        values = {**self.frozen["values"], "quality": quality, "expected_identity": expected_identity}
        with self.monkeypatch.context() as environment:
            for key, value in self.frozen["environment"].items():
                environment.setenv(key, value)
            identity, outputs = self.run_clip_task(CLIP_COPY_CAPABILITY, out=out, values=values)
        return identity, (out / CLIP_OUTPUTS["clip_copy"]).read_bytes()

    def settle(self, claim, outputs):
        return self.service.settle_attempt(claim["attempt_id"], {**_lease(claim), "outputs": outputs},
                                          idempotency_key=claim["attempt_id"] + "-settle")

    def run(self, capability):
        claim = self.claim(capability)
        identity, outputs = self.execute(claim)
        self.settle(claim, outputs)
        return identity, claim


@pytest.fixture
def clip_case(pack, tmp_path, monkeypatch):
    from runtime_protocol import store as runtime_store

    # The test process renders synchronously between claim and settle, so the
    # claim's lease must cover a real render on a shared, slower venue.
    monkeypatch.setattr(runtime_store, "LEASE_SECONDS", 600)
    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        yield ClipCase(service, pack, tmp_path, monkeypatch)
    finally:
        service.close()


def test_host_orchestration_replays_check_and_copy_without_local_output_paths(clip_case):
    case = clip_case
    pending = case.request()
    assert pending["phase"] == "check" and pending["task"]["state"] == "queued"
    assert pending["copy"] is None
    assert case.request()["task"]["task_id"] == pending["task"]["task_id"]
    identity, _ = case.run(CLIP_CHECK_CAPABILITY)
    rendering = case.request()
    assert rendering["phase"] == "copy" and rendering["task"]["state"] == "queued"
    assert case.request()["task"]["task_id"] == rendering["task"]["task_id"]
    checked, _ = case.run(CLIP_COPY_CAPABILITY)
    complete = case.request()
    assert checked == identity == complete["copy"]["render_identity"]
    assert complete["phase"] == "complete" and complete["copy"]["current"] is True
    assert set(complete["copy"]["outputs"]) == {"clip_copy", "contact_sheet"}
    assert all("path" not in value and value["object_id"].startswith("sha256:")
               for value in complete["copy"]["outputs"].values())
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_host_lookup_checks_but_never_admits_copy_and_preserves_settlement_refusal(clip_case):
    case = clip_case
    assert case.request(lookup=True)["phase"] == "check"
    claim = case.claim(CLIP_CHECK_CAPABILITY)
    _, outputs = case.execute(claim)
    with pytest.raises(LeaseError):
        case.service.settle_attempt(claim["attempt_id"], {**_lease(claim), "fence": claim["fence"] + 1,
            "outputs": outputs}, idempotency_key="wrong-fence")
    assert case.request(lookup=True)["phase"] == "check"
    case.settle(claim, outputs)
    found = case.request(lookup=True)
    assert found["phase"] == "complete" and found["copy"] is None
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


# Each managed copy rescans packs and re-renders through the host.
@pytest.mark.timeout(600)
def test_preview_and_full_share_trimmed_frames_and_reuse_only_matching_quality(clip_case):
    import shutil
    import subprocess
    from PIL import Image
    from tests.packs.rendering.test_python_element_adapter import W, H, FPS

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")
    case = clip_case
    color = (40, 160, 80)
    case.config["clips"][0]["params"]["color"] = [*color, 255]
    case.publish("revision-2")

    def render(quality):
        key = quality
        check = case.request(key, quality=quality)
        assert check["phase"] == "check"
        assert check["task"]["spec"]["spec"]["inputs"]["quality"] == quality
        identity, _ = case.run(CLIP_CHECK_CAPABILITY)
        queued = case.request(key, quality=quality)
        assert queued["phase"] == "copy"
        assert queued["task"]["spec"]["spec"]["inputs"]["quality"] == quality
        actual, _ = case.run(CLIP_COPY_CAPABILITY)
        result = case.request(key, quality=quality)
        assert result["phase"] == "complete" and result["copy"]["current"] is True
        assert actual == identity == result["copy"]["render_identity"]
        return result["copy"]

    preview = render("preview")
    full = render("full")
    assert preview["render_identity"] != full["render_identity"]
    assert preview["outputs"]["clip_copy"]["object_id"] != full["outputs"]["clip_copy"]["object_id"]
    assert case.request("preview", quality="preview")["copy"] == preview
    assert case.request("preview-again", quality="preview")["phase"] == "check"
    case.run(CLIP_CHECK_CAPABILITY)
    assert case.request("preview-again", quality="preview")["copy"] == preview
    assert case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 5

    def decode(copy, name, size):
        path = case.tmp_path / (name + ".webm")
        path.write_bytes(case.service.object(copy["outputs"]["clip_copy"]["object_id"])[1])
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,avg_frame_rate", "-of", "json", str(path)],
            check=True, capture_output=True).stdout)["streams"][0]
        assert (info["width"], info["height"]) == size
        assert info["avg_frame_rate"] == f"{FPS}/1"
        raw = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(path),
            "-f", "rawvideo", "-pix_fmt", "rgba", "-"], check=True, capture_output=True).stdout
        length = size[0] * size[1] * 4
        assert len(raw) == 4 * length
        return [Image.frombytes("RGBA", size, raw[n*length:(n+1)*length]).resize((W, H), Image.Resampling.NEAREST)
                for n in range(4)]

    final_frames = decode(full, "full", (W, H))
    preview_frames = decode(preview, "preview", ((W+1)//2, (H+1)//2))
    for index, (final, proxy) in enumerate(zip(final_frames, preview_frames)):
        # The trimmed window starts at source frame two; the square advances 4 px/frame.
        inside = (20 + 4*index, 20)
        for frame in (final, proxy):
            pixel = frame.getpixel(inside)
            assert all(abs(actual - expected) <= 8 for actual, expected in zip(pixel[:3], color))
            assert abs(pixel[3] - 255) <= 2
            assert frame.getpixel((4, 20))[3] <= 2
            # Distinguish every exact source frame, not just the endpoints.
            # A one-frame error moves the square by four pixels and flips
            # one of these interior/exterior alpha samples.
            left = 12 + 4*index
            assert frame.getpixel((left - 2, 20))[3] <= 2
            assert frame.getpixel((left + 2, 20))[3] >= 253
            assert frame.getpixel((left + 17, 20))[3] >= 253
            assert frame.getpixel((left + 21, 20))[3] <= 2
        assert all(abs(a-b) <= 8 for a, b in zip(final.getpixel(inside)[:3], proxy.getpixel(inside)[:3]))
        assert abs(final.getpixel(inside)[3] - proxy.getpixel(inside)[3]) <= 2
    for frames in (final_frames, preview_frames):
        assert frames[0].getpixel((14, 20))[3] >= 253
        assert frames[-1].getpixel((14, 20))[3] <= 2


# Each managed copy rescans packs and re-renders through the host.
@pytest.mark.timeout(600)
def test_managed_preview_and_full_publish_distinct_windows_and_reuse_them(clip_case, monkeypatch):
    """The managed copy path publishes one window per quality and then reuses it.

    Driving real managed preview and full requests, the adapter renders each
    distinct window once; a second copy for the same revision and quality is
    re-encoded from the retained intermediate instead of rendering again.
    Identical trimmed source frames for the two copies are compared in
    ``test_preview_and_full_share_trimmed_frames_and_reuse_only_matching_quality``.
    """
    import shutil

    case = clip_case
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements, python_adapter

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    renders = []
    original_render = python_adapter.render_window

    def counted(*args, **kwargs):
        renders.append(args[0])
        return original_render(*args, **kwargs)

    reads = []
    original_read = elements._WindowCache.read

    def observed_read(window_cache, key, destination):
        hit = original_read(window_cache, key, destination)
        reads.append((key, hit))
        return hit

    monkeypatch.setattr(python_adapter, "render_window", counted)
    monkeypatch.setattr(elements._WindowCache, "read", observed_read)

    def published():
        return sorted(path.parent.name for path in elements.cache_root().glob("*/entry.json"))

    def copy(quality):
        assert case.request(quality, quality=quality)["phase"] == "check"
        identity, _ = case.run(CLIP_CHECK_CAPABILITY)
        assert case.request(quality, quality=quality)["phase"] == "copy"
        rendered, _ = case.run(CLIP_COPY_CAPABILITY)
        assert rendered == identity
        complete = case.request(quality, quality=quality)
        assert complete["phase"] == "complete" and complete["copy"]["current"] is True
        return identity, complete["copy"]

    preview_identity, preview_copy = copy("preview")
    preview_windows = published()
    assert len(preview_windows) == 1
    assert reads == [(preview_windows[0], False)]
    assert len(renders) == 1

    full_identity, _ = copy("full")
    full_windows = published()
    assert preview_identity != full_identity
    assert len(full_windows) == 2
    assert reads[-1] == ((set(full_windows) - set(preview_windows)).pop(), False)
    assert len(renders) == 2

    # Force the copy to be regenerated for the same revision and quality: the
    # published window is reused and no adapter runs again.
    regenerated_identity, regenerated = case.regenerate_copy(
        quality="preview", expected_identity=preview_identity)
    assert regenerated_identity == preview_identity
    assert reads[-1] == (preview_windows[0], True)
    assert published() == full_windows
    assert len(renders) == 2

    retained = case.service.object(preview_copy["outputs"]["clip_copy"]["object_id"])[1]
    frames = _decode_webm(regenerated, case.tmp_path / "regenerated.webm")
    assert frames and frames == _decode_webm(retained, case.tmp_path / "retained.webm")


def test_unrelated_edit_keeps_the_checked_identity_and_reuses_the_settled_copy(clip_case):
    case = clip_case
    case.request("first")
    identity, _ = case.run(CLIP_CHECK_CAPABILITY)
    case.request("first")
    case.run(CLIP_COPY_CAPABILITY)
    # A different track and an unrelated clip change the saved revision and the
    # whole snapshot, but nothing this clip draws against.
    case.config["tracks"].append({"id": "other", "kind": "visual", "label": "Other"})
    case.config["clips"].append(_clip("clip-2", 2, track="other"))
    case.publish("revision-2")
    assert case.request("second")["phase"] == "check"
    again, _ = case.run(CLIP_CHECK_CAPABILITY)
    assert again == identity
    reused = case.request("second")
    assert reused["revision_id"] == "revision-2"
    assert reused["phase"] == "complete" and reused["copy"]["current"] is True
    assert reused["copy"]["render_identity"] == identity


def test_a_change_to_the_clip_itself_changes_its_checked_identity(clip_case):
    case = clip_case
    case.request("first")
    identity, _ = case.run(CLIP_CHECK_CAPABILITY)
    case.config["clips"][0]["params"]["color"] = [1, 2, 3, 255]
    case.publish("revision-2")
    case.request("second")
    changed, _ = case.run(CLIP_CHECK_CAPABILITY)
    assert changed != identity


def test_last_verified_copy_survives_revisions_and_is_never_returned_for_a_failed_check(clip_case):
    from astrid.sdk.invocation import lookup_clip_copy

    case = clip_case
    case.request("old")
    case.run(CLIP_CHECK_CAPABILITY)
    case.request("old")
    identity, _ = case.run(CLIP_COPY_CAPABILITY)
    first = case.request("old")
    assert first["phase"] == "complete" and first["copy"]["current"] is True
    where = dict(timeline_id="timeline-1", clip_id="clip-1", render_identity="0" * 64)

    case.config["clips"][0]["params"]["size"] = 21
    case.publish("revision-2")
    pending = case.request("new", lookup=True)
    assert pending["phase"] == "check" and pending["copy"] is None
    failing = case.claim(CLIP_CHECK_CAPABILITY, worker="worker-b")
    case.service.fail_attempt(failing["attempt_id"], {**_lease(failing),
        "error": {"code": "executor_failed", "message": "fixture failure"}}, idempotency_key="fail-check")
    failed = case.request("new", lookup=True)
    assert failed["task"]["state"] == "failed" and failed["phase"] == "check" and failed["copy"] is None
    # The failed check leaves the verified copy in place for a later revision.
    kept = lookup_clip_copy(case.client, project=case.project, **where)
    assert kept["render_identity"] == identity and kept["current"] is False

    case.config["clips"][0]["params"]["size"] = 22
    case.publish("revision-3")
    assert case.request("newer", lookup=True)["copy"] is None
    case.run(CLIP_CHECK_CAPABILITY)
    found = case.request("newer", lookup=True)
    assert found["phase"] == "complete" and found["revision_id"] == "revision-3"
    assert found["copy"]["render_identity"] == identity and found["copy"]["current"] is False

    other = case.service.create_project({"slug": "other", "name": "Other"}, idempotency_key="other")["id"]
    assert lookup_clip_copy(case.client, project=other, **where) is None
    assert lookup_clip_copy(case.client, project=case.project, **{**where, "clip_id": "clip-2"}) is None
    assert lookup_clip_copy(case.client, project=case.project, **{**where, "timeline_id": "timeline-2"}) is None


@pytest.mark.parametrize("quality", ["unknown", "", None, 1, True, []])
def test_host_refuses_unknown_quality_before_admission(clip_case, quality):
    from astrid.sdk.exceptions import CapabilityValidationError

    with pytest.raises(CapabilityValidationError, match="quality"):
        clip_case.request(quality=quality)
    assert clip_case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_managed_copy_is_declared_still_only_for_safari_with_no_mov_variant():
    """Retain the limitation until a MOV variant is proved in a real WebKit Player."""
    import yaml

    manifest = yaml.safe_load((Path(__file__).parents[3] / "astrid/packs/rendering/pack.yaml").read_text())
    outputs = manifest["actions"]["clip_copy"]["outputs"]
    assert {o["name"]: o["path_template"] for o in outputs} == {
        name: "{out}/" + filename for name, filename in CLIP_OUTPUTS.items()}
    assert CLIP_OUTPUTS == {"clip_copy": "clip.webm", "contact_sheet": "contact-sheet.png"}
    assert not any(o["path_template"].lower().endswith((".mov", ".mp4")) for o in outputs)
