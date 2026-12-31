"""PG-3 at this base: stage-copy identity on the element-window cache seam.

What this file tests is the seam that exists at this Agent base, not the
Plan 128/125 provider receipts PG-1 pins for PG-3.  The Plan 128/125 join has
landed on this lineage, so the three Agent-side PG-1 interfaces
(``lookup_clip_copy``, ``_clip_identity``, ``execute_clip_task``;
CR-3/3d/5, EA-2f/g/h) exist in their Agent modules and the fourth,
``freeze_clip_render_request``, is a Runtime ``RealmStore`` method;
``ProviderReceiptInterfacesLanded`` pins each to the module that owns it.

Tested here: the bounded Runtime-owned element-window cache (``_WindowCache``:
one ``<key>/window.mov`` beside its own ``entry.json`` per published entry, and
a private consumer copy per call, keyed by ``window_cache_key`` over the
records/registry ``resolve_element_clips`` returns), the staged project-element
render key (``project_elements.render_key``) and the source digests
(``python_source_digest`` / ``element_source_digest``), driven end to end with
the ``py_fixture`` adapter test fixture (a fixture pack written into a
temporary directory, not an installed example).  A finished copy is current
only for the exact identity it was rendered under: the timeline, the clip and
its declaration, the assets it draws against, the renderer and the checked
sources.  Finishing revision A after B must leave B's published entry
byte-identical, and a failed render keeps the last approved copy.

No new cache, completion hook or scheduler is introduced or assumed.

The settled provider receipt is then read back as one declared managed copy:
a settled ``clip_copy`` receipt is declared (``declare_clip_copy``) in the
archive registry shape, carrying the copy binding that names the saved
revision, the clip, the verified bytes and the ``astrid.clip-copy.v2``
identity it was approved under.  The status of that copy for a saved revision
is computed from the binding alone (``clip_copy_status``): current, stale or
reopened.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import shutil
import subprocess
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.element.registry import clear_default_registry_cache
from astrid.core.rendering import project_elements
from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run
from astrid.packs.rendering.actions.render.task_adapter import (
    CLIP_CHECK_CAPABILITY,
    CLIP_COPY_CAPABILITY,
    CLIP_COPY_CONTRACT,
    COPY_STATUSES,
    RenderExportRefused,
    _clip_identity,
    clip_copy_status,
    clip_identity_context,
    copy_binding_problem,
    declare_clip_copy,
)
from astrid.sdk.exceptions import CapabilityInvocationError
from astrid.sdk.task_spec import task_executable_spec

# The ``py_fixture`` pack (its PACK_YAML/ENTRY and element manifests) is the
# adapter test's own, and the settled-output rows are the provider test's own;
# both are imported so the files cannot drift apart.
from tests.packs.rendering.test_clip_render import _digest, _output
from tests.packs.rendering.test_clip_render_host import clip_case
from tests.packs.rendering.test_python_element_adapter import pack

# The PG-1 provider-receipt cases run against the same Runtime ledger fixture
# and helpers as the CR-3 copy-lookup tests, imported so the two files cannot
# drift apart.
from runtime_protocol.errors import LeaseError

from tests.packs.rendering.test_clip_render import _lease, _outputs, _settle, ledger

FPS = 10
W, H = 160, 90

# -- window identity: only a full match can be current ------------------------


def _sub_timeline(**params):
    timeline = {
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [{"id": "titles", "kind": "visual", "label": "Titles"}],
        "clips": [
            {"id": "a", "track": "titles", "clipType": "py-square", "at": 1, "hold": 1,
             "params": params or {"size": 20}},
        ],
    }
    window = elements.element_windows(timeline)[0]
    return elements.window_timeline(timeline, window)


def _key(sub, **overrides):
    common = {
        "asset_digests": {"bg": "a" * 64},
        "element_digests": {"py-square": "src-v1"},
        "theme_digest": "theme-v1",
        "renderer_digest": "python-profile-v1",
    }
    common.update(overrides)
    return elements.window_cache_key(sub, **common)


def test_window_cache_key_only_matches_the_full_identity():
    sub = _sub_timeline()
    current = _key(sub)
    # Identical revision, parameters, inputs and profile: the same cache key.
    assert _key(copy.deepcopy(sub)) == current
    assert _key(sub, asset_digests={"bg": "a" * 64},
                element_digests={"py-square": "src-v1"}) == current

    # Parameters differ.
    assert _key(_sub_timeline(size=24)) != current
    # Revision differs (the clip's pinned elementRef travels in the sub-timeline).
    revised = copy.deepcopy(sub)
    revised["clips"][0]["elementRef"] = {
        "id": "py-square", "kind": "effect", "packId": "py_fixture",
        "revision": "sha256:" + "0" * 64,
    }
    assert _key(revised) != current
    # Inputs differ.
    assert _key(sub, asset_digests={"bg": "b" * 64}) != current
    assert _key(sub, asset_digests={"bg": "a" * 64, "extra": "c" * 64}) != current
    # Source revision differs.
    assert _key(sub, element_digests={"py-square": "src-v2"}) != current
    # Profile differs: renderer digest, theme digest and canvas.
    assert _key(sub, renderer_digest="remotion-profile-v1") != current
    assert _key(sub, theme_digest="theme-v2") != current
    profiled = copy.deepcopy(sub)
    profiled["theme_overrides"]["visual"]["canvas"]["width"] = 320
    assert _key(profiled) != current


def test_window_cache_key_binds_the_adapter_renderer_digest():
    sub = _sub_timeline()
    keys = {
        _key(sub, renderer_digest=digest)
        for digest in ("python-profile-v1", python_adapter.renderer_digest())
    }
    assert len(keys) == 2


# -- staged revision identity ---------------------------------------------------


def _selection(**reference_overrides):
    reference = {"packId": "py_fixture", "kind": "effect", "id": "py-square",
                 "revision": "sha256:" + "1" * 64}
    reference.update(reference_overrides)
    return {"realm": "r1", "project": "p1", "reference": reference}


def test_render_key_binds_scope_and_revision():
    base = project_elements.render_key(_selection())
    assert project_elements.render_key(_selection()) == base
    assert project_elements.render_key(_selection(revision="sha256:" + "2" * 64)) != base
    assert project_elements.render_key(_selection(packId="other_pack")) != base
    assert project_elements.render_key(_selection(id="other-element")) != base
    scoped = _selection()
    scoped["project"] = "p2"
    assert project_elements.render_key(scoped) != base
    # selection_key keeps two revisions of one element distinct.
    assert project_elements.selection_key(_selection()["reference"]) != (
        project_elements.selection_key(_selection(revision="sha256:" + "2" * 64)["reference"])
    )


# -- source digests (element-window cache key input) ---------------------------


def test_element_source_digest_binds_every_pixel_input(tmp_path):
    root = tmp_path / "el"
    root.mkdir()
    (root / "component.tsx").write_text("export default () => null;\n")
    (root / "support.css").write_text(".x { color: red; }\n")
    (root / "element.yaml").write_text("id: probe\n")
    assets = root / "assets"
    assets.mkdir()
    (assets / "badge.txt").write_text("v1\n")
    first = elements.element_source_digest(root)
    assert elements.element_source_digest(root) == first

    (root / "component.tsx").write_text("export default () => 'v2';\n")
    assert elements.element_source_digest(root) != first
    (root / "component.tsx").write_text("export default () => null;\n")
    assert elements.element_source_digest(root) == first

    (root / "support.css").write_text(".x { color: blue; }\n")
    assert elements.element_source_digest(root) != first
    (root / "support.css").write_text(".x { color: red; }\n")
    (assets / "badge.txt").write_text("v2\n")
    assert elements.element_source_digest(root) != first
    (assets / "badge.txt").write_text("v1\n")
    (root / "element.yaml").write_text("id: probe\n# edited\n")
    assert elements.element_source_digest(root) != first


# -- PG-1 provider receipts: one declared managed copy and its binding --------
#
# The settled receipt itself declares the approved copy.  The host clip-copy
# result carries one managed copy in the registry shape an archive carries and
# the copy binding naming the saved-revision identity it was approved under, so
# the copy can later be shown current, stale or reopened without the producer.
# The provider host case (a real Runtime ledger over one published saved
# revision) is reused; each stage is settled with fixture outputs, so no
# producer runs here and no cache, hook or scheduler is added.

COPY_BYTES = b"approved-clip-copy"
COPY_DIGEST = _digest(COPY_BYTES)
AUTHORITY = {"timeline_id": "timeline-1", "parent_revision_id": "revision-B"}
SAVED_REVISION = "revision-1"  # the saved revision the host case publishes


def _declared(identity: str = "a" * 64) -> dict:
    return declare_clip_copy(identity=identity, authority=AUTHORITY, clip_id="clip-1",
                             copy_digest=COPY_DIGEST, task_id="task-1", attempt_id="attempt-1")


def _status(entry, *, timeline_id="timeline-1", revision_id="revision-B", clip_id="clip-1",
           render_identity):
    return clip_copy_status(entry, timeline_id=timeline_id, revision_id=revision_id,
                            clip_id=clip_id, render_identity=render_identity)


def _settle_without_producer(case, capability, identity=None):
    """Settle the queued stage: a check derives ``identity``; a copy settles ``COPY_BYTES``."""
    claim = case.claim(capability)
    outputs = ([_output("clip_identity", json.dumps({"identity": identity}).encode(),
                       "clip-identity.json", "application/json", 0)]
               if capability == CLIP_CHECK_CAPABILITY else
               [_output("clip_copy", COPY_BYTES, "clip.webm", "video/webm", 0),
                _output("contact_sheet", b"contact-sheet", "contact-sheet.png", "image/png", 1)])
    case.settle(claim, outputs)
    return claim


def _approve(case, key, identity):
    """Drive one request through its check and copy stages, settling both without a producer."""
    assert case.request(key)["phase"] == "check"
    _settle_without_producer(case, CLIP_CHECK_CAPABILITY, identity)
    assert case.request(key)["phase"] == "copy"
    return _settle_without_producer(case, CLIP_COPY_CAPABILITY)


def _task_count(case) -> int:
    return case.service.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def test_settled_clip_copy_declares_one_managed_copy_bound_to_its_approved_identity(clip_case):
    identity = "a" * 64
    claim = _approve(clip_case, "approve", identity)

    complete = clip_case.request("approve")
    copy = complete["copy"]
    assert complete["phase"] == "complete" and copy["current"] is True
    assert copy["copy_status"] == "current"
    assert copy["managed_copy"] == {
        "media_id": COPY_DIGEST, "type": "video", "media_type": "video/webm",
        "managedCopy": {"digest": COPY_DIGEST, "entry": "media/" + COPY_DIGEST[7:]},
        "copyBinding": {"contract": CLIP_COPY_CONTRACT, "identity": identity,
                        "timeline": "timeline-1", "revision": SAVED_REVISION, "clip": "clip-1",
                        "copy": COPY_DIGEST, "task_id": claim["task_id"],
                        "attempt_id": claim["attempt_id"]},
    }
    # One managed copy: the verified clip_copy bytes, never the contact sheet or a local path.
    assert copy["managed_copy"]["media_id"] == copy["outputs"]["clip_copy"]["object_id"] == COPY_DIGEST
    assert copy["outputs"]["contact_sheet"]["object_id"] != COPY_DIGEST
    assert "path" not in json.dumps(copy["managed_copy"])
    # Repeating the request replays the same declaration; nothing new is admitted.
    assert clip_case.request("approve")["copy"]["managed_copy"] == copy["managed_copy"]
    assert _task_count(clip_case) == 2


def test_copy_approved_for_another_identity_is_declared_stale_and_then_replaced(clip_case):
    """B is approved; the saved revision then derives A.  B's copy is declared stale, never
    current, and only A's own copy is current for A."""
    approved_identity, edited_identity = "b" * 64, "a" * 64
    approved_claim = _approve(clip_case, "approve-b", approved_identity)
    approved = clip_case.request("approve-b")["copy"]
    assert approved["render_identity"] == approved_identity and approved["copy_status"] == "current"

    # A fresh check of the saved revision derives another identity (parameters, inputs,
    # profile or revision changed): the same copy, the same binding, now stale.
    assert clip_case.request("after-edit", lookup=True)["phase"] == "check"
    _settle_without_producer(clip_case, CLIP_CHECK_CAPABILITY, edited_identity)
    stale = clip_case.request("after-edit", lookup=True)["copy"]
    assert stale["task_id"] == approved_claim["task_id"] and stale["current"] is False
    assert stale["copy_status"] == "stale"
    assert stale["managed_copy"] == approved["managed_copy"]

    # Only the copy rendered for A is current for A.
    assert clip_case.request("after-edit")["phase"] == "copy"
    edited_claim = _settle_without_producer(clip_case, CLIP_COPY_CAPABILITY)
    current = clip_case.request("after-edit")["copy"]
    assert current["task_id"] == edited_claim["task_id"] and current["render_identity"] == edited_identity
    assert current["copy_status"] == "current"
    assert current["managed_copy"]["copyBinding"]["identity"] == edited_identity
    assert _task_count(clip_case) == 4


def test_declared_copy_is_current_stale_or_reopened_by_the_derived_identity(clip_case):
    identity = "a" * 64
    _approve(clip_case, "approve", identity)
    entry = clip_case.request("approve")["copy"]["managed_copy"]
    saved = dict(timeline_id="timeline-1", revision_id=SAVED_REVISION, clip_id="clip-1")
    assert _status(entry, **saved, render_identity=identity) == "current"
    assert _status(entry, **saved, render_identity="c" * 64) == "stale"
    # No executable producer derived an identity here: the last approved render is
    # reopened, shown for comparison and never claimed current.
    assert _status(entry, **saved, render_identity=None) == "reopened"
    # Without a producer the copy of another saved revision of this timeline is still stale;
    # carried into another timeline it is reopened.
    assert _status(entry, **{**saved, "revision_id": "revision-2"}, render_identity=None) == "stale"
    assert _status(entry, timeline_id="timeline-2", revision_id="revision-9",
                  clip_id="clip-1", render_identity=None) == "reopened"
    assert COPY_STATUSES == ("current", "stale", "reopened")


@pytest.mark.parametrize("damage, message", [
    (lambda entry: entry.pop("copyBinding"), "without a declared copy binding"),
    (lambda entry: entry.update(copyBinding=None), "without a declared copy binding"),
    # A binding that is not this engine's declared contract.
    (lambda entry: entry["copyBinding"].update(contract="astrid.clip-copy.v1"),
     f"not {CLIP_COPY_CONTRACT}"),
    (lambda entry: entry["copyBinding"].pop("contract"), f"not {CLIP_COPY_CONTRACT}"),
    (lambda entry: entry["copyBinding"].update(contract=None), f"not {CLIP_COPY_CONTRACT}"),
    # A missing, absent or malformed identity.
    (lambda entry: entry["copyBinding"].update(identity=None), "declares no clip render identity"),
    (lambda entry: entry["copyBinding"].pop("identity"), "declares no clip render identity"),
    (lambda entry: entry["copyBinding"].update(identity="a" * 63), "declares no clip render identity"),
    (lambda entry: entry["copyBinding"].update(identity=["a" * 64]), "declares no clip render identity"),
    # A copy bound to other bytes.
    (lambda entry: entry["copyBinding"].update(copy="sha256:" + "c" * 64), "other copy bytes"),
    (lambda entry: entry["copyBinding"].pop("copy"), "other copy bytes"),
    (lambda entry: entry["copyBinding"].update(timeline=""), "names no saved timeline revision"),
    (lambda entry: entry["copyBinding"].update(revision=""), "names no saved timeline revision"),
    (lambda entry: entry["copyBinding"].pop("clip"), "names no saved timeline revision"),
    # A digest that disagrees with the archive member or media_id it names.
    (lambda entry: entry["managedCopy"].update(entry="media/other"), "differs from its declared digest"),
    (lambda entry: entry["managedCopy"].update(digest="sha256:" + "d" * 64), "differs from its declared digest"),
    (lambda entry: entry.update(media_id="sha256:" + "c" * 64), "differs from its declared digest"),
    (lambda entry: entry.pop("media_id"), "differs from its declared digest"),
    (lambda entry: entry.pop("managedCopy"), "does not declare a content digest"),
    (lambda entry: entry["managedCopy"].update(digest=COPY_DIGEST[7:]), "does not declare a content digest"),
])
def test_copy_without_an_intact_binding_has_no_status(damage, message):
    entry = _declared()
    damage(entry)
    assert message in copy_binding_problem(entry)
    with pytest.raises(RenderExportRefused, match=message):
        _status(entry, render_identity="a" * 64)


def test_copy_status_refuses_another_clip_and_a_malformed_derived_identity():
    entry = _declared()
    assert copy_binding_problem(entry) is None
    assert copy_binding_problem(None) == "managed copy is not a declared object"
    with pytest.raises(RenderExportRefused, match="another clip"):
        _status(entry, clip_id="clip-2", render_identity="a" * 64)
    with pytest.raises(RenderExportRefused, match="malformed"):
        _status(entry, render_identity="")


def test_copy_from_another_timeline_is_reopened_whatever_identity_it_names():
    """Another timeline's copy of the same clip id is never this timeline's render:
    reopened, never current or stale, even when the checked identity equals the bound one."""
    foreign = declare_clip_copy(identity="a" * 64, authority={**AUTHORITY, "timeline_id": "timeline-2"},
                                clip_id="clip-1", copy_digest=COPY_DIGEST, task_id="task-1",
                                attempt_id="attempt-1")
    assert copy_binding_problem(foreign) is None  # an intact declaration for its own timeline
    here = dict(timeline_id="timeline-1", revision_id=SAVED_REVISION, clip_id="clip-1")
    assert _status(foreign, **here, render_identity="a" * 64) == "reopened"
    assert _status(foreign, **here, render_identity="c" * 64) == "reopened"
    assert _status(foreign, **here, render_identity=None) == "reopened"
    there = dict(timeline_id="timeline-2", revision_id="revision-B", clip_id="clip-1")
    assert _status(foreign, **there, render_identity="a" * 64) == "current"
    assert _status(foreign, **{**there, "revision_id": "revision-C"}, render_identity=None) == "stale"


@pytest.mark.parametrize("authority, copy_digest, identity, clip_id, message", [
    ({"timeline_id": "timeline-1"}, COPY_DIGEST, "a" * 64, "clip-1", "no saved timeline revision"),
    ({"parent_revision_id": "revision-B"}, COPY_DIGEST, "a" * 64, "clip-1", "no saved timeline revision"),
    (None, COPY_DIGEST, "a" * 64, "clip-1", "no saved timeline revision"),
    (AUTHORITY, COPY_DIGEST, "a" * 64, "", "no saved timeline revision and clip"),
    (AUTHORITY, COPY_DIGEST, "a" * 64, None, "no saved timeline revision and clip"),
    (AUTHORITY, "sha256:" + "z" * 64, "a" * 64, "clip-1", "no verified copy digest"),
    (AUTHORITY, None, "a" * 64, "clip-1", "no verified copy digest"),
    (AUTHORITY, COPY_DIGEST[7:], "a" * 64, "clip-1", "no verified copy digest"),
    (AUTHORITY, COPY_DIGEST, "a" * 63, "clip-1", "no verified copy digest"),
    (AUTHORITY, COPY_DIGEST, None, "clip-1", "no verified copy digest"),
])
def test_producer_refuses_a_receipt_it_cannot_bind(authority, copy_digest, identity, clip_id, message):
    with pytest.raises(RenderExportRefused, match=message):
        declare_clip_copy(identity=identity, authority=authority, clip_id=clip_id,
                          copy_digest=copy_digest, task_id="task-1", attempt_id="attempt-1")


def _unbound_copy_receipt(case, damage):
    """Settle a clip_copy task admitted outside the SDK's checked copy stage, from the
    check's own frozen inputs, after damaging what its receipt names."""
    check = _settle_without_producer(case, CLIP_CHECK_CAPABILITY, "a" * 64)
    settled = case.service._task_resource(case.service.task(check["task_id"]))
    inputs = copy.deepcopy(dict(task_executable_spec(settled)["inputs"]))
    inputs["expected_identity"] = "a" * 64
    damage(inputs)
    stray = case.submit(CLIP_COPY_CAPABILITY, inputs, "unbound-copy")
    _settle_without_producer(case, CLIP_COPY_CAPABILITY)
    return stray


@pytest.mark.parametrize("damage", [
    lambda inputs: inputs.pop("expected_identity"),
    lambda inputs: inputs.update(expected_identity="a" * 63),
])
def test_settled_copy_naming_no_render_identity_is_never_an_approved_copy(clip_case, damage):
    """A settled ``clip_copy`` receipt with no render identity has nothing to bind: lookup
    declares no copy from it and admits nothing; only the copy rendered for the checked
    identity is then declared current."""
    identity = "a" * 64
    assert clip_case.request("approve", lookup=True)["phase"] == "check"
    stray = _unbound_copy_receipt(clip_case, damage)
    found = clip_case.request("approve", lookup=True)
    assert found["phase"] == "complete" and found["copy"] is None
    assert _task_count(clip_case) == 2

    assert clip_case.request("approve")["phase"] == "copy"
    rendered = _settle_without_producer(clip_case, CLIP_COPY_CAPABILITY)
    approved = clip_case.request("approve")["copy"]
    binding = approved["managed_copy"]["copyBinding"]
    assert approved["task_id"] == binding["task_id"] == rendered["task_id"] != stray["task_id"]
    assert approved["copy_status"] == "current" and binding["identity"] == identity
    assert binding["revision"] == SAVED_REVISION
    assert _task_count(clip_case) == 3


def test_settled_copy_naming_no_saved_revision_is_refused_never_declared(clip_case):
    """A settled receipt whose authority names no saved revision cannot be bound: refused."""
    assert clip_case.request("approve", lookup=True)["phase"] == "check"
    _unbound_copy_receipt(clip_case, lambda inputs: inputs["timeline_authority"].pop("parent_revision_id"))
    with pytest.raises(CapabilityInvocationError, match="no saved timeline revision"):
        clip_case.request("approve", lookup=True)
    assert _task_count(clip_case) == 2


def test_clip_identity_hashes_the_contract_and_fields_the_binding_names(monkeypatch):
    clip = {"id": "clip-1", "track": "titles", "clipType": "py-square",
            "params": {"size": 20, "backdrop": "base"}}
    config = {"tracks": [{"id": "titles", "kind": "visual", "label": "Titles"}], "clips": [clip]}
    assets = {"assets": {"base": {"file": "base.mp4", "type": "video/mp4"}}}
    prepared = SimpleNamespace(identity=[("source-v1", "1")])

    def identity(*, timeline_id="timeline-1", revision_id="revision-B",
                 digest="sha256:" + "1" * 64, clip_id="clip-1", declaration=None,
                 context=None, registry=assets, sources=None):
        return _clip_identity(
            {"ref": {"digest": digest, "timeline_id": timeline_id, "revision_id": revision_id}},
            clip_id,
            renderer=python_adapter.renderer_digest(),
            checked_sources=prepared.identity if sources is None else sources,
            clip=clip if declaration is None else declaration,
            config=config if context is None else context,
            registry=registry,
        )

    def canonical(data):
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    current = identity()
    assert current == canonical({
        "contract": CLIP_COPY_CONTRACT, "timeline": "timeline-1", "clip": "clip-1",
        "declaration": clip, "context": clip_identity_context(clip, config, assets),
        "renderer": python_adapter.renderer_digest(), "checked_sources": prepared.identity})
    assert _declared(current)["copyBinding"]["identity"] == current
    # The timeline, the clip, its own declaration and the assets it draws against
    # each enter the identity: none can differ and still be the approved copy.
    assert identity(timeline_id="timeline-2") != current
    assert identity(clip_id="clip-2") != current
    assert identity(declaration={**clip, "params": {"size": 24, "backdrop": "base"}}) != current
    assert identity(registry={"assets": {"base": {"file": "re-encoded.mp4"}}}) != current
    # ... as do the renderer that drew it and the sources the copy was checked against.
    with monkeypatch.context() as patched:
        patched.setattr(python_adapter, "renderer_digest", lambda: "other-python-profile")
        assert identity() != current
    assert identity(sources=[("source-v2", "1")]) != current
    # The enclosing saved revision, its snapshot digest and everything this clip
    # does not draw against are not part of it: an unrelated edit leaves a
    # settled check usable (``test_clip_render_host`` owns the settled-copy side).
    assert identity(revision_id="revision-C", digest="sha256:" + "2" * 64) == current
    assert identity(context={**config, "tracks": [*config["tracks"],
                                                  {"id": "other", "kind": "visual"}]}) == current
    assert identity(registry={"assets": {**assets["assets"], "extra": {"file": "extra.mp4"}}}) == current


# The window-cache cancellation tests need a render of the same element that
# fails after a prior success at another size and after a frame was delivered,
## as a cancelled render does.  The adapter's pack renders any size, so its
# entry is extended here: a size-99 rejection that delivers one frame before
# raising, and a size-98 render that delivers one frame and then hangs past the
# adapter's time limit.
_REJECT_SIZE_99 = textwrap.dedent('''

    _render = render


    def render(params, *, width, height, fps, frames, assets, media):
        size = int(params.get("size", 20))
        if size == 99:
            yield bytes(width * height * 4)
            raise RuntimeError("boom from the fixture element: rejected size")
        if size == 98:
            yield bytes(width * height * 4)
            time.sleep(60)
        yield from _render(params, width=width, height=height, fps=fps, frames=frames, assets=assets, media=media)
''')


@pytest.fixture
def py_pack(pack):
    entry = pack / "rendering/python/square.py"
    entry.write_text("import time\n" + entry.read_text() + _REJECT_SIZE_99)
    return pack


def _clip(clip_id: str, clip_type: str = "py-square", **params) -> dict:
    return {"id": clip_id, "track": "titles", "clipType": clip_type, "at": 1, "hold": 1, "params": params}


def _timeline(*clips: dict) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": W, "height": H, "fps": FPS}}},
        "tracks": [
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "video", "kind": "visual", "label": "Video"},
        ],
        "clips": [
            {"id": "base", "track": "video", "clipType": "media", "asset": "base",
             "at": 0, "from": 0, "to": 6, "volume": 0},
            *clips,
        ],
    }


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=red:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(ws / "base.mp4")],
        check=True, capture_output=True,
    )
    return ws


def _assets() -> dict:
    return {"assets": {"base": {"file": "base.mp4", "type": "video/mp4", "duration": 6,
                                "fps": FPS, "resolution": f"{W}x{H}"}}}


def _resolve(ws: Path, timeline: dict, config: dict | None = None, *, assets: dict | None = None):
    registry = assets if assets is not None else _assets()
    (ws / "timeline.json").write_text(json.dumps(timeline))
    (ws / "assets.json").write_text(json.dumps(registry))
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(ws / "timeline.json"),
        assets_registry_path=str(ws / "assets.json"), output_name="out.mp4",
        backend_config={ffmpeg_run.BACKEND_ID: {}},
    )
    return elements.resolve_element_clips(
        request, workspace=ws, timeline_data=timeline, assets=registry, config=config or {})


def _window_file(resolved) -> Path:
    """The cached copy the resolved request actually composes (window 0)."""
    registry = json.loads(Path(resolved.assets_registry_path).read_text())
    return Path(registry["assets"][f"{elements.INTERMEDIATE_PREFIX}0"]["file"])


def _cached_mov(ws: Path, key: str) -> Path:
    """The published entry's video: ``<key>/window.mov``, never a consumer's copy."""
    return ws.parent / "cache" / key / "window.mov"


def _entries(ws: Path) -> set[str]:
    """The published entry keys: one ``<key>/entry.json`` beside each ``window.mov``."""
    return {path.parent.name for path in (ws.parent / "cache").glob("*/entry.json")}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")


def test_python_source_digest_binds_entry_and_runtime(py_pack):
    from astrid.core.element.schema import load_element_definition

    folder = py_pack / "rendering/elements/effects/py-square"
    definition = load_element_definition(
        folder, kind="effects", source="pack:py_fixture", editable=False, priority=1)
    first = python_adapter.python_source_digest(definition)
    assert python_adapter.python_source_digest(definition) == first

    entry = py_pack / "rendering/python/square.py"
    entry.write_text(entry.read_text() + "\n# edited\n")
    assert python_adapter.python_source_digest(definition) != first


@needs_ffmpeg
def test_window_cache_revision_a_finishing_after_b_leaves_b_bytes_current(py_pack, workspace):
    """B finishes first; A (other parameters) finishes late.  B's entry is untouched."""
    resolved_b, records_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    b_file = _window_file(resolved_b)
    b_entry = _cached_mov(workspace, records_b[0]["cache_key"])
    # The consumer composes its own private copy of the published entry.
    assert b_entry.is_file() and b_file != b_entry and b_file.is_relative_to(workspace)
    assert _sha(b_file) == _sha(b_entry)
    b_sha, b_size = _sha(b_entry), b_entry.stat().st_size
    b_mtime = b_entry.stat().st_mtime_ns

    # The late completion of revision A.
    resolved_a, records_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    a_file = _window_file(resolved_a)
    a_entry = _cached_mov(workspace, records_a[0]["cache_key"])
    assert records_a[0]["cache_hit"] is False
    assert records_a[0]["cache_key"] != records_b[0]["cache_key"]
    assert records_a[0]["clip_ids"] == records_b[0]["clip_ids"] == ["a"]
    # A's output sits in its own entry; B's entry is byte-identical and unmodified.
    assert a_entry != b_entry and a_file != b_file
    assert a_file.is_file() and a_entry.is_file() and b_entry.is_file()
    assert _sha(a_entry) != b_sha
    assert _sha(b_entry) == b_sha
    assert b_entry.stat().st_size == b_size and b_entry.stat().st_mtime_ns == b_mtime
    a_sha = _sha(a_entry)

    # A lookup for B's identity still hits B's bytes; A's identity hits A's.
    again_b, hit_b = _resolve(workspace, _timeline(_clip("a", size=24)))
    assert hit_b[0]["cache_hit"] is True and hit_b[0]["cache_key"] == records_b[0]["cache_key"]
    assert _window_file(again_b) != b_file and _sha(_window_file(again_b)) == b_sha
    again_a, hit_a = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert hit_a[0]["cache_hit"] is True and hit_a[0]["cache_key"] == records_a[0]["cache_key"]
    assert _window_file(again_a) != a_file and _sha(_window_file(again_a)) == a_sha


@needs_ffmpeg
def test_window_cache_key_follows_the_profile_end_to_end(py_pack, workspace, tmp_path, monkeypatch):
    """resolve_element_clips itself derives a new key when renderer, theme or canvas change."""
    theme = tmp_path / "theme.json"
    theme.write_text('{"name": "theme-v1"}')
    _, base = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    keys = {base[0]["cache_key"]}

    theme.write_text('{"name": "theme-v2"}')
    _, themed = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    theme.write_text('{"name": "theme-v1"}')
    keys.add(themed[0]["cache_key"])

    wider = _timeline(_clip("a", size=20))
    wider["theme_overrides"]["visual"]["canvas"]["width"] = W * 2
    _, canvas = _resolve(workspace, wider, {"theme_path": str(theme)})
    keys.add(canvas[0]["cache_key"])

    with monkeypatch.context() as patched:
        patched.setattr(python_adapter, "renderer_digest", lambda: "other-python-profile")
        _, renderer = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    keys.add(renderer[0]["cache_key"])
    assert len(keys) == 4

    # Back on the original profile, the original copy is current again.
    _, again = _resolve(workspace, _timeline(_clip("a", size=20)), {"theme_path": str(theme)})
    assert again[0]["cache_hit"] is True and again[0]["cache_key"] == base[0]["cache_key"]


@needs_ffmpeg
def test_window_cache_key_binds_the_referenced_asset_bytes_end_to_end(py_pack, workspace):
    """A clip that names a registry asset keys on that asset's bytes: re-encoding
    the media makes the old copy stale, not a hit."""
    timeline = _timeline(_clip("a", size=20, backdrop="base"))
    resolved, records = _resolve(workspace, timeline)
    assert records[0]["cache_hit"] is False
    first_file = _window_file(resolved)
    first_entry = _cached_mov(workspace, records[0]["cache_key"])
    assert first_entry.is_file() and _sha(first_file) == _sha(first_entry)
    first_sha = _sha(first_entry)

    # The same identity is current: the copy is reused, not re-rendered.
    _, again = _resolve(workspace, timeline)
    assert again[0]["cache_hit"] is True and again[0]["cache_key"] == records[0]["cache_key"]

    # Re-encode the referenced media in place; the pixels the element composes change.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=blue:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "base.mp4")],
        check=True, capture_output=True,
    )

    rekeyed, changed = _resolve(workspace, timeline)
    assert changed[0]["cache_key"] != records[0]["cache_key"]
    assert changed[0]["cache_hit"] is False
    new_entry = _cached_mov(workspace, changed[0]["cache_key"])
    assert new_entry != first_entry and new_entry.is_file()
    assert _window_file(rekeyed).is_file() and _window_file(rekeyed) != first_file
    # The stale entry is left untouched beside the fresh one.
    assert _sha(first_entry) == first_sha


@needs_ffmpeg
def test_window_cache_key_binds_only_the_referenced_asset_bytes_end_to_end(py_pack, workspace):
    """Only the assets the window names key it: re-encoding an unreferenced
    registry asset leaves the copy current, re-encoding the referenced one
    makes it stale."""
    (workspace / "extra.mp4").write_bytes((workspace / "base.mp4").read_bytes())
    assets = _assets()
    assets["assets"]["extra"] = {"file": "extra.mp4", "type": "video/mp4", "duration": 6,
                                 "fps": FPS, "resolution": f"{W}x{H}"}
    timeline = _timeline(_clip("a", size=20, backdrop="base"))
    resolved, records = _resolve(workspace, timeline, assets=assets)
    assert records[0]["cache_hit"] is False
    first_file = _window_file(resolved)
    first_sha = _sha(first_file)

    # The element never names "extra"; re-encoding it cannot change the key.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=green:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "extra.mp4")],
        check=True, capture_output=True,
    )
    _, unrelated = _resolve(workspace, timeline, assets=assets)
    assert unrelated[0]["cache_key"] == records[0]["cache_key"]
    assert unrelated[0]["cache_hit"] is True

    # The element names "base"; re-encoding it makes the copy stale.
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"color=blue:s={W}x{H}:r={FPS}:d=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         str(workspace / "base.mp4")],
        check=True, capture_output=True,
    )
    rekeyed, changed = _resolve(workspace, timeline, assets=assets)
    assert changed[0]["cache_key"] != records[0]["cache_key"]
    assert changed[0]["cache_hit"] is False
    new_file = _window_file(rekeyed)
    assert new_file != first_file and new_file.is_file()
    assert _sha(first_file) == first_sha


@needs_ffmpeg
def test_crashing_render_of_another_element_keeps_the_first_approved_copy(py_pack, workspace):
    """A crashing render of a different element (py-crash) publishes nothing and leaves the entry."""
    _, approved = _resolve(workspace, _timeline(_clip("a", size=20)))
    approved_entry = _cached_mov(workspace, approved[0]["cache_key"])
    assert approved_entry.is_file()
    approved_sha = _sha(approved_entry)

    with pytest.raises(python_adapter.PythonAdapterError, match="boom"):
        _resolve(workspace, _timeline(_clip("a", "py-crash", size=99)))

    assert _entries(workspace) == {approved[0]["cache_key"]}
    assert _sha(approved_entry) == approved_sha
    _, again = _resolve(workspace, _timeline(_clip("a", size=20)))
    assert again[0]["cache_hit"] is True
    assert again[0]["cache_key"] == approved[0]["cache_key"]


@needs_ffmpeg
def test_failed_render_of_the_same_element_keeps_the_last_approved_copy(py_pack, workspace):
    """py-square approved at size 20, then 24; a failed size-99 render of it keeps 24's entry."""
    _resolve(workspace, _timeline(_clip("a", size=20)))
    resolved, last = _resolve(workspace, _timeline(_clip("a", size=24)))
    last_entry = _cached_mov(workspace, last[0]["cache_key"])
    assert _sha(_window_file(resolved)) == _sha(last_entry)
    before = {key: _sha(_cached_mov(workspace, key)) for key in _entries(workspace)}
    assert len(before) == 2

    with pytest.raises(python_adapter.PythonAdapterError, match="rejected size"):
        _resolve(workspace, _timeline(_clip("a", size=99)))

    after = {key: _sha(_cached_mov(workspace, key)) for key in _entries(workspace)}
    assert after == before
    again, hit = _resolve(workspace, _timeline(_clip("a", size=24)))
    assert hit[0]["cache_hit"] is True and hit[0]["cache_key"] == last[0]["cache_key"]
    assert _window_file(again) != last_entry
    assert _sha(_window_file(again)) == before[last[0]["cache_key"]]


@needs_ffmpeg
def test_timed_out_render_after_a_frame_leaves_the_last_approved_copy(py_pack, workspace, monkeypatch):
    """py-square approved at size 20, then 24; a size-98 render that delivers one
    frame and then hangs is cancelled at its limit and keeps 24's entry."""
    _resolve(workspace, _timeline(_clip("a", size=20)))
    resolved, last = _resolve(workspace, _timeline(_clip("a", size=24)))
    last_entry = _cached_mov(workspace, last[0]["cache_key"])
    assert _sha(_window_file(resolved)) == _sha(last_entry)
    before = {key: _sha(_cached_mov(workspace, key)) for key in _entries(workspace)}
    assert len(before) == 2

    with monkeypatch.context() as patched:
        patched.setenv(python_adapter.TIMEOUT_ENV, "5")
        with pytest.raises(python_adapter.PythonAdapterError, match="timed out after 5s"):
            _resolve(workspace, _timeline(_clip("a", size=98)))

    # The cancelled render publishes nothing: no partial entry, no staging file.
    after = {key: _sha(_cached_mov(workspace, key)) for key in _entries(workspace)}
    assert after == before
    again, hit = _resolve(workspace, _timeline(_clip("a", size=24)))
    assert hit[0]["cache_hit"] is True and hit[0]["cache_key"] == last[0]["cache_key"]
    assert _window_file(again) != last_entry
    assert _sha(_window_file(again)) == before[last[0]["cache_key"]]


# -- PG-1 provider-receipt interfaces: landed; pinned to their owning module ---
#
# The Plan 128/125 join landed on this lineage (Agent ``release/18/plan-138``
# forward-merged ``release/18/main`` at ac32c4711), so the three Agent-side
# provider-receipt interfaces (CR-3/3d/5, EA-2f/g/h) exist in their Agent
# modules.  The fourth, ``freeze_clip_render_request``, is a Runtime
# ``RealmStore`` method -- never an Agent module attribute -- so the earlier
# guard that asserted all four names were absent from the Agent modules could
# never fire for it (R1.11).  Pin each interface to the module that owns it.
PG1_AGENT_RECEIPT_INTERFACES = (
    ("astrid.sdk.invocation", "lookup_clip_copy"),
    ("astrid.packs.rendering.actions.render.task_adapter", "_clip_identity"),
    ("astrid.packs.rendering.actions.render.task_adapter", "execute_clip_task"),
)
PG1_RUNTIME_RECEIPT_MODULE = "runtime_protocol.store"
PG1_RUNTIME_RECEIPT_CLASS = "RealmStore"
PG1_RUNTIME_RECEIPT_INTERFACE = "freeze_clip_render_request"


class ProviderReceiptInterfacesLanded:
    __test__ = True

    def test_pg1_agent_receipt_interfaces_live_in_their_agent_modules(self):
        for module_name, interface in PG1_AGENT_RECEIPT_INTERFACES:
            module = importlib.import_module(module_name)
            assert hasattr(module, interface), (
                f"{module_name}.{interface} is missing. The Plan 128/125 provider join "
                "(CR-3/3d/5, EA-2f/g/h) landed on this lineage; restore the interface or "
                "re-pin the receipt tests"
            )

    def test_pg1_runtime_receipt_interface_lives_on_the_runtime_store(self):
        module = importlib.import_module(PG1_RUNTIME_RECEIPT_MODULE)
        store = getattr(module, PG1_RUNTIME_RECEIPT_CLASS)
        assert hasattr(store, PG1_RUNTIME_RECEIPT_INTERFACE), (
            f"{PG1_RUNTIME_RECEIPT_MODULE}.{PG1_RUNTIME_RECEIPT_CLASS}."
            f"{PG1_RUNTIME_RECEIPT_INTERFACE} is missing. The Runtime side of the Plan 128/125 "
            "provider join (EA-2f/g/h) owns this provider receipt"
        )

    def test_fenced_copy_lookup_is_stale_or_missing(self, ledger):
        """Before a settle, under a stale fence and with an output missing, the
        lookup presents no current copy; another identity's copy is not current."""
        service, admit, lookup = ledger
        task, attempt = admit("first", "a" * 64, 1)
        assert lookup("a" * 64) is None
        with pytest.raises(LeaseError):
            service.settle_attempt(attempt["attempt_id"],
                                   {**_lease(attempt), "fence": attempt["fence"] + 1,
                                    "outputs": _outputs("first")}, idempotency_key="wrong-fence")
        assert lookup("a" * 64) is None
        _settle(service, attempt, "first")
        found = lookup("a" * 64)
        assert found["current"] is True
        assert found["task"]["task_id"] == task
        assert set(found["outputs"]) == {"clip_copy", "contact_sheet"}
        assert lookup("b" * 64)["current"] is False
        service.cas.path_for(hashlib.sha256(b"first-sheet").hexdigest()).unlink()
        assert lookup("a" * 64) is None

    def test_newer_identity_fences_a_late_result_and_keeps_the_prior_copy(self, ledger):
        """A late result for an older identity is fenced; a newer identity that
        failed keeps the last approved copy until a current one settles."""
        service, admit, lookup = ledger
        first, a = admit("first", "a" * 64, 1)
        _settle(service, a, "first")
        time.sleep(0.02)
        _, late = admit("late", "b" * 64, 2)
        time.sleep(0.02)
        _, failed = admit("failed", "c" * 64, 3, worker="b")
        service.fail_attempt(failed["attempt_id"],
                            {**_lease(failed), "error": {"code": "executor_failed", "message": "fixture failure"}},
                            idempotency_key="failed-settle")
        time.sleep(0.02)
        _settle(service, late, "late")
        found = lookup("c" * 64)
        assert found["task"]["task_id"] == first and found["current"] is False
        newest, attempt = admit("newest", "c" * 64, 3, worker="b")
        _settle(service, attempt, "newest")
        assert lookup("c" * 64)["task"]["task_id"] == newest
        assert lookup("c" * 64)["current"] is True
