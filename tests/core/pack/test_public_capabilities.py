"""PK-5: describe a host's public entries, and preflight one optional feature.

Every synthetic test builds its packs under ``tmp_path``, injects a fake ``discover`` and patches
``disabled_ids``, so the real home, the real packs and the real project config are never read. The
host hooks are real files that record their own import and call, and every provider hook raises on
import: "listing and preflight run no code but the authorized host" is observed, not assumed.

The caller fixture is PK-1's ``SHARED_CALLER_FIXTURE``/``SHARED_CALLER_SCHEMA``
(``plans/140-h3-reference-controls/inputs.md#references``), exercised end to end.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation.entries import (
    EffectSelectionRefused,
    contributed_entries,
    recheck_entry_effects,
)
from astrid.core.pack import capabilities
from astrid.core.pack.capabilities import (
    CAPABILITY_CONTRACT_VERSION,
    CHOOSE,
    CONFLICT,
    INCOMPATIBLE,
    NONE,
    NOT_APPLICABLE,
    OK,
    UNAVAILABLE,
    describe_public_entries,
    parse_query,
    preflight,
    recheck_selection,
)
from astrid.core.pack.relationships import SHARED_CALLER_FIXTURE, SHARED_CALLER_SCHEMA
from astrid.core.pack.transaction import GroupSnapshot

POINT = """description: %(description)s
version: 1
min_supported: 1
side: agent
cardinality: many
effects_allowed: [none, read]
protocol: %(protocol)s
schema:
  type: object
  additionalProperties: false
  properties:
    operations:
      type: array
      minItems: 1
      items: {type: object}
    preflight: {type: string}
    entries: {type: array}
"""

PROTOCOL = "class Provider:\n    \"\"\"The fixture never resolves this: only ``entry()`` imports it.\"\"\"\n"

# The same point, open to the fields an installed workflow manifest declares beside the
# shared ones: a host that publishes its entry through ``vibecomfy.workflows`` names its
# ``ready_root``, which the closed schema above refuses.
OPEN_POINT = """description: %(description)s
version: 1
min_supported: 1
side: agent
cardinality: many
effects_allowed: [none, read]
protocol: %(protocol)s
schema:
  type: object
  additionalProperties: true
  properties:
    operations:
      type: array
      minItems: 1
      items: {type: object}
    preflight: {type: string}
    entries: {type: array}
"""

HOST_VERDICT = ('return {"applicable": True, "components": ["image", "video"], "limits": [], '
                '"reason": "", "fix": ""}')
STILL_VERDICT = (
    'if query["component"] == "video":\n'
    '        return {"applicable": False, "reason": "this host generates still images",\n'
    '                "fix": "ask for the image component"}\n'
    '    return {"applicable": True, "components": ["image"], "limits": [], "reason": "", "fix": ""}')
PROVIDER_BOOM = ("from pathlib import Path\n"
                 "Path({log!r}).write_text('imported', encoding='utf-8')\n"
                 "raise RuntimeError('a provider is never run by listing or preflight')\n")

PACKS = ("steerable_motion", "colorpack", "ramp", "alternate", "strict", "swatchpal", "rogue",
         "retake", "required_dep")


@dataclass(frozen=True)
class _Record:
    """Shaped like ``astrid.core.pack.discovery.DiscoveredPack``: id, pack_dir, pack.version."""

    id: str
    pack_dir: Path

    @property
    def pack(self) -> SimpleNamespace:
        return SimpleNamespace(version="1.0.0")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _point(root: Path, pack_id: str, name: str, description: str, *, protocol: str = "data") -> None:
    _write(root / pack_id / "extensions" / "points" / f"{name}.yaml",
           POINT % {"description": description, "protocol": protocol})
    if protocol != "data":
        _write(root / pack_id / "extensions" / "points" / protocol.split(":", 1)[0], PROTOCOL)


def _contribution(summary: str, *, operations=None, preflight=None, entries=None,
                  ready_root=None) -> str:
    text = f"api: 1\nsummary: {json.dumps(summary)}\nexample: run it\neffects: none\n"
    if ready_root is not None:
        text += f"ready_root: {json.dumps(ready_root)}\n"
    if preflight is not None:
        text += f"preflight: {preflight}\n"
    if operations is not None:
        text += "operations: " + json.dumps(operations) + "\n"
    if entries is not None:
        text += "entries: " + json.dumps(entries) + "\n"
    return text


def _hook(log: Path, statement: str) -> str:
    """A host hook that records its import and its one call, then runs ``statement``."""
    return (
        "import json\n"
        "from pathlib import Path\n"
        f"_LOG = Path({str(log)!r})\n"
        "def _record(event, **fields):\n"
        "    with _LOG.open('a', encoding='utf-8') as handle:\n"
        "        handle.write(json.dumps({'event': event, **fields}, sort_keys=True) + '\\n')\n"
        "_record('import')\n"
        "def preflight(*, query, shot):\n"
        "    _record('call', query=query, shot=shot)\n"
        f"    {statement}\n"
    )


def _calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _world(tmp_path: Path) -> SimpleNamespace:
    """Two declared hosts, three providers, one undeclared contributor and one caller."""
    packs = tmp_path / "packs"
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)

    # The video host publishes `h3`; the non-video host publishes `swatch`.
    _point(packs, "steerable_motion", "workflows", "Video host workflow surface.")
    _point(packs, "steerable_motion", "provider", "Video host provider surface.",
           protocol="protocol.py:Provider")
    _point(packs, "colorpack", "workflows", "Still-image host workflow surface.")
    _point(packs, "colorpack", "palette", "Still-image host palette surface.",
           protocol="protocol.py:Provider")

    _write(packs / "steerable_motion/extensions/steerable_motion.workflows/hooks.py",
           _hook(logs / "steerable_motion.log", HOST_VERDICT))
    _write(packs / "steerable_motion/extensions/steerable_motion.workflows/h3.yaml",
           _contribution("The video host entry.", preflight="hooks.py:preflight",
                         entries=[{"id": "h3", "kind": "video", "modes": ["t2v"]}]))
    _write(packs / "colorpack/extensions/colorpack.workflows/hooks.py",
           _hook(logs / "colorpack.log", STILL_VERDICT))
    _write(packs / "colorpack/extensions/colorpack.workflows/swatch.yaml",
           _contribution("The still-image host entry.", preflight="hooks.py:preflight",
                         entries=[{"id": "swatch", "kind": "image", "modes": ["t2i"]}]))

    # Providers declare the operation they implement; their code is never run here.
    # One key per point: two packs sharing a key shadow each other instead of both being admitted.
    for pack_id, key, operations in (
        ("ramp", "ramp", [{"operation": "reference.strength", "version": 1}]),
        ("alternate", "alternate", [{"operation": "reference.strength", "version": 1}]),
        ("strict", "strict", [{"operation": "reference.strength", "version": 2}]),
        ("swatchpal", "swatchpal", [{"operation": "caption.palette", "version": 1}]),
        ("rogue", "sneak", [{"operation": "reference.strength", "version": 1}]),
    ):
        point = "colorpack.palette" if pack_id == "swatchpal" else "steerable_motion.provider"
        _write(packs / pack_id / "extensions" / point / f"{key}.yaml",
               _contribution(f"{pack_id} {key}.", operations=operations))
        _write(packs / pack_id / "extensions" / point / "hooks.py",
               PROVIDER_BOOM.format(log=logs / f"{pack_id}.log"))

    entries = [
        {
            "id": "h3", "kind": "video", "modes": ["t2v"], "source": "workflow",
            "contribution": "steerable_motion.h3",
            "pack_root": str(packs / "steerable_motion"),
            "preflight": "hooks.py:preflight",
            "inputs": [{"name": "street", "type": "file"}],
            "operations": [
                {"operation": "reference.strength", "version": 1,
                 "components": ["image", "video", "soundtrack", "audio"],
                 "schema": dict(SHARED_CALLER_SCHEMA)},
                {"operation": "motion.blend", "version": 1},
            ],
        },
        {
            "id": "swatch", "kind": "image", "modes": ["t2i"], "source": "workflow",
            "contribution": "colorpack.swatch",
            "pack_root": str(packs / "colorpack"),
            "preflight": "hooks.py:preflight",
            "operations": [{"operation": "caption.palette", "version": 1}],
        },
    ]
    index = {"packs": [
        {"pack_id": "steerable_motion", "dependencies": {"packs": []},
         "normal_entrypoints": ["generate video --entry h3"]},
        {"pack_id": "colorpack", "dependencies": {"packs": []}, "normal_entrypoints": ["swatch"]},
        {"pack_id": "ramp", "dependencies": {"packs": ["steerable_motion"]}},
        {"pack_id": "alternate", "dependencies": {"packs": ["steerable_motion"]}},
        {"pack_id": "strict", "dependencies": {"packs": ["steerable_motion"]}},
        {"pack_id": "swatchpal", "dependencies": {"packs": ["colorpack"]}},
        {"pack_id": "rogue", "dependencies": {"packs": []}},
        {"pack_id": "retake", "dependencies": {"packs": ["steerable_motion"]},
         "normal_entrypoints": ["retake.run"]},
        {"pack_id": "required_dep", "dependencies": {"packs": []}},
    ]}
    group = GroupSnapshot(
        transaction_id="a" * 32, revision=3, paths={pack_id: packs / pack_id for pack_id in PACKS},
        removals=(),
        admissions={pack_id: {"packId": pack_id, "committedRevision": 3,
                              "transactionId": "a" * 32} for pack_id in PACKS},
        refresh_pending=False, pins={})
    registry = ExtensionRegistry(
        roots=[Root("installed", packs, True, "test pack")],
        sdk_root=tmp_path / "no-sdk" / "extensions",
        discover=lambda **_: [_Record(pack_id, packs / pack_id) for pack_id in PACKS],
    ).load()
    return SimpleNamespace(
        packs=packs, logs=logs, registry=registry, index=index, entries=entries, group=group,
        shot={"occurrence": "shot-7", "revision": "r12", "inputs": [
            {"input_id": "street", "component": "image", "media": "m2"},
            {"input_id": "motion", "component": "video", "media": "m3"}]},
    )


def _discovered_world(tmp_path: Path) -> SimpleNamespace:
    """One host whose public entry is read from its installed manifest, plus one provider.

    ``vibecomfy`` owns the workflow point and ``steerable_motion`` contributes ``h3`` to it, so
    the entry rows come from the registry's own discovery and no caller supplies them.
    """
    packs = tmp_path / "packs"
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    pack_ids = ("vibecomfy", "steerable_motion", "ramp")

    _write(packs / "vibecomfy/extensions/points/workflows.yaml",
           OPEN_POINT % {"description": "Installed workflow surface.", "protocol": "data"})
    _point(packs, "steerable_motion", "provider", "Video host provider surface.",
           protocol="protocol.py:Provider")

    folder = packs / "steerable_motion/extensions/vibecomfy.workflows"
    (folder / "ready").mkdir(parents=True, exist_ok=True)
    _write(folder / "hooks.py", _hook(logs / "steerable_motion.log", HOST_VERDICT))
    _write(folder / "h3.yaml", _contribution(
        "The video host entry.", preflight="hooks.py:preflight", ready_root="ready",
        entries=[{"id": "h3", "kind": "video", "modes": ["t2v"], "bundle": "h3.json",
                  "operations": [{"operation": "reference.strength", "version": 1,
                                  "components": ["image", "video"]}],
                  "preflight": "hooks.py:preflight"}]))
    _write(packs / "ramp/extensions/steerable_motion.provider/ramp.yaml",
           _contribution("ramp ramp.", operations=[
               {"operation": "reference.strength", "version": 1}]))
    _write(packs / "ramp/extensions/steerable_motion.provider/hooks.py",
           PROVIDER_BOOM.format(log=logs / "ramp.log"))

    index = {"packs": [
        {"pack_id": "vibecomfy", "dependencies": {"packs": []}},
        {"pack_id": "steerable_motion", "dependencies": {"packs": ["vibecomfy"]},
         "normal_entrypoints": ["generate video --entry h3"]},
        {"pack_id": "ramp", "dependencies": {"packs": ["steerable_motion"]}},
    ]}
    group = GroupSnapshot(
        transaction_id="a" * 32, revision=3,
        paths={pack_id: packs / pack_id for pack_id in pack_ids}, removals=(),
        admissions={pack_id: {"packId": pack_id, "committedRevision": 3,
                              "transactionId": "a" * 32} for pack_id in pack_ids},
        refresh_pending=False, pins={})
    registry = ExtensionRegistry(
        roots=[Root("installed", packs, True, "test pack")],
        sdk_root=tmp_path / "no-sdk" / "extensions",
        discover=lambda **_: [_Record(pack_id, packs / pack_id) for pack_id in pack_ids],
    ).load()
    return SimpleNamespace(
        packs=packs, logs=logs, registry=registry, index=index, group=group,
        shot={"occurrence": "shot-7", "revision": "r12", "inputs": [
            {"input_id": "street", "component": "image", "media": "m2"}]},
    )


@pytest.fixture(autouse=True)
def _no_live_config(monkeypatch):
    """The real project config is never read: no contribution is disabled by default."""
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())


@pytest.fixture
def world(tmp_path):
    return _world(tmp_path)


def _query(**overrides) -> dict:
    """The PK-1 caller fixture, plus whatever the test narrows."""
    base = {"host": SHARED_CALLER_FIXTURE.host, "entry": SHARED_CALLER_FIXTURE.entry,
            "operation": SHARED_CALLER_FIXTURE.operation, "version": SHARED_CALLER_FIXTURE.version}
    base.update(overrides)
    return base


def _ask(world: SimpleNamespace, **overrides) -> dict:
    return preflight(_query(**overrides), registry=world.registry, index=world.index,
                     entries=world.entries, group=world.group, shot=world.shot)


def _describe(world: SimpleNamespace, pack_id: str) -> dict:
    return describe_public_entries(pack_id=pack_id, registry=world.registry, index=world.index,
                                   entries=world.entries, group=world.group)


def _providers(answer: dict) -> list[str]:
    return [row["provider"] for row in answer["choices"]]


def _contribution_digest(world: SimpleNamespace, point: str, contribution: str) -> str:
    """The registry's content digest of one admitted contribution."""
    row = next(row for row in world.registry.contributions(point) if row.id == contribution)
    return row.digest


def _restrict_alternate_to_video(world: SimpleNamespace) -> None:
    """Rewrite the alternate provider so it covers the video component only."""
    _write(world.packs / "alternate/extensions/steerable_motion.provider/alternate.yaml",
           _contribution("alternate alternate.", operations=[
               {"operation": "reference.strength", "version": 1, "components": ["video"]}]))
    world.registry.load()


def _pin(world: SimpleNamespace) -> tuple[dict, str]:
    """Preview the image component and pin ``ramp.ramp``: its binding and digest."""
    preview = _ask(world, input_id="street", component="image")
    digest = next(row["digest"] for row in preview["choices"] if row["provider"] == "ramp.ramp")
    selection = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
                 "digest": digest, "selection_revision": preview["selection_revision"]}
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == OK
    return rechecked["binding"], digest


def test_static_listing_describes_the_host_entries_operations_and_contributions(world):
    described = _describe(world, "steerable_motion")
    assert described["contract_version"] == CAPABILITY_CONTRACT_VERSION
    assert described["installed"] is True
    assert described["public_entrypoints"] == ["generate video --entry h3"]
    assert [row["id"] for row in described["entries"]] == ["h3"]
    entry = described["entries"][0]
    assert (entry["kind"], entry["modes"], entry["active"]) == ("video", ["t2v"], True)
    assert [row["operation"] for row in entry["operations"]] == ["reference.strength", "motion.blend"]
    # The caller fixture's operation is the versioned one, carrying the shared value schema.
    strength = next(row for row in described["operations"] if row["operation"] == "reference.strength")
    assert (strength["entry"], strength["version"]) == ("h3", SHARED_CALLER_FIXTURE.version)
    assert strength["schema"] == SHARED_CALLER_SCHEMA
    # Asking for a capability stays apart from implementing one.
    assert sorted(row["id"] for row in described["contributions"]) == [
        "alternate.alternate", "ramp.ramp", "rogue.sneak", "steerable_motion.h3",
        "strict.strict"]
    assert {row["point"] for row in described["contributions"]} == {
        "steerable_motion.provider", "steerable_motion.workflows"}
    assert described["problems"] == []


def test_static_listing_invokes_no_code(world):
    for pack_id in ("steerable_motion", "colorpack"):
        assert _describe(world, pack_id)["entries"]
    # Every hook below raises or records on import; none of them was imported.
    assert (world.packs / "ramp/extensions/steerable_motion.provider/hooks.py").is_file()
    assert [log.name for log in world.logs.iterdir()] == []


def test_preflight_returns_the_host_contract_applicability_and_compatible_choices(world):
    answer = _ask(world, shot_occurrence="shot-7", input_id="street", component="image",
                  expected_revision="r12")
    assert answer["contract_version"] == CAPABILITY_CONTRACT_VERSION
    assert answer["status"] == CHOOSE
    assert (answer["host"], answer["entry"], answer["operation"], answer["version"]) == \
        SHARED_CALLER_FIXTURE.identity
    assert answer["installed"] is True
    assert answer["applicability"] == {"applicable": True, "source": "host",
                                       "components": ["image", "video"], "limits": []}
    # Two compatible providers: the caller chooses, and nothing is run to find them.
    assert _providers(answer) == ["alternate.alternate", "ramp.ramp"]
    assert answer["schema"] == SHARED_CALLER_SCHEMA
    assert answer["remedies"] == []
    assert answer["selection_revision"]
    # The v2-only provider is a limitation with a remedy, never a silent third choice.
    assert [row["reason"] for row in answer["limitations"] if "strict.strict" in row["reason"]]
    assert "rogue.sneak" in " ".join(row["reason"] for row in answer["limitations"])


def test_explicit_preflight_runs_only_the_authorized_host_and_submits_no_job(world):
    answer = _ask(world, input_id="street", component="image")
    assert answer["status"] == CHOOSE
    calls = _calls(world.logs / "steerable_motion.log")
    assert [row["event"] for row in calls] == ["import", "call"]
    assert set(calls[1]) == {"event", "query", "shot"}
    assert calls[1]["query"]["host"] == "steerable_motion"
    assert calls[1]["shot"]["revision"] == "r12"
    # The other host and every provider stayed unloaded: their hooks raise on import.
    assert [log.name for log in world.logs.iterdir()] == ["steerable_motion.log"]
    # Preflight answers a question; it never creates a job or spends.
    assert not [key for key in answer if "job" in key or "attempt" in key or "receipt" in key]


def test_preflight_reports_an_unavailable_operation(world):
    answer = _ask(world, operation="reference.sharpness")
    assert answer["status"] == UNAVAILABLE
    assert answer["choices"] == [] and answer["selection_revision"] == ""
    assert answer["applicability"]["applicable"] is False
    assert "reference.strength" in answer["remedies"][0]["fix"]
    # The host is not asked about an operation it does not expose.
    assert _calls(world.logs / "steerable_motion.log") == []


def test_preflight_leaves_stock_generation_usable_with_no_provider(world):
    answer = _ask(world, operation="motion.blend")
    assert answer["status"] == NONE
    assert answer["choices"] == []
    assert "stock generation stays usable" in answer["remedies"][0]["fix"]
    assert answer["applicability"]["applicable"] is True


def test_preflight_reports_a_single_compatible_provider_as_ok(world, monkeypatch):
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"alternate.alternate"}))
    world.registry.load()
    answer = _ask(world, input_id="street", component="image")
    assert answer["status"] == OK
    assert _providers(answer) == ["ramp.ramp"]
    assert answer["remedies"] == []


def test_preflight_excludes_an_incompatible_provider_version(world):
    answer = _ask(world, input_id="street", component="image")
    strict = next(row for row in answer["limitations"] if "strict.strict" in row["reason"])
    assert "v2" in strict["reason"] and "v1" in strict["reason"]
    assert "strict.strict" not in _providers(answer)


def test_preflight_filters_a_provider_restricted_to_another_component(world):
    _restrict_alternate_to_video(world)
    # A declaration that names components covers only them: the still-image ask loses the
    # provider, with the reason and the component it does cover.
    image = _ask(world, input_id="street", component="image")
    assert _providers(image) == ["ramp.ramp"]
    limited = next(row for row in image["limitations"] if "alternate.alternate" in row["reason"])
    assert "only for video" in limited["reason"]
    # The host verdict covers video too, so the video ask still offers both providers.
    video = _ask(world, input_id="motion", component="video")
    assert _providers(video) == ["alternate.alternate", "ramp.ramp"]
    assert video["applicability"]["components"] == ["image", "video"]


def test_preflight_refuses_an_incompatible_host_contract_version(world):
    answer = _ask(world, version=2)
    assert answer["status"] == INCOMPATIBLE
    assert answer["choices"] == []
    assert "v1" in answer["remedies"][0]["fix"]
    assert _calls(world.logs / "steerable_motion.log") == []


def test_preflight_reports_a_disabled_contributor_with_its_remedy(world, monkeypatch):
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"ramp.ramp"}))
    world.registry.load()
    answer = _ask(world, input_id="street", component="image")
    assert answer["status"] == OK
    assert _providers(answer) == ["alternate.alternate"]
    disabled = next(row for row in answer["limitations"] if "ramp.ramp" in row["reason"])
    assert "[extensions] disable" in disabled["fix"]
    assert _describe(world, "steerable_motion")["problems"][0]["kind"] == "disabled"


def test_preflight_keeps_the_non_video_host_and_refuses_its_other_component(world):
    image = _ask(world, host="colorpack", entry="swatch", operation="caption.palette",
                 component="image")
    assert image["status"] == OK
    assert _providers(image) == ["swatchpal.swatchpal"]
    assert image["applicability"] == {"applicable": True, "source": "host",
                                      "components": ["image"], "limits": []}
    video = _ask(world, host="colorpack", entry="swatch", operation="caption.palette",
                 component="video")
    assert video["status"] == NOT_APPLICABLE
    assert video["applicability"]["applicable"] is False
    assert "still images" in video["remedies"][0]["reason"]
    assert video["remedies"][0]["fix"] == "ask for the image component"
    # The other host was never asked.
    assert _calls(world.logs / "steerable_motion.log") == []


def test_preflight_keeps_the_declared_contract_when_the_host_declares_no_hook(world):
    entries = [dict(row, preflight=None) for row in world.entries]
    answer = preflight(_query(input_id="street", component="image"), registry=world.registry,
                       index=world.index, entries=entries, group=world.group, shot=world.shot)
    assert answer["status"] == CHOOSE
    assert answer["applicability"] == {"applicable": True, "source": "declared",
                                       "components": ["image", "video", "soundtrack", "audio"],
                                       "limits": []}
    assert _calls(world.logs / "steerable_motion.log") == []


def test_preflight_refuses_a_disabled_host_entry_without_running_it(world, monkeypatch):
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"steerable_motion.h3"}))
    world.registry.load()
    answer = _ask(world, input_id="street", component="image")
    assert answer["status"] == UNAVAILABLE
    assert answer["applicability"] == {"applicable": False, "source": "none",
                                       "components": [], "limits": []}
    assert "not an admitted contribution" in answer["remedies"][0]["reason"]
    assert _calls(world.logs / "steerable_motion.log") == []


def test_preflight_reports_a_broken_host_hook_as_a_remedy(world):
    entries = [dict(row, preflight="hooks.py:absent") for row in world.entries]
    answer = preflight(_query(input_id="street", component="image"), registry=world.registry,
                       index=world.index, entries=entries, group=world.group, shot=world.shot)
    assert answer["status"] == UNAVAILABLE
    assert "could not load its preflight hook" in answer["remedies"][0]["reason"]
    assert "hooks.py:absent" in answer["remedies"][0]["fix"]


def test_preflight_excludes_a_contributor_without_the_declared_owner(world):
    answer = _ask(world, input_id="street", component="image")
    owner = next(row for row in answer["limitations"] if "rogue.sneak" in row["reason"])
    assert "without a direct dependency on steerable_motion" in owner["reason"]
    assert "dependencies.packs" in owner["fix"]
    assert "rogue.sneak" not in _providers(answer)


def test_preflight_applies_the_shot_context(world):
    missing = _ask(world, input_id="missing", component="image")
    assert missing["status"] == NOT_APPLICABLE and "missing" in missing["remedies"][0]["reason"]
    stale = _ask(world, input_id="street", component="image", expected_revision="r11")
    assert stale["status"] == CONFLICT and "r11" in stale["remedies"][0]["reason"]
    other = _ask(world, input_id="street", component="image", shot_occurrence="shot-9")
    assert other["status"] == UNAVAILABLE and "shot-9" in other["remedies"][0]["reason"]
    wrong = _ask(world, input_id="street", component="video")
    assert wrong["status"] == NOT_APPLICABLE and "'image'" in wrong["remedies"][0]["reason"]
    unsupported = _ask(world, input_id="street", component="text")
    assert unsupported["status"] == NOT_APPLICABLE
    assert "soundtrack" in unsupported["remedies"][0]["fix"]


def test_recheck_selection_accepts_a_current_preview_and_pins_the_binding(world):
    preview = _ask(world, input_id="street", component="image")
    digest = next(row["digest"] for row in preview["choices"] if row["provider"] == "ramp.ramp")
    selection = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
                 "digest": digest, "selection_revision": preview["selection_revision"]}
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == OK
    assert rechecked["binding"] == {
        "host": "steerable_motion", "entry": "h3",
        "operation": "reference.strength", "version": 1,
        "host_contribution": "steerable_motion.h3",
        "host_digest": _contribution_digest(world, "steerable_motion.workflows",
                                            "steerable_motion.h3"),
        "owner": "steerable_motion", "point": "steerable_motion.provider",
        "provider": "ramp.ramp", "digest": digest,
        "selection_revision": preview["selection_revision"]}
    assert rechecked["revision"] == preview["selection_revision"]
    # The binding is a selection of its own: handed back unchanged, with the request that
    # previewed it, it is accepted again rather than re-decided.
    repeated = recheck_selection({**_query(input_id="street", component="image"),
                                  **rechecked["binding"]}, registry=world.registry,
                                 index=world.index, entries=world.entries, group=world.group,
                                 shot=world.shot)
    assert repeated["status"] == OK and repeated["binding"] == rechecked["binding"]


def test_recheck_selection_refuses_a_stale_preview(world):
    preview = _ask(world, input_id="street", component="image")
    selection = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
                 "digest": preview["choices"][0]["digest"],
                 "selection_revision": preview["selection_revision"]}
    moved = GroupSnapshot(transaction_id="b" * 32, revision=4, paths=world.group.paths, removals=(),
                          admissions=world.group.admissions, refresh_pending=False, pins={})
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=world.entries, group=moved, shot=world.shot)
    assert rechecked["status"] == CONFLICT
    assert rechecked["intent"]["provider"] == "ramp.ramp"
    assert "preview the operation again" in rechecked["remedies"][0]["fix"]
    assert "binding" not in rechecked


def test_recheck_selection_preserves_a_saved_selection_and_refuses_a_withdrawn_provider(
        world, monkeypatch):
    preview = _ask(world, input_id="street", component="image")
    digest = next(row["digest"] for row in preview["choices"] if row["provider"] == "ramp.ramp")
    saved = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
             "digest": digest, "selection_revision": preview["selection_revision"]}
    # The saved selection still matches: it is pinned, not re-decided.
    assert recheck_selection(saved, registry=world.registry, index=world.index,
                             entries=world.entries, group=world.group,
                             shot=world.shot)["status"] == OK
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"ramp.ramp"}))
    world.registry.load()
    rechecked = recheck_selection(saved, registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == UNAVAILABLE
    assert rechecked["intent"] == {"operation": "reference.strength", "version": 1,
                                   "provider": "ramp.ramp", "digest": digest}
    assert "restore the pinned provider" in rechecked["remedies"][0]["fix"]
    # The saved intent is never silently substituted with the other provider: a
    # refusal carries the preserved intent and its remedies, and no new binding.
    assert set(rechecked) == {"status", "intent", "revision", "limitations", "remedies"}
    assert "ramp.ramp is disabled" in json.dumps(rechecked["limitations"])


def test_recheck_selection_refuses_a_wrong_component_provider(world):
    _restrict_alternate_to_video(world)
    # The preview that excluded it is the one the selection was made against.
    preview = _ask(world, input_id="street", component="image")
    assert _providers(preview) == ["ramp.ramp"]
    selection = {**_query(input_id="street", component="image"), "provider": "alternate.alternate",
                 "digest": _contribution_digest(world, "steerable_motion.provider",
                                                "alternate.alternate"),
                 "selection_revision": preview["selection_revision"]}
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == UNAVAILABLE
    assert "binding" not in rechecked
    assert rechecked["intent"]["provider"] == "alternate.alternate"
    assert "restore the pinned provider" in rechecked["remedies"][0]["fix"]


def test_recheck_selection_refuses_a_changed_provider_point_with_unchanged_provider_bytes(
        world):
    pinned, digest = _pin(world)
    # The same bytes under a second point of the same owner: the provider did not change,
    # the point it is offered through did.
    _point(world.packs, "steerable_motion", "provider2", "Second provider surface.")
    old = world.packs / "ramp/extensions/steerable_motion.provider/ramp.yaml"
    moved = world.packs / "ramp/extensions/steerable_motion.provider2/ramp.yaml"
    moved.parent.mkdir(parents=True, exist_ok=True)
    moved.write_bytes(old.read_bytes())
    old.unlink()
    world.registry.load()

    # Preflight lists providers under the points the host owns, so it is still found.
    preview = _ask(world, input_id="street", component="image")
    ramp = next(row for row in preview["choices"] if row["provider"] == "ramp.ramp")
    assert ramp["point"] == "steerable_motion.provider2"
    assert ramp["digest"] == digest

    rechecked = recheck_selection({**_query(input_id="street", component="image"), **pinned},
                                  registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == CONFLICT
    assert rechecked["intent"]["digest"] == digest
    assert "point" in rechecked["remedies"][0]["reason"]
    fix = rechecked["remedies"][0]["fix"]
    assert "preview the operation again" in fix and "restore" in fix and "reset" in fix
    assert "binding" not in rechecked


def test_recheck_selection_refuses_a_changed_host_entry_with_unchanged_provider_bytes(world):
    pinned, digest = _pin(world)
    _write(world.packs / "steerable_motion/extensions/steerable_motion.workflows/h3.yaml",
           _contribution("The video host entry, revised.", preflight="hooks.py:preflight",
                         entries=[{"id": "h3", "kind": "video", "modes": ["t2v"]}]))
    world.registry.load()

    # The provider is byte-for-byte what was pinned; the host entry is what moved.
    preview = _ask(world, input_id="street", component="image")
    assert next(row["digest"] for row in preview["choices"]
                if row["provider"] == "ramp.ramp") == digest

    rechecked = recheck_selection({**_query(input_id="street", component="image"), **pinned},
                                  registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == CONFLICT
    assert rechecked["intent"]["digest"] == digest
    assert "host digest" in rechecked["remedies"][0]["reason"]
    fix = rechecked["remedies"][0]["fix"]
    assert "preview the operation again" in fix and "restore" in fix and "reset" in fix
    assert "binding" not in rechecked


def test_query_and_selection_parsing_refuse_unknown_fields():
    with pytest.raises(ValueError, match="unknown field"):
        parse_query({**_query(), "provider": "ramp.ramp"})
    with pytest.raises(ValueError, match="dotted machine-readable operation"):
        parse_query(_query(operation="Reference strength"))
    with pytest.raises(ValueError, match="positive integer"):
        parse_query(_query(version=0))
    with pytest.raises(ValueError, match="needs a host pack id"):
        parse_query({**_query(), "host": ""})


def test_preflight_discovers_an_installed_entry_without_supplied_entries(tmp_path):
    world = _discovered_world(tmp_path)
    answer = preflight(_query(input_id="street", component="image"), registry=world.registry,
                       index=world.index, entries=None, group=world.group, shot=world.shot)
    assert answer["status"] in (OK, CHOOSE)
    assert _providers(answer) == ["ramp.ramp"]
    assert answer["host_entry"]["contribution"] == "steerable_motion.h3"
    # The entry was discovered, and only its own host hook ran: once, to answer this question.
    assert [row["event"] for row in _calls(world.logs / "steerable_motion.log")] == \
        ["import", "call"]
    assert [log.name for log in world.logs.iterdir()] == ["steerable_motion.log"]
    selection = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
                 "digest": answer["choices"][0]["digest"],
                 "selection_revision": answer["selection_revision"]}
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=None, group=world.group, shot=world.shot)
    assert rechecked["status"] == OK
    assert rechecked["binding"]["host_contribution"] == "steerable_motion.h3"


def test_build_entry_refuses_a_stale_effect_selection_before_running_anything(tmp_path,
                                                                              monkeypatch):
    world = _discovered_world(tmp_path)
    # The submit-time recheck reads the caller's inventory itself: no live project index.
    monkeypatch.setattr(capabilities, "build_agent_index", lambda: world.index)
    entry = next(row for row in contributed_entries(registry=world.registry)
                 if row["id"] == "h3")
    assert entry["contribution"] == "steerable_motion.h3"
    preview = preflight(_query(), registry=world.registry, index=world.index,
                        group=world.group, shot=world.shot)
    selection = {**_query(), "provider": "ramp.ramp",
                 "digest": preview["choices"][0]["digest"],
                 "selection_revision": preview["selection_revision"]}
    binding = recheck_selection(selection, registry=world.registry, index=world.index,
                                group=world.group, shot=world.shot)["binding"]
    # A fresh binding is accepted, and returned as the binding of the entry being submitted.
    assert recheck_entry_effects(entry, [binding], registry=world.registry, group=world.group,
                                shot=world.shot) == [binding]
    # A selection that names another entry is refused before anything runs.
    with pytest.raises(EffectSelectionRefused) as elsewhere:
        recheck_entry_effects(entry, [{**binding, "entry": "swatch"}], registry=world.registry,
                             group=world.group, shot=world.shot)
    assert elsewhere.value.result["status"] == "unavailable"
    # So is a binding pinned to another contribution of the same owner and entry id.
    with pytest.raises(EffectSelectionRefused) as moved:
        recheck_entry_effects(entry, [{**binding, "host_contribution": "steerable_motion.h3_old"}],
                              registry=world.registry, group=world.group, shot=world.shot)
    assert moved.value.result["status"] == "unavailable"
    assert "steerable_motion.h3_old" in moved.value.result["remedies"][0]["reason"]
    assert "preview the operation again" in moved.value.result["remedies"][0]["fix"]
    # So is the same binding once the installed host entry has changed underneath it.
    _write(world.packs / "steerable_motion/extensions/vibecomfy.workflows/h3.yaml",
           _contribution("The video host entry, revised.", preflight="hooks.py:preflight",
                         ready_root="ready",
                         entries=[{"id": "h3", "kind": "video", "modes": ["t2v"],
                                   "bundle": "h3.json",
                                   "operations": [{"operation": "reference.strength",
                                                   "version": 1,
                                                   "components": ["image", "video"]}],
                                   "preflight": "hooks.py:preflight"}]))
    world.registry.load()
    with pytest.raises(EffectSelectionRefused) as stale:
        recheck_entry_effects(entry, [binding], registry=world.registry, group=world.group,
                             shot=world.shot)
    assert stale.value.result["status"] == "conflict"
    assert "preview the operation again" in stale.value.result["remedies"][0]["fix"]
