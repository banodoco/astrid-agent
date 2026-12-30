"""Plan 37 G1 — a recorded baseline of today's lineage, promotion and media add.

CPU only, against the in-process Runtime at the pinned commit. Nothing here
changes product code: the test *is* the executor, admitting a task that carries
the settlement effect today's SDK composes, claiming it and settling it the way
the Runtime's own variant-append suite does. Every node records today's
behaviour, so a later card can flip a known case with a one-line diff.
"""
from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace

import pytest

from astrid.core.contracts.schema import Output
from astrid.sdk.invocation import (
    _generation_publish_effect,
    _resolve_generation_variant,
)
from astrid.sdk.results import Capability
from astrid.sdk.timeline.sync import TimelineSession
from tests.core.generation.test_generate_target_journey import (  # noqa: F401
    loopback_comfy as comfy_loopback,
)
from tests.editing_conformance import test_commit_runtime_m1 as m1
from tests.helpers.runtime import vendored_runtime_commit

pytestmark = pytest.mark.integration

TIMELINE = "film"
# The Runtime settles a task's typed effect without owning the producer's pack,
# so G1 brings its own executor identity, exactly as the Runtime suite does.
CAPABILITY = "generation.g1-variant"
EXECUTOR = "worker-g1"
# A second identity: one executor may hold only one live claim, so a case that
# keeps an attempt open while another settles needs its own worker.
OTHER_EXECUTOR = "worker-g1-b"
IMAGE_PORT = "generated_images"


def _digest(value: bytes | str) -> str:
    data = value.encode() if isinstance(value, str) else value
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _output(value: bytes, *, name: str = IMAGE_PORT, media_type: str = "image/png") -> dict:
    """One managed settlement output, carried as bytes the Runtime ingests itself."""
    return {"name": name, "kind": "object", "digest": _digest(value), "media_type": media_type,
            "size": len(value), "data_base64": base64.b64encode(value).decode("ascii")}


def _capability() -> Capability:
    """The shipped image publication contract, as the SDK reads it today."""
    return Capability(
        id="generation.generate_image", capability_type="executor", native_kind="executor",
        handle=SimpleNamespace(),
        outputs=(Output(name=IMAGE_PORT, type="file", artifact_type="image"),),
    )


def _intent() -> dict:
    """The declared-sink generation intent one image generation admits."""
    return {
        "version": 1, "modality": "image", "partial_success_policy": "reject",
        "groups": [{"group_key": "main", "selectors": [
            {"selector": "main-0", "ordinal": 0, "variant_key": "original"}]}],
    }


@pytest.fixture
def runtime(tmp_path, monkeypatch, real_runtime):
    """A real Runtime daemon holding one project, one empty ``film`` timeline and this executor."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "client"))
    daemon = real_runtime(commit=vendored_runtime_commit(), authoring_profile="astrid")
    service = daemon.service
    project = service.create_project({"slug": "g1", "name": "G1"},
                                     idempotency_key="g1-project")["id"]
    service.create_timeline(project, TIMELINE, idempotency_key="g1-bootstrap")
    for executor in (EXECUTOR, OTHER_EXECUTOR):
        service.register_executor({"executor_id": executor, "capabilities": [CAPABILITY]},
                                  idempotency_key="g1-executor-" + executor)
    return SimpleNamespace(daemon=daemon, service=service, project=project, tmp=tmp_path,
                           client=m1.open_client(daemon))


def _admit(rt, *, key: str, effect: dict, inputs: list[str], executor: str = EXECUTOR) -> dict:
    rt.service.create_task({
        "capability_id": CAPABILITY, "capability_digest": _digest(CAPABILITY),
        "project": rt.project, "input_object_ids": inputs,
        "settlement_effect": effect, "idempotency_key": key,
    })
    return rt.service.claim_next(
        {"executor_id": executor, "capability_ids": [CAPABILITY],
         "runtime_epoch": rt.service.health()["runtime_epoch"]},
        idempotency_key=key + "-claim")


def _settle(rt, attempt: dict, outputs: list[dict], *, key: str, effect: dict) -> dict:
    return rt.service.settle_attempt(
        attempt["attempt_id"],
        {"lease_id": attempt["lease_id"], "fence": attempt["fence"],
         "runtime_epoch": attempt["runtime_epoch"], "outputs": outputs, "effect": effect},
        idempotency_key=key)


def _seed_generation(rt, *, slug: str, image: bytes = b"g1-source-image") -> dict:
    """Publish one generation and its original variant through the canonical door.

    Direct generation/variant publication is closed; ``generation.create_with_variant``
    is the only admitted way to open a lineage, so every case starts here.
    """
    effect = {"effect_type": "generation.create_with_variant", "target_id": rt.project,
              "payload": {"generation_type": "image", "metadata": {"prompt": "source"},
                          "variant_type": "original", "output_name": IMAGE_PORT,
                          "output_ordinal": 0, "primary_policy": "preserve"}}
    source = rt.service.ingest(rt.project, image, media_type="image/png",
                               idempotency_key=f"ingest-{slug}")
    attempt = _admit(rt, key=f"seed-{slug}", effect=effect, inputs=[source["data"]["digest"]])
    settled = _settle(rt, attempt, [_output(image)], key=f"seed-{slug}-settle", effect=effect)
    variant = settled["data"]["result"]["generation_variant"]
    return {"generation_id": variant["generation_id"], "variant_id": variant["variant_id"],
            "object_id": source["data"]["digest"]}


def _variant_context(rt, source: dict, *, primary: str) -> dict:
    """Today's public lineage/promotion controls, resolved against the real Runtime."""
    return _resolve_generation_variant(
        rt.client, project=rt.project,
        variant_of={"generation_id": source["generation_id"], "variant_id": source["variant_id"]},
        primary=primary)


def _parent(rt, result: dict) -> dict:
    """The accepted parent-composition payload the session just published."""
    revision = result["data"]["accepted_revision_id"]
    return rt.service.get_project_parent_composition_revision(
        rt.project, TIMELINE, revision)["payload"]


def _body(payload: dict, key: str) -> list[dict]:
    """A parent-composition collection, wherever the revision keeps it."""
    return payload.get(key, payload.get("config", {}).get(key, []))


def test_catalog_route_appends_one_variant_and_promotes_it(runtime):
    """G1 case 1 — the catalog publication controls: append, carrying lineage, then promote.

    Characterizes today: ``variant_of={generation_id, variant_id}`` with
    ``primary="promote"`` composes a ``generation.variant.append`` effect, the
    Runtime appends exactly one variant holding ``source_variant_id``, and that
    variant becomes the generation's only primary.
    """
    source = _seed_generation(runtime, slug="catalog")
    effect = _generation_publish_effect(
        _capability(), project=runtime.project, generation_intent=_intent(),
        variant_context=_variant_context(runtime, source, primary="promote"))
    assert effect["effect_type"] == "generation.variant.append"
    assert effect["target_id"] == source["generation_id"] and effect["expected_version"] == 1

    attempt = _admit(runtime, key="catalog", effect=effect, inputs=[source["object_id"]])
    assert attempt["expected_effect"] == effect
    result = _settle(runtime, attempt, [_output(b"promoted-image")],
                     key="catalog-settle", effect=effect)["data"]["result"]["generation_variant"]

    assert result["previous_primary_variant_id"] == source["variant_id"]
    assert result["new_primary_variant_id"] == result["variant_id"]
    variants = runtime.service.list_variants(source["generation_id"])["items"]
    appended = next(row for row in variants if row["variant_id"] == result["variant_id"])
    assert appended["metadata"]["source_variant_id"] == source["variant_id"]
    assert appended["metadata"]["primary_policy"] == "promote"
    assert [row["variant_id"] for row in variants
            if row["metadata"].get("is_primary") is True] == [result["variant_id"]]
    assert runtime.service.get_generation(source["generation_id"])["version"] == 2


def test_workflow_target_route_refuses_the_lineage_controls(comfy_loopback, runtime):
    """G1 case 2 — the workflow/target route with a fake attached ComfyUI.

    Characterizes today: the route does not carry the lineage at all. ``variant_of``
    and ``primary`` reach the workflow build as requested controls, the bound
    workflow declares no such port, and the call refuses with
    ``ValueError: workflow has no binding for requested controls: primary, variant_of``
    before anything is prepared or submitted to the attached target.

    Recorded as a pass rather than a strict xfail because ``tests/lanes.py``'s skip
    guard rejects any ``xfail`` outright ("an xfail hides the result"). The flip G4
    must make: this node becomes the composition assertion — the route accepts the
    controls and carries ``generation.variant.append`` (source variant + promote).
    """
    from astrid.sdk.generation import GenerationFacade

    with pytest.raises(ValueError, match=r"no binding for requested controls: primary, variant_of"):
        GenerationFacade().image(
            model="z-image", prompt="one boat", placement=comfy_loopback.url, dry_run=True,
            variant_of={"generation_id": "generation-1", "variant_id": "variant-1"},
            primary="promote")
    # Refused before admission: the target got no prompt and the Runtime holds no task.
    assert comfy_loopback.prompts == []
    assert runtime.service.list_project_tasks(runtime.project)["items"] == []


def test_stale_variant_append_settlement_refuses_and_keeps_nothing(runtime):
    """G1 case 3 (D7) — a variant admitted at version N settles after the generation moved.

    Characterizes today: the Runtime refuses the stale append with its generation
    version CAS, and that refusal is all-or-nothing — the refused output leaves no
    CAS object, no project catalog row, no variant and no version bump behind.
    """
    from runtime_protocol.errors import ConflictError

    source = _seed_generation(runtime, slug="stale")
    context = _variant_context(runtime, source, primary="preserve")
    stale = _generation_publish_effect(_capability(), project=runtime.project,
                                       generation_intent=_intent(), variant_context=context)
    assert stale["expected_version"] == 1
    stale_attempt = _admit(runtime, key="stale", effect=stale, inputs=[source["object_id"]])

    # A different variant to the same generation settles first: version 1 -> 2.
    other = {**stale, "payload": {**stale["payload"], "variant_type": "other"}}
    other_attempt = _admit(runtime, key="other", effect=other, inputs=[source["object_id"]],
                           executor=OTHER_EXECUTOR)
    _settle(runtime, other_attempt, [_output(b"other-image")], key="other-settle", effect=other)
    assert runtime.service.get_generation(source["generation_id"])["version"] == 2

    refused = _output(b"stale-image")
    with pytest.raises(ConflictError, match="stale settlement effect target generation version"):
        _settle(runtime, stale_attempt, [refused], key="stale-settle", effect=stale)

    digest = refused["digest"].removeprefix("sha256:")
    assert not runtime.service.cas.path_for(digest).exists()
    assert runtime.service.store.conn.execute(
        "SELECT 1 FROM objects WHERE digest=?", (digest,)).fetchone() is None
    assert runtime.service.store.conn.execute(
        "SELECT 1 FROM project_objects WHERE project_id=? AND digest=?",
        (runtime.project, digest)).fetchone() is None
    variants = runtime.service.list_variants(source["generation_id"])["items"]
    assert sorted(row["object_id"] for row in variants) == sorted(
        [source["object_id"], _digest(b"other-image")])
    assert runtime.service.get_generation(source["generation_id"])["version"] == 2


def _catalog_selection(rt, slug: str) -> tuple[dict, dict]:
    """A fresh generation's variant pinned as the exact immutable media selection."""
    source = _seed_generation(rt, slug=slug)
    # The caller's immutable selection is whatever the Runtime pins for the variant;
    # this mirrors the catalog branch of ``media_add`` itself.
    from astrid.sdk.timeline_media_replacement import _plain

    pinned = _plain(rt.client._remote._transport.get_project_media_selection(
        rt.project, {"asset": source["variant_id"], "generation_id": source["generation_id"],
                     "variant_id": source["variant_id"]}))
    assert pinned["object_id"] == source["object_id"]
    return source, dict(pinned)


def test_media_add_with_a_generation_variant_lands_one_clip(runtime):
    """G1 case 4 — a managed generation variant placed on the default visual track.

    Characterizes today: ``add_media(source={asset, generation_id, variant_id, ...},
    on=2.0, duration=5.0, track="V1")`` lands exactly one parent clip on ``V1``.
    """
    _source, selection = _catalog_selection(runtime, "media-v1")
    session = TimelineSession.open(runtime.project, TIMELINE, client=runtime.client,
                                   outbox_path=runtime.tmp / "media-v1.json")
    result = session.add_media(source=selection, on=2.0, duration=5.0, track="V1",
                               idempotency_key="g1-media-v1")

    assert result["data"]["status"] == "accepted", result
    payload = _parent(runtime, result)
    clips = _body(payload, "clips")
    placed = [clip for clip in clips if clip.get("asset") == selection["asset"]]
    assert len(placed) == 1, clips
    assert (placed[0]["track"], placed[0]["at"], placed[0]["hold"]) == ("V1", 2.0, 5.0)


def test_media_add_creates_a_missing_track(runtime):
    """G1 case 5 — the same call naming a missing track creates that track first.

    Characterizes today: ``track="V9"`` is not a refusal; the session admits one
    ``track.create`` plus the clip in a single batch, so the clip lands on ``V9``.
    """
    _source, selection = _catalog_selection(runtime, "media-v9")
    session = TimelineSession.open(runtime.project, TIMELINE, client=runtime.client,
                                   outbox_path=runtime.tmp / "media-v9.json")
    result = session.add_media(source=selection, on=2.0, duration=5.0, track="V9",
                               idempotency_key="g1-media-v9")

    assert result["data"]["status"] == "accepted", result
    payload = _parent(runtime, result)
    tracks = _body(payload, "tracks")
    created = next(row for row in tracks if row.get("id") == "V9")
    assert created["kind"] == "visual" and created["label"] == "V9"
    assert {row.get("id") for row in tracks} >= {"V1", "A1", "V9"}
    clips = _body(payload, "clips")
    placed = [clip for clip in clips if clip.get("track") == "V9"]
    assert len(placed) == 1, clips
    assert (placed[0]["at"], placed[0]["hold"]) == (2.0, 5.0)
