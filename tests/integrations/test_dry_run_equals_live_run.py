"""Dry preparation and real local/attached execution agree on graph, bindings and alignment.

Every default and h3 runs against a CPU ComfyUI stand-in; it does not perform inference.
The local child records engine events while preserving the execution path.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest
from PIL import Image
from tests.core.generation.test_engine_custody import session  # noqa: F401

from astrid.core.generation import entries as workflow_entries
from astrid.sdk import generation as facade_module
from tests.integrations.test_runpod_host_endpoint_r5 import tuple_sources  # noqa: F401  (fixture)
from tests.integrations._pinned_source import (  # noqa: F401
    owned_cpu_peer as _pinned_owned_cpu_peer,
    pinned_comfy_source, pinned_managed_install,
)
from tests.integrations.test_runpod_slot_path_cpu import (  # noqa: F401  (pinned_h3_managed_install fixture)
    H3_REQUEST, PROMPTS, SLOTS, SLOT_DEFAULTS, _drive, pinned_h3_managed_install,
)

pytestmark = pytest.mark.integration

CELLS = [pytest.param(cell, target, None, id=f"{'/'.join(cell)}-{target}")
         for target in ("attached", "local-managed") for cell in [*SLOTS, ("video", "h3")]]
CELLS.append(pytest.param(("image", "t2i"), "local-managed", "z-image", id="image/z-image-alternate-local-managed"))
H3_CLASSES = Path(__file__).resolve().parents[1] / "fixtures" / "h3_cpu" / "object_info_h3_runpod_graph_closure.json"



def _graph(workflow, *, run_inputs=None) -> str:
    # Compile the built workflow independently of the submitted prompt. This resolves native
    # links/widgets into the API shape without consulting the eventual submission.
    return json.dumps({"api": workflow.compile("api", run_inputs=run_inputs),
                       "outputs": [str(output.node_id) for output in workflow.outputs]}, sort_keys=True)


def _text(value) -> str:
    return json.dumps(value, sort_keys=True)


def _output_reachable(graph):
    api = graph["api"]
    pending = list(graph["outputs"])
    assert pending, "built graph declares no output nodes"
    reachable = set()
    while pending:
        node_id = pending.pop()
        if node_id in reachable:
            continue
        assert node_id in api, f"output ancestry references absent built node {node_id}"
        reachable.add(node_id)
        for value in api[node_id]["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], int):
                assert value[0] in api, f"broken built link {value}"
                pending.append(value[0])
    return {node_id: api[node_id] for node_id in reachable}


def _spy_child_align(monkeypatch, path):
    """Observe the real action child across its process boundary, without replacing the engine."""
    from astrid.core.execution import generic_host
    bootstrap = f'''import json, runpy, sys
from pathlib import Path
with Path({str(path)!r}).open("a") as sink:
    sink.write(json.dumps({{"event": "bootstrap"}}) + "\\n")
from astrid.core.generation import entries
from astrid.packs.vibecomfy import local_server_engine
original_approve = local_server_engine._approve_live
def approve(bundle, bindings, provider):
    with Path({str(path)!r}).open("a") as sink:
        sink.write(json.dumps({{"event": "runtime_bindings", "bindings": bindings}}) + "\\n")
    return original_approve(bundle, bindings, provider)
local_server_engine._approve_live = approve
original_local_bundle = local_server_engine.local_server_bundle
def local_bundle(*args, **kwargs):
    identity = kwargs.get("output_identity")
    if identity is not None:
        with Path({str(path)!r}).open("a") as sink:
            sink.write(json.dumps({{"event": "output_namespace", "identity": identity}}) + "\\n")
    return original_local_bundle(*args, **kwargs)
local_server_engine.local_server_bundle = local_bundle
original_table = entries.engine_table
def table():
    engines = original_table()
    for engine in engines.values():
        cls = type(engine)
        if getattr(cls, "_dry_live_spy", False):
            continue
        align = cls.align
        def spy(self, manifest, mode, _align=align, **kwargs):
            with Path({str(path)!r}).open("a") as sink:
                sink.write(json.dumps({{"event": "align", "manifest": manifest}}, sort_keys=True) + "\\n")
            return _align(self, manifest, mode, **kwargs)
        cls.align = spy
        requirements = cls.requirements
        def spy_requirements(self, entry, inputs, _requirements=requirements):
            manifest = _requirements(self, entry, inputs)
            with Path({str(path)!r}).open("a") as sink:
                sink.write(json.dumps({{"event": "requirements", "manifest": manifest,
                                       "bundle": entry.get("bundle")}}, sort_keys=True) + "\\n")
            return manifest
        cls.requirements = spy_requirements
        cls._dry_live_spy = True
    return engines
entries.engine_table = table
sys.argv = ["astrid.core.execution.generic_host_worker", *sys.argv[1:]]
runpy.run_module("astrid.core.execution.generic_host_worker", run_name="__main__")
'''
    def observe_launch(original):
        def launch(argv, *args, **kwargs):
            env = kwargs.get("env") or {}
            if env.get("ASTRID_GENERATION_ENTRY"):
                if "astrid.packs.vibecomfy.actions.run.run" in argv:
                    index = argv.index("-m")
                    module = argv[index + 1]
                    direct_bootstrap = bootstrap.replace(
                        'sys.argv = ["astrid.core.execution.generic_host_worker", *sys.argv[1:]]',
                        f'sys.argv = [{module!r}, *sys.argv[1:]]').replace(
                        'runpy.run_module("astrid.core.execution.generic_host_worker", run_name="__main__")',
                        f'runpy.run_module({module!r}, run_name="__main__")')
                    argv = [*argv[:index], "-c", direct_bootstrap, *argv[index + 2:]]
                elif "astrid.core.execution.generic_host_worker" in argv:
                    index = argv.index("-m")
                    assert argv[index + 1] == "astrid.core.execution.generic_host_worker"
                    argv = [*argv[:index], "-c", bootstrap, *argv[index + 2:]]
                elif "-c" in argv:
                    index = argv.index("-c") + 1
                    marker = "runpy.run_module('astrid.core.execution.generic_host_worker',run_name='__main__')"
                    assert marker in argv[index], "unrecognized generation worker startup"
                    argv = list(argv)
                    argv[index] = argv[index].replace(marker, f"exec({bootstrap!r})")
            return original(argv, *args, **kwargs)
        return launch
    # Observe before process custody wraps the worker in its private tree launcher.
    for name in ("spawn_task_scope", "popen_owned_group"):
        monkeypatch.setattr(generic_host, name, observe_launch(getattr(generic_host, name)))


def _spy_host_align(monkeypatch):
    """Record the host's real alignment and the selected workflow it derives from."""
    events = []
    # cause be0027945; ruling: machines 11:35 Sat
    cls = type(workflow_entries.engine_table()["comfyui"])
    align, requirements = cls.align, cls.workflow_requirements

    def observe_requirements(self, workflows):
        events.append(("workflow", _graph(workflows[0])))
        return requirements(self, workflows)

    def observe_align(self, manifest, mode, **kwargs):
        events.append(("align", dict(manifest), mode, kwargs.get("workflow")))
        return align(self, manifest, mode, **kwargs)

    monkeypatch.setattr(cls, "workflow_requirements", observe_requirements)
    monkeypatch.setattr(cls, "align", observe_align)
    return events



class Recorder:
    """Spies the seams a run builds its graph through; each run writes its rows into the current sink."""

    def __init__(self, monkeypatch):
        self.sink: list[tuple[str, str]] = []
        prepare = workflow_entries.prepare
        build_entry = workflow_entries.build_entry
        catalog = facade_module._prepare_catalog_target_workflow

        def spy_prepare(*args, **kwargs):
            workflow, plan, assets = prepare(*args, **kwargs)
            self.sink.append(("graph", _graph(workflow), _text(plan.get("bindings", {})), workflow.clone()))
            return workflow, plan, assets

        def spy_build_entry(entry, inputs, job_dir, **kwargs):
            built = build_entry(entry, inputs, job_dir, **kwargs)
            if built is not None:
                self.sink.append(("graph", _graph(built["workflow"]), _text(dict(built["bindings"])), built["workflow"].clone()))
            return built

        def spy_catalog(*args, **kwargs):
            workflow, plan, schema, assets = catalog(*args, **kwargs)
            self.sink.append(("graph", _graph(workflow), _text(dict(plan.get("bindings", {}))), workflow.clone()))
            return workflow, plan, schema, assets

        monkeypatch.setattr(workflow_entries, "prepare", spy_prepare)
        monkeypatch.setattr(workflow_entries, "build_entry", spy_build_entry)
        monkeypatch.setattr(facade_module, "_prepare_catalog_target_workflow", spy_catalog)

    def take(self) -> list[tuple[str, str]]:
        rows, self.sink = self.sink, []
        return rows


def _built(rows: list[tuple[str, str]]) -> tuple[str, str]:
    """The graph and bindings a run settled on: its last built workflow."""
    assert rows, "the run built no graph"
    _, graph, bindings, workflow = rows[-1]
    return graph, bindings, workflow


@pytest.mark.parametrize("cell,target_kind,selected_entry", CELLS)
# Slow on purpose: video/h3 cells measured up to ~550 s on hosted Lanes (6e1c34e2 neighbours: 258-549 s between results); the suite default is 120 s.
@pytest.mark.timeout(900)
def test_dry_run_equals_live_run(cell, target_kind, selected_entry, tmp_path, monkeypatch, real_runtime, tuple_sources, request):
    modality, mode = cell
    h3 = cell == ("video", "h3")
    h3_classes, h3_assets = (), None
    h3_source = h3_request_path = source_digest = None
    h3_imported = False
    selected_workflow = None
    if h3:
        source = tmp_path / "source.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=blue:s=1024x576:r=24", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-frames:v", "57", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(source)], check=True, timeout=120)
        # The request's handle must name the actual generated bytes. run() imports the source
        # into the _drive project under this digest before the facade resolves the handle.
        source_digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
        h3_source = source
        h3_request = json.loads(H3_REQUEST.read_text())
        h3_request["media"][0]["asset"]["id"] = source_digest
        h3_request_path = tmp_path / H3_REQUEST.name
        h3_request_path.write_text(json.dumps(h3_request))
        h3_assets = tmp_path / "assets.json"
        h3_assets.write_text(json.dumps({source_digest: str(source), "source": str(source)}))
        built = workflow_entries.build_entry(workflow_entries.find_entry("h3"),
            {"request": str(h3_request_path), "asset_map": json.loads(h3_assets.read_text())}, tmp_path / "classes-job")
        selected_workflow = built["workflow"]
        h3_classes = set(json.loads(H3_CLASSES.read_text())) | {
            node.class_type for node in selected_workflow.runtime_nodes().values()}
    elif cell == ("audio", "transcribe"):
        # The transcription contribution is absent from the packaged slot lookup, so the
        # stand-in target must be told the workflow's own classes (as the seam test does).
        transcribe_workflow = workflow_entries._load_entry_workflow(
            workflow_entries.find_entry(SLOT_DEFAULTS[cell][0]))
        h3_classes = {node.class_type for node in transcribe_workflow.runtime_nodes().values()}
    recorder = Recorder(monkeypatch)
    align_log = tmp_path / "actual-align.jsonl"
    _spy_child_align(monkeypatch, align_log)
    host_events = _spy_host_align(monkeypatch) if target_kind == "local-managed" else []
    pinned_install = None
    if target_kind == "local-managed":
        # H3 needs the canonical custom-node sources (include_custom_sources=True).
        pinned_install = request.getfixturevalue(
            "pinned_h3_managed_install" if h3 else "pinned_managed_install")
    if target_kind == "local-managed":
        # Use the verified ComfyUI source pin and real owned supervisor. The
        # local HTTP peer validates against the slot's packaged node schemas.
        from tests.integrations import test_runpod_slot_path_cpu as matrix
        from astrid.core.generation.engine_local_server import ensure_local_engine_server
        from vibecomfy.model_assets import _referenced_model_values
        if selected_workflow is None:
            from astrid.core.model_catalog.registry import ModelRegistry
            identifier = selected_entry or SLOT_DEFAULTS[cell][0]
            try:
                template = ModelRegistry.load_default().get(identifier).modes[mode].backends['local'].template
            except KeyError:
                template = identifier
            selected_workflow = workflow_entries._load_entry_workflow(workflow_entries.find_entry(template))
        declared_files = [value for ref in _referenced_model_values(selected_workflow)
                          for value in (ref['value'], ref['subdir'] + '/' + ref['value'])]
        if cell == ("audio", "transcribe"):
            # A trusted deferred preparation cannot witness the shipped VibeComfySaveTranscript
            # node unless a previous alignment linked it. Link the verified checkout's shipped
            # nodes into the pinned install, exactly as managed alignment does.
            from vibecomfy.commands.runpod_setup import link_vibecomfy_custom_node
            recipe, root = pinned_install[2], pinned_install[3]
            checkout = root / next(s.relative_path for s in recipe.sources if s.name == "vibecomfy")
            comfy = root / next(s.relative_path for s in recipe.sources if s.name == "comfyui")
            link_vibecomfy_custom_node(custom_nodes=comfy / "custom_nodes", package_root=checkout)

        @contextmanager
        def managed_engine(provider, folder, patch):
            extra_files = [*declared_files, *([r"vae/FLUX1\ae.safetensors"] if selected_entry == "z-image" else [])]
            with _pinned_owned_cpu_peer(provider, pinned_install, patch, extra_files=extra_files) as records:
                patch.setenv("HOME", str(folder / "home"))
                ensure_local_engine_server("comfyui")
                yield records
        monkeypatch.setattr(matrix, "_managed_local_engine", managed_engine)
    runs = {}
    replay_seed = None

    def run(facade, controls, tmp, **extra):
        nonlocal h3_imported
        if h3:
            if not h3_imported:
                imported = controls["client"].media.import_file(
                    project=controls["project"], path=h3_source)
                assert imported.ok, imported
                assert imported.data["object_id"] == source_digest, imported.data
                h3_imported = True
            return facade.video(entry="h3", request=str(h3_request_path), asset_map=str(h3_assets), **controls, **extra)
        inputs = dict(PROMPTS.get(cell, {}))
        if cell == ("audio", "transcribe"):
            # The transcription entry requires an audio_ref file; there is no prompt input.
            audio = tmp / "source.wav"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=1", str(audio)], check=True, timeout=60)
            inputs["audio_ref"] = str(audio)
        if selected_entry is not None:
            inputs["entry"] = selected_entry
        if cell == ("audio", "sfx"):
            from tests.integrations.test_runpod_slot_path_cpu import _video_source
            inputs["video_ref"] = str(_video_source(tmp / "source.mp4", "256x144"))
        if replay_seed is not None:
            inputs["seed"] = replay_seed  # reproduce the concrete seed shown by the dry preparation
        if modality == "image" and mode == "edit":
            source = tmp / "source.png"
            Image.new("RGB", (64, 64), (200, 30, 30)).save(source)
            inputs["image"] = str(source)
        method = {"image": facade.image, "audio": facade.audio}.get(modality, facade.video)
        return method(mode=mode, **controls, **inputs, **extra)

    def call(facade, controls, tmp):
        nonlocal replay_seed
        if target_kind == "local-managed" or cell in {("audio", "tts"), ("audio", "sfx"), ("audio", "transcribe")}:
            # The stand-in advertises these models but holds no real weights.
            controls = {**controls, "align": "trust"}
        recorder.take()
        dry = run(facade, controls, tmp, dry_run=True)
        runs["dry"] = (dry, recorder.take())
        if not h3:
            replay_seed = dry["entry"]["bindings"].get("seed")
        live = run(facade, controls, tmp)
        runs["live"] = (live, recorder.take())
        return live

    with _drive(cell, tmp_path, monkeypatch, real_runtime, tuple_sources, extra_classes=h3_classes, call=call,
                machine_identity=h3, target_kind=target_kind, h3_output=h3,
                trusted_inventory=cell in {("audio", "tts"), ("audio", "sfx"), ("audio", "transcribe")}) as (client, project_id, provider, result):
        assert result.ok, json.dumps(result.to_dict(), default=str)[:2000]
        (dry, dry_rows), (live, live_rows) = runs["dry"], runs["live"]
        assert isinstance(dry, dict) and dry["status"] == "ready", dry
        dry_graph, dry_bindings, dry_workflow = _built(dry_rows)
        live_graph, live_bindings, live_workflow = _built(live_rows)
        # 1. The built graph is real, and a prompt cell binds its prompt.
        built = json.loads(live_graph)
        assert built["api"], "the built graph is empty"
        assert json.loads(dry_graph) == built, "built graph differs between dry and live"
        assert json.loads(dry_bindings) == json.loads(live_bindings), "bindings differ between dry and live"
        assert json.loads(dry_bindings) == dry["entry"]["bindings"], "dry result's bindings differ from its build"
        if not h3:
            assert json.loads(live_bindings), "a prompt cell bound no values"
        # The local child records the exact argument passed to real engine.align.
        assert align_log.is_file(), "the real child recorded no engine events"
        events = [json.loads(line) for line in align_log.read_text().splitlines()]
        if target_kind == "local-managed":
            actual = [event for event in host_events if event[0] == "align"]
            assert len(actual) == 1, actual
            assert actual[0][1] == dry["entry"]["requirements"], "dry and actual align manifests differ"
            assert actual[0][3] is not None, "host did not align the selected workflow"
            host_workflows = [event[1] for event in host_events if event[0] == "workflow"]
            assert host_workflows and all(graph == live_graph for graph in host_workflows)
        elif h3:
            # Attached defaults to trust, so it does not align. Still prove that the real child
            # reads the emitted built graph rather than h3's static bundle or rebuilding h3.
            actual = [event for event in events if event["event"] == "requirements"]
            assert len(actual) == 1, actual
            # cause 8b4618389; ruling: machines 11:35 Sat
            expected = workflow_entries.engine_table()["comfyui"].workflow_requirements([dry_workflow])
            assert actual[0]["manifest"] == expected
            assert Path(actual[0]["bundle"]) != workflow_entries.bundle_path(workflow_entries.find_entry("h3"))

        if target_kind == "local-managed":
            records = pinned_install[3] / "peer-records" / "prompts"
            provider.comfy.prompts = [json.loads(line) for line in records.read_text().splitlines()]
        submitted = provider.comfy.prompts[-1]["prompt"]
        assert submitted, "the live run submitted an empty graph"
        if selected_entry == "z-image":
            menu = provider.comfy.info["VAELoader"]["input"]["required"]["vae_name"][0]
            assert r"FLUX1\ae.safetensors" in menu and "ae.safetensors" in menu
            assert [node["inputs"]["vae_name"] for node in submitted.values()
                    if node["class_type"] == "VAELoader"] == ["ae.safetensors"]
        namespaces = [event["identity"] for event in events if event["event"] == "output_namespace"]
        assert len(namespaces) == 1, namespaces
        from astrid.packs.vibecomfy.local_server_engine import run_scoped_overrides
        scoped = run_scoped_overrides(live_workflow, namespaces[0])
        # Uploads bind declared media inputs to the exact names returned by ComfyUI. Every
        # non-media value must remain the prepared value, including prompt and resolved seed.
        runtime = [event["bindings"] for event in events if event["event"] == "runtime_bindings"]
        assert len(runtime) == 1, runtime
        media = {name: value for name, value in runtime[0].items() if str(
            getattr(scoped.inputs[name], "media_semantics", "") or "").lower() in {"image", "mask", "audio", "video"}}
        for name, value in runtime[0].items():
            if name not in media:
                assert json.loads(live_bindings).get(name, scoped.inputs[name].value) == value, name
        # The production approval compiles with these exact witnessed bindings.
        # Replaying them also applies the already-verified non-media values to
        # workflows with aliases/defaults, such as H3's duration input.
        compiled = json.loads(_graph(scoped, run_inputs=runtime[0]))
        expected = compiled["api"]
        if submitted != expected:
            (tmp_path / "graph-difference.json").write_text(json.dumps({
                node: {"submitted": submitted.get(node), "expected": expected.get(node)}
                for node in submitted.keys() | expected.keys()
                if submitted.get(node) != expected.get(node)
            }, indent=2, sort_keys=True))
        assert submitted == expected, (
            "submitted graph differs in nodes, inputs, links or values; "
            f"outputs={[(out.node_id, scoped.nodes[out.node_id].inputs, scoped.nodes[out.node_id].widgets) for out in scoped.outputs]!r}; "
            f"variant={scoped.default_variant!r} overrides={scoped.variants!r}"
        )
        # ComfyUI can execute output nodes beyond the workflow's artifact
        # declarations (H3's finalizer is one). Include every output root
        # advertised by the actual target as well as the declared outputs.
        info = provider.comfy.info
        roots = set(compiled["outputs"]) | {
            node_id for node_id, node in expected.items()
            if info.get(node["class_type"], {}).get("output_node")
        }
        assert roots
        assert _output_reachable({"api": submitted, "outputs": sorted(roots)}) == _output_reachable(
            {"api": expected, "outputs": sorted(roots)})
