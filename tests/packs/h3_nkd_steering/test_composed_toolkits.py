"""CS-9: two independent recipe toolkits composed with H3 and the pinned NKD pack.

Controller side only, offline. NKD is installed from CS-11's byte-pinned
receipt (poms_packs fb65468a) through the ordinary group transaction. The two
toolkit fixtures come from a second, separate Git source and declare explicit
ID dependencies on H3 and NKD. One toolkit ships only a points document; the
other ships only a recipe. Neither is enough alone: the points file feeds the
curve action's existing ``points`` input, and the resulting WAV fills the other
toolkit's recipe, which H3 lowers through its one compiler.

The pinned CPU node run is ``test_composed_toolkit_curve.py`` (engine_deps
lane). Here the action's own installed graph builder proves the binding, and
the recipe is filled with a stand-in WAV. Worker custody and "worker uses the
same snapshot" stay claims on Plan 116 P1-C1..C3.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
from importlib.metadata import version
import importlib.util
import json
from pathlib import Path
import shutil

import pytest
import yaml

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation import entries
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.generation.templates import fill, find, installed
from astrid.core.pack import load_pack_manifest
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import install_group, read_group, rollback_group
from astrid.packs.h3_av.shared.contributions import host_provider_inputs
from astrid.sdk.generation import generate
from tests.core.pack.test_transaction import Repository, accepted_refresh, tree_snapshot
from tests.packs.h3_av.test_nkd_package_registration import ID as NKD_ID, POINT
from tests.packs.h3_av.test_nkd_preclaim import _prepare
from tests.packs.h3_av.test_skill_examples_admitted import _ffmpeg
from tests.packs.h3_nkd_steering.test_media_curve import ACTION, PACK as NKD_FIXTURE
from tests.packs.h3_nkd_steering.test_media_curve import _install as install_nkd

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/fixtures/h3_curve_toolkits"
H3 = ROOT / "astrid/packs/h3_av"
POINTS = "curve_points_toolkit"
RECIPES = "curve_recipe_toolkit"
TOOLKITS = (POINTS, RECIPES)
NKD = "h3_nkd_steering"
RECIPE = RECIPES + ":curve-guided-continuation"
NKD_NODES = {"NKDEventCurveAudio", "NKDMiniMaxGuides"}


def toolkit_mirror(tmp_path, name="toolkits"):
    """A second, separate published source holding only the two toolkits' bytes."""
    mirror = Repository(tmp_path / name)
    for pack_id in TOOLKITS:
        shutil.copytree(FIXTURES / pack_id, mirror.work / "packs" / pack_id)
    mirror.publish()
    return mirror


def packs_root():
    return Path.home() / "Astrid/packs"


def install_toolkits(mirror, pack_ids, root=None, **kwargs):
    options = dict(source=mirror.bare, revision=mirror.commit, packs_root=root or packs_root(),
                   python_packages={"vibecomfy": version("vibecomfy")},
                   packs={i: "packs/" + i for i in pack_ids},
                   expected_digests={i: pack_digest(mirror.work / "packs" / i) for i in pack_ids},
                   consent=lambda preview: True, refresh=accepted_refresh)
    options.update(kwargs)
    return install_group(**options)


def remove(mirror, pack_ids):
    # Removal is the existing group tombstone, which CS-10 ruled is also the
    # disable contract (Dev #2822/7464749141); an explicit add re-enables.
    return install_group(source=mirror.bare, packs={}, packs_root=packs_root(),
                         python_packages={"vibecomfy": version("vibecomfy")},
                         remove=tuple(pack_ids), refresh=accepted_refresh)


def installed_points(root=None):
    """Resolve the toolkit-owned points document from its declared resource."""
    toolkit = read_group(root or packs_root()).paths[POINTS]
    assert load_pack_manifest(toolkit / "pack.yaml").id == POINTS
    declared = yaml.safe_load((toolkit / "pack.yaml").read_text(encoding="utf-8"))["resources"]
    path, = [toolkit / row["path"] for row in declared if row["kind"] == "profile"]
    return path


def installed_curve_module(nkd):
    """The installed NKD action's own module, loaded explicitly by path (not discovery)."""
    spec = importlib.util.spec_from_file_location("cs9_installed_media_curve", nkd / "media_curve.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    # The global autouse fixture already isolates HOME.
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "source-state.json"))
    return tmp_path


@pytest.fixture
def media(tmp_path):
    source = tmp_path / "source.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1024x576:r=24:d=3",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", "-t", "3", source)
    cue = tmp_path / "curve.wav"
    # Stand-in for the curve WAV; the real one is produced on the engine lane.
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=220:sample_rate=32000:duration=1",
            "-c:a", "pcm_s16le", cue)
    return {"source": str(source), "cue": str(cue)}


def compile_recipe(name, values, shot_inputs, asset_map, out, monkeypatch, label):
    """Fill one recipe and lower it through H3's typed compiler (dry run)."""
    document = find(name)
    assignments = [hole["name"] + "=" + json.dumps(values[hole["name"]])
                   for hole in document["template"]["holes"] if "set" in hole["source"]]
    request = fill(document, assignments, shot={"shot_id": label, "shot": {"inputs": shot_inputs}})
    path = out / f"{label}.json"
    path.write_text(json.dumps(request))
    observed = {}
    real = entries.build_entry

    def capture(*args, **kwargs):
        built = real(*args, **kwargs)
        observed["graph"] = built["workflow"].compile("api", run_inputs=built["bindings"])
        observed["view"] = built["plan"]["resolved_job_view"]
        return built

    with monkeypatch.context() as patch:
        patch.setattr(entries, "build_entry", capture)
        result = generate.video(entry="h3", placement="runpod", dry_run=True, request=str(path),
                                asset_map=asset_map)
    assert result["status"] == "ready" and result["issues"] == [] and result["fixes"] == [], result
    return request, observed


CONTINUE = {"duration": 3, "prompt": "The cyclist rides on and slows."}
SOURCE = [{"use": "source", "media": "source", "range": [0, 2]}]


def base_continuation(asset_map, out, monkeypatch, label):
    # The unflagged Plan 70 continuation recipe: no `continuation` field.
    request, seen = compile_recipe("h3:continuation", CONTINUE, SOURCE, asset_map, out,
                                   monkeypatch, label)
    assert "continuation" not in request
    return request, seen


def admitted_registry(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("toolkit or NKD discovery attempted Python activation")

    with monkeypatch.context() as patch:
        patch.setattr(registry_module, "_import_ref", forbidden)
        registry = ExtensionRegistry().load()
        recipes = {row[0] for row in installed()}
        inputs = host_provider_inputs(comfyui_facts(registry))
    return registry, recipes, inputs


def test_two_toolkits_compose_points_curve_input_and_recipe_through_h3(isolated, media, monkeypatch):
    root = packs_root()
    # Without providers: base H3 generation compiles, and nothing composed exists.
    _, base = base_continuation(media, isolated, monkeypatch, "base")
    _, recipes, inputs = admitted_registry(monkeypatch)
    assert RECIPE not in recipes and inputs.admitted_actions == ()

    # A toolkit cannot arrive before its hard dependency (missing owner pack).
    mirror = toolkit_mirror(isolated)
    with pytest.raises(PackInstallError) as missing:
        install_toolkits(mirror, [POINTS])
    assert missing.value.code == "missing_dep" and NKD in str(missing.value)
    assert not read_group(root).paths

    nkd = install_nkd(isolated)  # CS-11's byte-pinned receipt
    nkd_pin, nkd_bytes = read_pin(nkd / "PIN"), tree_snapshot(nkd)
    # Independent installs: one transaction per toolkit, from its own source;
    # neither re-installs, copies or re-pins NKD.
    for pack_id in TOOLKITS:
        result = install_toolkits(mirror, [pack_id])
        assert result.changed_ids == (pack_id,)
        assert read_pin(result.paths[pack_id] / "PIN")["commit"] == mirror.commit
        assert pack_digest(result.paths[pack_id]) == pack_digest(FIXTURES / pack_id)
        assert tree_snapshot(nkd) == nkd_bytes and read_pin(nkd / "PIN") == nkd_pin
    group = read_group(root)
    assert set(group.paths) == {NKD, *TOOLKITS}
    assert [p.name for p in root.iterdir() if p.name == NKD] == [NKD]  # one shared NKD
    assert group.pins[NKD]["source"] == nkd_pin["source"] != group.pins[POINTS]["source"]
    for pack_id in TOOLKITS:
        manifest = yaml.safe_load((group.paths[pack_id] / "pack.yaml").read_text())
        assert manifest["dependencies"]["packs"] == ["h3_av", NKD]

    # Effective registry: metadata only, one provider identity per ID, the real
    # NKD tool through normal H3 discovery, and no toolkit contribution.
    registry, recipes, inputs = admitted_registry(monkeypatch)
    rows = [c for c in registry.contributions(POINT) if c.pack in (NKD, *TOOLKITS)]
    assert [c.id for c in rows] == [NKD_ID]
    assert registry.resolve(POINT, NKD_ID).digest == rows[0].digest
    assert [c.id for c in inputs.contributions] == [NKD_ID]
    assert inputs.admitted_actions == (ACTION,) and inputs.selected == ()
    # One pack alone is not enough: the points toolkit ships no recipe and the
    # recipe toolkit ships no points document.
    assert RECIPE in recipes and not any(name.startswith(POINTS + ":") for name in recipes)
    shipped = {i: {p.relative_to(FIXTURES / i).as_posix() for p in (FIXTURES / i).rglob("*")
                   if p.is_file()} for i in TOOLKITS}
    assert shipped == {POINTS: {"pack.yaml", "points/rise-and-settle.json"},
                       RECIPES: {"pack.yaml", "docs/SKILL.md",
                                 "docs/recipes/curve-guided-continuation.json"}}

    # The curve action's existing `points` input takes the toolkit-owned file;
    # the installed action's own spec and graph builder bind it to the pinned node.
    points = installed_points()
    module = installed_curve_module(nkd)
    action = yaml.safe_load((nkd / "pack.yaml").read_text())["actions"]["media_curve"]
    assert {"input": "points", "flag": "--points", "optional": True} in action["invocation"]["command"]["input_args"]
    spec, source = module.curve_spec(mode="W", length=1, fps=24, points=points)
    assert source == points
    assert spec["curve"]["source_sha256"] == hashlib.sha256(points.read_bytes()).hexdigest()
    document = json.loads(points.read_text())
    graph = module.build_graph(spec).compile("api")
    event, = [row for row in graph.values() if row["class_type"] == "NKDEventCurveAudio"]
    assert json.loads(event["inputs"]["curve"])["points"] == document["points"]
    assert event["inputs"]["length"] == 24 and event["inputs"]["guide"] == "W Guide"
    assert json.loads((nkd / "node-source.json").read_text())["commit"] == "c157722a2b484d80dee6b6d3f166c90d9ec197b8"

    # The other toolkit's recipe consumes the WAV; H3's one compiler lowers it
    # with an exact/soft report. Its keep-prefix shape is h3:continuation.
    continuation, _ = base_continuation(media, isolated, monkeypatch, "shape")
    shot = [*SOURCE, {"use": "layout", "media": "cue", "at": 48}]
    request, seen = compile_recipe(RECIPE, CONTINUE, shot, media, isolated, monkeypatch, "composed")
    assert "continuation" not in request
    assert request["media"][0] == continuation["media"][0]
    view = seen["view"]
    guide, = view["guides"]
    assert (guide["id"], guide["modality"], guide["status"]) == ("cue", "audio", "soft")
    assert guide["requested_at"] == {"frame": 48} and guide["resolved_frame"] == 48
    assert guide["phase"] == [0, 0.2]
    assert view["delivered_ownership"]["video_frames"] == {"protected": [[0, 48]], "generated": [[48, 72]]}
    classes = {row["class_type"] for row in seen["graph"].values()}
    assert {"LoadAudio", "MiniMaxH3AddGuide", "MiniMaxH3ExistingVideoMaskedContext"} <= classes
    # Used-node requirements only: installing NKD adds no node to the H3 job.
    assert not classes & NKD_NODES
    assert all("NKD" not in json.dumps(row) for row in view["provider_requirements"])
    # The snapshot selects only the native kinds this job uses (base + guide).
    assert {row["id"] for row in view["providers"]} == {row["id"] for row in base["view"]["providers"]} | {"h3_av.guide"}
    print(json.dumps({"nkd_pin": nkd_pin, "toolkit_commit": mirror.commit,
                      "toolkits": {i: group.pins[i]["digest"] for i in TOOLKITS},
                      "registry": [[c.id, c.pack, c.digest] for c in rows],
                      "points_sha256": spec["curve"]["source_sha256"],
                      "recipe_job_digest": view["job_digest"]}, sort_keys=True, default=str))

    # Base generation is unchanged with every provider installed: the same
    # graph, used providers and job, except that the snapshot's inventory
    # lists the admitted but unused NKD contribution (the only digest input).
    _, after = base_continuation(media, isolated, monkeypatch, "after")
    assert after["graph"] == base["graph"]
    assert after["view"]["providers"] == base["view"]["providers"]
    job = {key: value for key, value in base["view"]["job"].items() if key != "contribution_snapshot"}
    assert {key: value for key, value in after["view"]["job"].items() if key != "contribution_snapshot"} == job
    documents = [seen["view"]["job"]["contribution_snapshot"]["document"] for seen in (base, after)]
    inventory = [[row["id"] for row in document["providers"]] for document in documents]
    assert sorted(inventory[1]) == sorted([*inventory[0], NKD_ID])
    assert ({k: v for k, v in documents[0].items() if k != "providers"}
            == {k: v for k, v in documents[1].items() if k != "providers"})


@pytest.mark.parametrize("first", TOOLKITS)
def test_toolkit_disable_upgrade_rollback_keep_one_shared_nkd(isolated, first):
    root = packs_root()
    h3_before = pack_digest(H3)
    nkd = install_nkd(isolated)
    nkd_bytes = tree_snapshot(nkd)
    mirror = toolkit_mirror(isolated)
    install_toolkits(mirror, TOOLKITS)
    v1_points = installed_points().read_bytes()

    # A hard dependency cannot be removed while a consumer remains.
    before = tree_snapshot(root)
    with pytest.raises(PackInstallError) as held:
        remove(mirror, [NKD])
    assert held.value.code == "missing_dep"
    assert tree_snapshot(root) == before

    # Compatible upgrade of the points toolkit, then rollback; NKD and H3 untouched.
    data = json.loads((mirror.work / "packs" / POINTS / "points/rise-and-settle.json").read_text())
    data["points"][2] = [0.4, 0.7, True]
    (mirror.work / "packs" / POINTS / "points/rise-and-settle.json").write_text(json.dumps(data))
    manifest = mirror.work / "packs" / POINTS / "pack.yaml"
    manifest.write_text(manifest.read_text().replace("version: 0.1.0", "version: 0.2.0"))
    mirror.publish()
    upgraded = install_toolkits(mirror, [POINTS], intent="update")
    assert upgraded.changed_ids == (POINTS,)
    assert json.loads(installed_points().read_text())["points"][2] == [0.4, 0.7, True]
    assert tree_snapshot(nkd) == nkd_bytes
    rolled = rollback_group(packs_root=root, pack_ids=(POINTS,), refresh=accepted_refresh,
                            python_packages={"vibecomfy": version("vibecomfy")})
    assert rolled.changed_ids == (POINTS,)
    assert installed_points().read_bytes() == v1_points
    assert tree_snapshot(nkd) == nkd_bytes

    # Disable (removal tombstone) either toolkit: the shared NKD is retained.
    second, = set(TOOLKITS) - {first}
    remove(mirror, [first])
    group = read_group(root)
    assert set(group.paths) == {NKD, second} and group.removals == (first,)
    assert tree_snapshot(nkd) == nkd_bytes
    assert (RECIPE in {row[0] for row in installed()}) == (first == POINTS)
    # Explicit re-add clears the tombstone without touching NKD.
    install_toolkits(mirror, [first], revision=mirror.commit,
                     expected_digests={first: pack_digest(mirror.work / "packs" / first)})
    assert set(read_group(root).paths) == {NKD, *TOOLKITS} and read_group(root).removals == ()
    remove(mirror, TOOLKITS)
    assert set(read_group(root).paths) == {NKD}
    assert tree_snapshot(nkd) == nkd_bytes
    assert pack_digest(H3) == h3_before


def _nkd_sidecar(**changes):
    data = yaml.safe_load((NKD_FIXTURE / "extensions/h3_av.provider/nkd.yaml").read_text())
    data.update(summary="Toolkit fixture", example="Use the toolkit.", nodes=[], actions=[],
                templates=["docs/SKILL.md"], skill_section="docs/SKILL.md#curve-recipe-toolkit")
    data.update(changes)
    return data


REFUSALS = {
    # defect: (contribution folder, sidecar changes, manifest dependencies, code, message)
    "invalid_api": ("h3_av.provider", {"api": 2}, None, "invalid_extension", "api 2"),
    "missing_owner_point": (NKD + ".presets", {}, None, "invalid_extension",
                            "unknown point 'h3_nkd_steering.presets'"),
    "missing_owner_dependency": ("h3_av.provider", {}, [NKD], "invalid_extension",
                                 "without a direct dependency on h3_av"),
    "missing_node_pin": ("h3_av.provider", {"nodes": [{
        "repository": "https://github.com/Nekodificador/ComfyUI-NKD-Basic-Tools.git",
        "commit": "main", "classes": ["NKDEventCurveAudio"]}]}, None, "invalid_extension",
        "nodes.0.commit"),
    "stale_pin": (None, None, None, "pin_mismatch", "expected digest"),
    "untrusted_pin": (None, None, None, "unreachable_revision", "declared source"),
    "duplicate_child_package": (None, None, None, "pin_mismatch", "conflicting source PIN"),
}


@pytest.mark.parametrize("defect", sorted(REFUSALS))
def test_refused_toolkit_change_leaves_admitted_state_unchanged(isolated, defect):
    folder, changes, dependencies, code, message = REFUSALS[defect]
    root = packs_root()
    install_nkd(isolated)
    mirror = toolkit_mirror(isolated)
    install_toolkits(mirror, TOOLKITS)
    before, group = tree_snapshot(root), read_group(root)
    pack = mirror.work / "packs" / RECIPES
    ids, options = [RECIPES], {}
    if folder is not None:
        sidecar = pack / "extensions" / folder / "curve.yaml"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(yaml.safe_dump(_nkd_sidecar(**changes)))
        if dependencies is not None:
            raw = yaml.safe_load((pack / "pack.yaml").read_text())
            raw["dependencies"]["packs"] = dependencies
            (pack / "pack.yaml").write_text(yaml.safe_dump(raw))
    elif defect == "duplicate_child_package":
        # The toolkit source also carries the identical NKD bytes; the shared
        # child is not re-installed or duplicated from a second source.
        shutil.copytree(NKD_FIXTURE, mirror.work / "packs" / NKD)
        ids = [NKD, *TOOLKITS]
    else:
        recipe = pack / "docs/recipes/curve-guided-continuation.json"
        recipe.write_text(recipe.read_text().replace("this recipe installs nothing", "it installs nothing"))
    mirror.publish()
    if defect == "stale_pin":
        options["expected_digests"] = {RECIPES: pack_digest(FIXTURES / RECIPES)}
    elif defect == "untrusted_pin":
        options["revision"] = "f" * 40
    called = []
    with pytest.raises(PackInstallError) as refused:
        install_toolkits(mirror, ids, intent="update",
                         consent=lambda preview: called.append("consent") or True,
                         refresh=lambda **kwargs: called.append("refresh"), **options)
    assert refused.value.code == code, str(refused.value)
    assert message in str(refused.value)
    assert called == []
    after = read_group(root)
    assert tree_snapshot(root) == before
    assert (after.transaction_id, after.revision, after.removals) == (
        group.transaction_id, group.revision, group.removals)


def test_unshipped_provider_refuses_before_claim_without_mutation(isolated, monkeypatch):
    root = packs_root()
    install_nkd(isolated)
    install_toolkits(toolkit_mirror(isolated), TOOLKITS)
    before = tree_snapshot(root)
    _, _, inputs = admitted_registry(monkeypatch)
    # Neither toolkit ships an H3 provider; selecting one is refused at the
    # controller's one admission before any Runtime claim.
    for unshipped in (RECIPES + ".curve", POINTS + ".points"):
        with pytest.raises(ValueError, match=rf"{unshipped}.*provider is absent"):
            _prepare(isolated, replace(inputs, selected=(unshipped,)), unshipped)
    native = _prepare(isolated, type(inputs)(), "native")["job"]["contribution_snapshot"]["document"]
    present = _prepare(isolated, inputs, "present")["job"]["contribution_snapshot"]["document"]
    for key in ("capabilities", "selected", "requirements", "node_requirements", "cost", "footprints"):
        assert present[key] == native[key]
    assert tree_snapshot(root) == before
