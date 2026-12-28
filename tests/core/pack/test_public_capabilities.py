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


def _contribution(summary: str, *, operations=None, preflight=None, entries=None) -> str:
    text = f"api: 1\nsummary: {json.dumps(summary)}\nexample: run it\neffects: none\n"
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


def _host_manifest(world, *declared):
    pack = {"schema_version": 3, "id": "steerable_motion", "name": "Video host",
            "version": "1.0.0", "pack_api": "2.0",
            "documentation": {"kind": "none", "reason": "Fixture."},
            "agent": {"public_operations": list(declared)}}
    _write(world.packs / "steerable_motion/pack.yaml", json.dumps(pack))


def test_a_strict_workflow_can_publish_its_public_operation_once_in_the_host_manifest(world):
    entry = world.entries[0]
    strength, blend = entry.pop("operations")
    _host_manifest(world, dict(strength, entry="h3", default=1), dict(blend, entry="other"))
    described = _describe(world, "steerable_motion")
    assert [row["operation"] for row in described["operations"]] == ["reference.strength"]
    assert _calls(world.logs / "steerable_motion.log") == []
    answer = _ask(world, component="image")
    assert answer["status"] == CHOOSE
    assert answer["schema"] == SHARED_CALLER_SCHEMA
    assert _ask(world, operation="motion.blend")["status"] == UNAVAILABLE


def test_a_public_operation_requires_the_admitted_entry_and_its_own_root(world):
    entry = world.entries[0]
    strength, _ = entry.pop("operations")
    _host_manifest(world, dict(strength, entry="h3"), dict(strength, entry="undeclared"))
    entry["id"] = "undeclared"
    assert _ask(world, entry="undeclared")["status"] == UNAVAILABLE
    entry["id"] = "h3"
    entry["pack_root"] = str(world.packs / "different")
    assert _ask(world)["status"] == UNAVAILABLE
    assert _calls(world.logs / "steerable_motion.log") == []


@pytest.mark.parametrize("bad", [{"version": False}, {"invented": 1}])
def test_bad_public_operations_are_refused_before_any_host_call(world, bad):
    strength, _ = world.entries[0].pop("operations")
    _host_manifest(world, {**strength, "entry": "h3", **bad})
    assert _ask(world)["status"] == UNAVAILABLE
    assert _calls(world.logs / "steerable_motion.log") == []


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


@pytest.mark.parametrize("given", [True, False])
def test_preflight_excludes_a_provider_for_a_different_component(world, given):
    provider = world.packs / "ramp/extensions/steerable_motion.provider/ramp.yaml"
    _write(provider, _contribution("Video only.", operations=[
        {"operation": "reference.strength", "version": 1, "components": ["video"]}]))
    world.registry.load()
    image = _ask(world, input_id="street", component="image" if given else "")
    assert image["status"] == OK and _providers(image) == ["alternate.alternate"]
    assert any("ramp.ramp" in row["reason"] and "image" in row["reason"] for row in image["limitations"])
    assert "ramp.ramp" in _providers(_ask(world, input_id="motion", component="video"))


@pytest.mark.parametrize("change", ["host", "point"])
def test_a_changed_host_or_provider_point_invalidates_the_same_provider_bytes(world, change):
    preview = _ask(world, component="image")
    choice = next(row for row in preview["choices"] if row["provider"] == "ramp.ramp")
    selected = {**_query(component="image"), "provider": choice["provider"], "digest": choice["digest"],
                "selection_revision": preview["selection_revision"]}
    if change == "host":
        path = world.packs / "steerable_motion/extensions/steerable_motion.workflows/h3.yaml"
        _write(path, path.read_text(encoding="utf-8").replace("video host entry", "revised video host entry"))
    else:
        _point(world.packs, "steerable_motion", "newpoint", "Replacement", protocol="protocol.py:Provider")
        folder = world.packs / "ramp/extensions/steerable_motion.provider"
        folder.rename(folder.with_name("steerable_motion.newpoint"))
    world.registry.load()
    current = _ask(world, component="image")
    assert any(row["provider"] == choice["provider"] and row["digest"] == choice["digest"]
               for row in current["choices"])
    assert current["selection_revision"] != preview["selection_revision"]
    result = recheck_selection(selected, registry=world.registry, index=world.index,
                               entries=world.entries, group=world.group, shot=world.shot)
    assert result["status"] == CONFLICT
    assert "binding" not in result and "preview" in result["remedies"][0]["fix"]


def test_preflight_refuses_duplicate_host_entries_before_calling_any_hook(world):
    world.entries.append(dict(world.entries[0]))
    answer = _ask(world)
    assert answer["status"] == UNAVAILABLE and "ambiguous" in answer["remedies"][0]["reason"]
    assert _calls(world.logs / "steerable_motion.log") == []


def test_recheck_selection_accepts_a_current_preview_and_pins_the_binding(world):
    preview = _ask(world, input_id="street", component="image")
    digest = next(row["digest"] for row in preview["choices"] if row["provider"] == "ramp.ramp")
    selection = {**_query(input_id="street", component="image"), "provider": "ramp.ramp",
                 "digest": digest, "selection_revision": preview["selection_revision"]}
    rechecked = recheck_selection(selection, registry=world.registry, index=world.index,
                                  entries=world.entries, group=world.group, shot=world.shot)
    assert rechecked["status"] == OK
    assert rechecked["binding"] == {
        "host": "steerable_motion", "entry": "h3", "host_entry": preview["host_entry"],
        "owner": "steerable_motion", "point": "steerable_motion.provider", "pack": "ramp",
        "operation": "reference.strength", "version": 1, "provider": "ramp.ramp", "digest": digest,
        "selection_revision": preview["selection_revision"],
    }
    assert preview["host_entry"]["contribution"] == "steerable_motion.h3"
    assert rechecked["revision"] == preview["selection_revision"]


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


def test_query_and_selection_parsing_refuse_unknown_fields():
    with pytest.raises(ValueError, match="unknown field"):
        parse_query({**_query(), "provider": "ramp.ramp"})
    with pytest.raises(ValueError, match="dotted machine-readable operation"):
        parse_query(_query(operation="Reference strength"))
    with pytest.raises(ValueError, match="positive integer"):
        parse_query(_query(version=0))
    with pytest.raises(ValueError, match="needs a host pack id"):
        parse_query({**_query(), "host": ""})
