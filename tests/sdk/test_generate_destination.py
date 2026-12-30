"""Plan 37 G4 — one ``generate`` call applies the whole destination.

CPU only, against the in-process Runtime at the pinned commit, with a fake
attached ComfyUI as the only stand-in for a generator and one stand-in worker
that claims each admitted task and settles it. The composition, the Runtime
settlement effects and the timeline commit are all production code.

The retired spellings (``variant_of=``/``primary=`` request controls) are gone:
lineage and promotion come from the ``destination``, which is why the workflow
and target route carries them here (Plan 37 D3, G1 case 2 flipped).
"""
from __future__ import annotations

import base64
import hashlib
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk.exceptions import CapabilityPreconditionError, CapabilityValidationError
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.timeline.sync import TimelineSession
from tests.core.generation.test_generate_target_journey import (  # noqa: F401
    loopback_comfy as comfy_loopback,
)
from tests.editing_conformance import test_commit_runtime_m1 as m1
from tests.helpers.runtime import vendored_runtime_commit

pytestmark = pytest.mark.integration

TIMELINE = "film"
# One capability: the workflow facade's prepared run, which is the route the
# catalog, the target and speech all reach.
VIBECOMFY = "vibecomfy.run"
SEED = "generation.g4-seed"
WORKER = "worker-g4"
SEED_WORKER = "worker-g4-seed"
IMAGE_PORT = "generated_images"
PACK = Path(__file__).resolve().parents[2] / "astrid" / "packs" / "vibecomfy"
GENERATED = b"g4-generated-image"


def _digest(value: bytes | str) -> str:
    data = value.encode() if isinstance(value, str) else value
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _output(value: bytes, *, name: str = IMAGE_PORT, media_type: str = "image/png") -> dict:
    """One managed settlement output, carried as bytes the Runtime ingests itself."""
    return {"name": name, "kind": "object", "digest": _digest(value), "media_type": media_type,
            "size": len(value), "data_base64": base64.b64encode(value).decode("ascii")}


class _Generator:
    """The one stand-in generator: claim each admitted task, settle it, stop.

    ``before_settle`` is the hook between claim and settlement, so a case can
    move the timeline under a run that is already in flight.
    """

    def __init__(self, rt, *, capability: str = VIBECOMFY, executor: str = WORKER,
                 image: bytes = GENERATED):
        self.rt = rt
        self.capability = capability
        self.executor = executor
        self.image = image
        self.stop = threading.Event()
        self.before_settle = None
        self.attempts: list[dict] = []
        self.failure: BaseException | None = None

    def _claim(self):
        return self.rt.service.claim_next(
            {"executor_id": self.executor, "capability_ids": [self.capability],
             "runtime_epoch": self.rt.service.health()["runtime_epoch"]},
            idempotency_key="g4-claim-" + uuid.uuid4().hex,
        )

    def _settlement(self, attempt: dict) -> dict:
        effect = attempt.get("expected_effect") or {}
        payload = effect.get("payload") or {}
        # A variant append names its port; a new generation names it per selector,
        # and its output carries the whole declared selector identity, because the
        # Runtime matches a ``generation.publish_v1`` output on the canonical
        # ``(output_port, group_key, variant_key, ordinal)`` the production host
        # stamps from the admitted intent.
        groups = payload.get("groups") or []
        selector = (groups[0].get("selectors") or [{}])[0] if groups else {}
        name = payload.get("output_name") or selector.get("output_port") or IMAGE_PORT
        output = _output(self.image, name=name)
        if "output_name" not in payload:
            output["output_port"] = name
            output["group_key"] = groups[0]["group_key"]
            output["variant_key"] = selector.get("variant_key", "original")
            output["ordinal"] = selector.get("ordinal", 0)
        return {
            "lease_id": attempt["lease_id"], "fence": attempt["fence"],
            "runtime_epoch": attempt["runtime_epoch"],
            "outputs": [output], "effect": effect,
        }

    def run(self):
        try:
            while not self.stop.is_set():
                attempt = self._claim()
                if not attempt:
                    time.sleep(0.01)
                    continue
                self.attempts.append(attempt)
                if self.before_settle is not None:
                    self.before_settle(attempt)
                self.rt.service.settle_attempt(
                    attempt["attempt_id"], self._settlement(attempt),
                    idempotency_key="g4-settle-" + uuid.uuid4().hex,
                )
        except BaseException as error:  # re-raised by the fixture, never swallowed
            self.failure = error
            print("GENERATOR-FAILED", repr(error), file=sys.stderr)


@contextmanager
def _generator(rt, **kwargs):
    """Run the stand-in generator for the duration of one call."""
    generator = _Generator(rt, **kwargs)
    thread = threading.Thread(target=generator.run, daemon=True)
    thread.start()
    try:
        yield generator
    finally:
        generator.stop.set()
        thread.join(timeout=30)
        assert not thread.is_alive()
    if generator.failure is not None:
        print("GENERATOR-FAILED", generator.failure, file=sys.stderr)
        raise generator.failure


@pytest.fixture
def rt(tmp_path, monkeypatch, real_runtime, comfy_loopback):
    """A real Runtime holding two projects, the ``film`` timeline and one saved target."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "client"))
    daemon = real_runtime(commit=vendored_runtime_commit(), authoring_profile="astrid")
    service = daemon.service
    project = service.create_project({"slug": "g4", "name": "G4"},
                                     idempotency_key="g4-project")["id"]
    other = service.create_project({"slug": "g4-other", "name": "G4 other"},
                                   idempotency_key="g4-other")["id"]
    service.create_timeline(project, TIMELINE, idempotency_key="g4-bootstrap")
    for executor, capabilities in ((WORKER, [VIBECOMFY]), (SEED_WORKER, [SEED])):
        service.register_executor({"executor_id": executor, "capabilities": capabilities},
                                  idempotency_key="g4-executor-" + executor)
    # The fake attached ComfyUI is the only replacement for a real generator.
    import vibecomfy
    from astrid.core.generation import targets
    from vibecomfy.runtime.session import current_source_content_digest, current_source_revision

    monkeypatch.setenv("ASTRID_VIBECOMFY_CHECKOUT", str(Path(vibecomfy.__file__).resolve().parents[1]))
    monkeypatch.setenv("ASTRID_VIBECOMFY_CANDIDATE_KIND", "local_snapshot")
    monkeypatch.setenv("ASTRID_VIBECOMFY_CANDIDATE_REVISION", current_source_revision())
    monkeypatch.setenv("ASTRID_VIBECOMFY_CANDIDATE_CONTENT_DIGEST", current_source_content_digest())
    targets.save_target(targets.TargetRecord(endpoint=comfy_loopback.url))
    client = m1.open_client(daemon)
    # The production owner keeps the observer budget; bound only the wait so a
    # task nobody claims fails this CPU journey instead of hanging.
    invoke_result = client.invoke_result

    def bounded_invoke(*args, **kwargs):
        kwargs["timeout_seconds"] = 45.0
        kwargs["poll_seconds"] = 0.02
        return invoke_result(*args, **kwargs)

    monkeypatch.setattr(client, "invoke_result", bounded_invoke)
    return SimpleNamespace(daemon=daemon, service=service, project=project, other=other,
                           tmp=tmp_path, client=client, comfy=comfy_loopback)


def _generate(rt, *, project=None, **kwargs):
    """One ``generate.image`` call through the public facade, on this Runtime."""
    return GenerationFacade().image(
        model="z-image", prompt="one boat", placement="auto",
        client=rt.client, project=project or rt.project, **kwargs)


def _destination(rt, **parts):
    """A destination naming this Runtime's ``film`` timeline and its visual track."""
    return {"timeline": {"timeline": TIMELINE, "track": "V1", "at": 0.0, **parts}}


def _seed_generation(rt, *, slug: str, project: str | None = None, image: bytes = b"g4-source-image") -> dict:
    """Publish one generation and its original variant through the canonical door."""
    effect = {"effect_type": "generation.create_with_variant", "target_id": project or rt.project,
              "payload": {"generation_type": "image", "metadata": {"prompt": "source"},
                          "variant_type": "original", "output_name": IMAGE_PORT,
                          "output_ordinal": 0, "primary_policy": "preserve"}}
    source = rt.service.ingest(project or rt.project, image, media_type="image/png",
                               idempotency_key=f"ingest-{slug}")
    rt.service.create_task({
        "capability_id": SEED, "capability_digest": _digest(SEED), "project": project or rt.project,
        "input_object_ids": [source["data"]["digest"]], "settlement_effect": effect,
        "idempotency_key": f"seed-{slug}",
    })
    attempt = rt.service.claim_next(
        {"executor_id": SEED_WORKER, "capability_ids": [SEED],
         "runtime_epoch": rt.service.health()["runtime_epoch"]},
        idempotency_key=f"seed-{slug}-claim")
    settled = rt.service.settle_attempt(
        attempt["attempt_id"],
        {"lease_id": attempt["lease_id"], "fence": attempt["fence"],
         "runtime_epoch": attempt["runtime_epoch"], "outputs": [_output(image)], "effect": effect},
        idempotency_key=f"seed-{slug}-settle")["data"]["result"]["generation_variant"]
    return {"generation_id": settled["generation_id"], "variant_id": settled["variant_id"],
            "object_id": source["data"]["digest"]}


def _lineage(source: dict) -> dict:
    return {"generation_id": source["generation_id"], "variant_id": source["variant_id"]}


def _payload(rt, revision: str) -> dict:
    """The accepted parent-composition payload of one revision."""
    return rt.service.get_project_parent_composition_revision(rt.project, TIMELINE, revision)["payload"]


def _body(payload: dict, key: str) -> list[dict]:
    """A parent-composition collection, wherever the revision keeps it."""
    return payload.get(key, payload.get("config", {}).get(key, []))


def _clips(rt, revision: str) -> list[dict]:
    return _body(_payload(rt, revision), "clips")


def _selection(rt, source: dict) -> dict:
    """The immutable media selection the Runtime pins for one variant."""
    from astrid.sdk.timeline_media_replacement import _plain

    pinned = _plain(rt.client._remote._transport.get_project_media_selection(
        rt.project, {"asset": source["variant_id"], "generation_id": source["generation_id"],
                     "variant_id": source["variant_id"]}))
    assert pinned["object_id"] == source["object_id"]
    return dict(pinned)


def _place(rt, *, slug: str, on: float, duration: float, track: str = "V1") -> dict:
    """Land one managed generation variant on the timeline, as the CLI does."""
    source = _seed_generation(rt, slug=slug)
    session = TimelineSession.open(rt.project, TIMELINE, client=rt.client,
                                   outbox_path=rt.tmp / f"{slug}.json")
    result = session.add_media(source=_selection(rt, source), on=on, duration=duration, track=track,
                               idempotency_key=f"g4-{slug}")
    assert result["data"]["status"] == "accepted", result
    return result


def _tasks(rt) -> list[dict]:
    return rt.service.list_project_tasks(rt.project)["items"]


def test_one_call_makes_a_promoted_variant_and_places_it(rt):
    """G4 — lineage, promotion and placement all from the one generate call.

    The appended variant carries ``source_variant_id`` and is the generation's
    only primary, and the accepted head holds one clip at T on X referencing it.
    """
    source = _seed_generation(rt, slug="one-call")
    # One prior clip gives the timeline room past T, as any edited timeline has.
    room = _place(rt, slug="one-call-room", on=10.0, duration=5.0)
    with _generator(rt):
        result = _generate(rt, destination={
            **_destination(rt, at=2.0),
            "variant_of": _lineage(source), "primary": "promote",
        })

    block = result.destination
    variants = rt.service.list_variants(source["generation_id"])["items"]
    appended = next(row for row in variants
                    if row["metadata"].get("source_variant_id") == source["variant_id"])
    assert appended["metadata"]["primary_policy"] == "promote"
    assert [row["variant_id"] for row in variants
            if row["metadata"].get("is_primary") is True] == [appended["variant_id"]]
    assert rt.service.get_generation(source["generation_id"])["version"] == 2
    assert block["variant"] == {"generation_id": source["generation_id"],
                               "variant_id": appended["variant_id"], "primary": "promote"}

    assert block["timeline"]["status"] == "placed", block["timeline"]
    assert block["timeline"]["reason"] is None and block["timeline"]["retry"] is None
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert block["timeline"]["revision_id"] == head
    placed = [clip for clip in _clips(rt, head) if clip.get("asset") == appended["variant_id"]]
    assert len(placed) == 1, placed
    assert (placed[0]["track"], placed[0]["at"], placed[0]["hold"]) == ("V1", 2.0, 5.0)
    assert block["timeline"]["clip_id"] == placed[0]["id"]
    # The prior clip survives the placement.
    room_clip = _clips(rt, room["data"]["accepted_revision_id"])[0]["id"]
    assert {clip["id"] for clip in _clips(rt, head)} == {placed[0]["id"], room_clip}


def test_no_wait_variant_destination_survives_to_dict(rt):
    """R2.2 — the ``destination`` block a ``wait=False`` result carries reaches ``to_dict()``."""
    source = _seed_generation(rt, slug="to-dict")
    with _generator(rt):
        result = _generate(rt, wait=False, destination={"variant_of": _lineage(source)})

    block = result.destination
    assert block["variant"] == {"generation_id": source["generation_id"],
                               "variant_id": None, "primary": "preserve"}
    assert block["timeline"]["status"] == "not_requested"
    assert result.to_dict()["destination"] == block


def test_new_generation_placed_without_lineage(rt):
    """G4 — a destination naming only a timeline places the new generation's output."""
    with _generator(rt):
        result = _generate(rt, destination=_destination(rt, at=0.0))

    block = result.destination
    generated = rt.service.get_generation(block["variant"]["generation_id"])
    variants = rt.service.list_variants(block["variant"]["generation_id"])["items"]
    assert [row["variant_id"] for row in variants] == [block["variant"]["variant_id"]]
    assert variants[0]["metadata"]["is_primary"] is True
    assert variants[0]["metadata"].get("source_variant_id") is None
    assert generated["version"] == 1

    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    placed = [clip for clip in _clips(rt, head) if clip.get("asset") == block["variant"]["variant_id"]]
    assert len(placed) == 1, placed
    assert (placed[0]["track"], placed[0]["at"], placed[0]["hold"]) == ("V1", 0.0, 5.0)
    assert block["timeline"]["status"] == "placed" and block["timeline"]["clip_id"] == placed[0]["id"]


def _requests(rt) -> dict[str, dict]:
    """One generate request per G2 and G3 refusal code, each a typo that costs nothing."""
    if getattr(rt, "requests", None) is not None:
        return rt.requests
    source = _seed_generation(rt, slug="refusals")
    elsewhere = _seed_generation(rt, slug="refusals-other", project=rt.other)
    lineage = _lineage(source)
    rt.requests = {
        "invalid_destination": {"destination": {"variant_of": {"generation_id": "only"}, "bogus": 1}},
        "promote_needs_variant_of": {"destination": {"primary": "promote"}},
        "unknown_generation": {"destination": {"variant_of": {"generation_id": "generation-missing",
                                                              "variant_id": source["variant_id"]}}},
        "unknown_variant": {"destination": {"variant_of": {"generation_id": source["generation_id"],
                                                           "variant_id": "variant-missing"}}},
        "other_project": {"destination": {"variant_of": _lineage(elsewhere)}},
        "unknown_timeline": {"destination": {"timeline": {"timeline": "missing", "track": "V1", "at": 0.0}}},
        "unknown_track": {"destination": {"timeline": {"timeline": TIMELINE, "track": "V9", "at": 0.0}}},
        "track_kind_mismatch": {"destination": {"timeline": {"timeline": TIMELINE, "track": "A1", "at": 0.0}}},
        "time_out_of_range": {"destination": {"timeline": {"timeline": TIMELINE, "track": "V1", "at": 9.0}}},
        "single_output_required": {"count": 2, "destination": _destination(rt, at=0.0)},
    }
    return rt.requests


@pytest.mark.parametrize("code", [
    "invalid_destination", "promote_needs_variant_of", "unknown_generation", "unknown_variant",
    "other_project", "unknown_timeline", "unknown_track", "track_kind_mismatch",
    "time_out_of_range", "single_output_required",
])
def test_refusals_create_no_task(rt, code):
    """G4 — every refusal returns before a run or task row exists."""
    request = _requests(rt)[code]
    before = {row["task_id"] for row in _tasks(rt)}
    with pytest.raises((CapabilityValidationError, CapabilityPreconditionError)) as refused:
        _generate(rt, **request)
    assert refused.value.details.get("code") == code, refused.value.details
    assert {row["task_id"] for row in _tasks(rt)} == before


def test_no_wait_with_timeline_is_refused(rt):
    """G4 — ``wait=False`` with a timeline part is refused, naming the retry command."""
    before = _tasks(rt)
    assert before == []
    with pytest.raises(CapabilityValidationError) as refused:
        _generate(rt, wait=False, destination=_destination(rt, at=0.0))
    assert refused.value.details["code"] == "timeline_destination_requires_wait"
    assert "generate land TASK_ID --timeline film --track V1 --at 0.0" in str(refused.value)
    assert _tasks(rt) == before


def _shorten(rt, clip_id: str) -> None:
    """Commit one timeline revision whose only clip now ends before T.

    The clip is managed still media, which has no source window, so the shorter
    authored hold is the edit: a source trim is refused for an image.
    """
    session = TimelineSession.open(rt.project, TIMELINE, client=rt.client,
                                   outbox_path=rt.tmp / "shorten.json")
    session.commit({"schema_version": 1, "op": "clip.set", "version": "1",
                    "select": f"parent/clip:{clip_id}",
                    "args": {"values": {"hold": 1.0}, "clear": []}},
                   idempotency_key="g4-shorten")


def _failed_landing(rt, *, slug: str) -> tuple[dict, str]:
    """Run one generate whose placement is refused, and return (block, task_id)."""
    seeded = _place(rt, slug=slug, on=0.0, duration=5.0)
    clip_id = _clips(rt, seeded["data"]["accepted_revision_id"])[0]["id"]
    source = _seed_generation(rt, slug=slug + "-source")
    with _generator(rt) as generator:
        generator.before_settle = lambda attempt: _shorten(rt, clip_id)
        result = _generate(rt, destination={
            **_destination(rt, at=2.0), "variant_of": _lineage(source),
        })
    task_id = result.destination["timeline"]["retry"].split()[3]
    return result.destination, task_id


def test_timeline_moved_under_the_run_keeps_generation_and_reports_failed(rt):
    """G4 — a refused placement keeps the settled generation and says how to retry."""
    block, task_id = _failed_landing(rt, slug="moved")
    assert block["timeline"]["status"] == "failed"
    assert block["timeline"]["reason"] == "time_out_of_range"
    assert block["timeline"]["clip_id"] is None and block["timeline"]["revision_id"] is None
    assert block["timeline"]["retry"] == (
        f"astrid generate land {task_id} --timeline film --track V1 --at 2.0")
    # The generation kept its appended variant; the timeline gained no clip.
    variants = rt.service.list_variants(block["variant"]["generation_id"])["items"]
    assert block["variant"]["variant_id"] in [row["variant_id"] for row in variants]
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert all(clip.get("asset") != block["variant"]["variant_id"] for clip in _clips(rt, head))


def test_land_after_failure_places_once_and_twice_is_a_no_op(rt):
    """G4 — ``generate land`` retries only the placement, once, and never twice."""
    from astrid.core.generation.destination import land, parse

    block, task_id = _failed_landing(rt, slug="retry")
    destination = parse({**_destination(rt, at=2.0), "variant_of": _lineage(block["variant"])})
    # Still refused while the timeline has no room at T: the retry writes nothing.
    assert land(rt.client, task_id, destination)["timeline"]["status"] == "failed"
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert all(clip.get("asset") != block["variant"]["variant_id"] for clip in _clips(rt, head))

    # Give the timeline room past T, then retry: one clip, one clip id.
    _place(rt, slug="retry-room", on=10.0, duration=5.0, track="V2")
    placed = land(rt.client, task_id, destination)
    assert placed["timeline"]["status"] == "placed"
    assert placed["variant"] == block["variant"]
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    landed = [clip for clip in _clips(rt, head)
              if clip.get("asset") == block["variant"]["variant_id"]]
    assert len(landed) == 1 and landed[0]["id"] == placed["timeline"]["clip_id"]

    again = land(rt.client, task_id, destination)
    assert again["timeline"]["clip_id"] == placed["timeline"]["clip_id"]
    head = rt.service.get_project_timeline(rt.project, TIMELINE)["head_revision_id"]
    assert [clip["id"] for clip in _clips(rt, head)
            if clip.get("asset") == block["variant"]["variant_id"]] == [placed["timeline"]["clip_id"]]
