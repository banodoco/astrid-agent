"""CR-6 source installation and real Runtime fixture; no registration substitutes.

This is proof scaffolding, outside the example pack. The browser test starts it
with ``serve WORK`` and reads one JSON connection record, then sends ``stop``.
``probe WORK`` proves ordinary discovery and the renderer without a Runtime.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PACK = Path(__file__).with_name("hello_renderer")
ELEMENT_ID = "hello-square"
CLIP_ID = "hello-square-1"
WIDTH, HEIGHT, FPS, FRAMES = 160, 90, 12, 24


def stage_source(work: Path) -> Path:
    """Install the pack in a disposable source tree, exactly as the guide says."""
    source = work / "agent"
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
        ".git", ".venv", "node_modules", "__pycache__", "*.pyc", ".pytest_cache",
        ".mypy_cache", ".ruff_cache", "dist", "out", "runs", "test-results",
    ))
    shutil.copytree(PACK, source / "astrid/packs/hello_renderer")
    modules = ROOT / "remotion/node_modules"
    if modules.is_dir():
        # Materialise the dependency tree inside the disposable project: render
        # admission refuses a package that resolves outside its project (RS1.3b),
        # so the installed tree must be copied in, not symlinked out.
        shutil.copytree(modules, source / "remotion/node_modules")
    return source


def environment(source: Path, work: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("ASTRID_PACKS_PATH", "ASTRID_SELECTED_PACK_MAP", "ASTRID_VERIFIED_PACK_RELOCATIONS"):
        env.pop(key, None)
    # Render admission requires the provisioned timeline schema to be the
    # selected checkout's own pinned contract, so it is computed from the
    # staged source root rather than inherited from the proof runner.
    schema = source.resolve() / "astrid/core/timeline/schema/timeline-config.schema.json"
    env.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1",
               ASTRID_RUNTIME_DATA_ROOT=str(work / "data"),
               ASTRID_REMOTION_PROJECT_DIR=str(source / "remotion"),
               ASTRID_TIMELINE_SCHEMA_PYTHONPATH=str(schema),
               # The disposable source tree carries no ``.git``, so the host
               # launcher would otherwise infer the installed profile and run
               # the installed registry validation; this is a source checkout.
               ASTRID_HOST_EXECUTION_PROFILE="source")
    return env


def discovered() -> dict:
    from astrid.core.element.catalog import list_element_descriptors
    from astrid.core.pack.discovery import discover_pack_metadata

    owner = next(item for item in discover_pack_metadata() if item.id == "hello_renderer")
    assert owner.source_kind == "source", owner.source_kind
    assert owner.pack_dir.resolve() == ROOT / "astrid/packs/hello_renderer"
    descriptor, = list_element_descriptors(pack_id="hello_renderer")
    assert descriptor["id"] == ELEMENT_ID
    assert descriptor["runtime"] == {"adapter": "hello_renderer.square"}
    assert descriptor["renderability"] == {
        "preview": "rendered", "browserExport": "blocked", "workerExport": "supported",
    }
    return descriptor


def element_clip(descriptor: dict) -> dict:
    return {"id": CLIP_ID, "track": "square", "at": 0, "hold": FRAMES / FPS,
            "clipType": ELEMENT_ID, "params": {"color": "#f0d214"},
            "elementRef": {key: descriptor[key] for key in ("id", "kind", "packId", "revision")}}


def canvas() -> dict:
    return {"output": {"resolution": f"{WIDTH}x{HEIGHT}", "fps": FPS, "file": "example.mp4"},
            "theme_overrides": {"visual": {"canvas": {"width": WIDTH, "height": HEIGHT, "fps": FPS},
                                            "color": {"bg": "#186cb2"}}}}


def probe(work: Path) -> dict:
    """Actual renderer lookup, admission, child, intermediate and alpha decode."""
    from astrid.core.rendering.contracts import RenderRequest
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    descriptor = discovered()
    timeline = {**canvas(), "tracks": [{"id": "square", "kind": "visual"}],
                "clips": [element_clip(descriptor)]}
    timeline_path, assets_path = work / "timeline.json", work / "assets.json"
    timeline_path.write_text(json.dumps(timeline))
    assets_path.write_text(json.dumps({"assets": {}}))
    request = RenderRequest(schema_version=1, timeline_path=str(timeline_path),
                            assets_registry_path=str(assets_path), output_name="example.mp4")
    transformed, windows = elements.resolve_element_clips(
        request, workspace=work / "render", timeline_data=timeline,
        assets={"assets": {}}, config={},
    )
    assert len(windows) == 1, windows
    assets = json.loads(Path(transformed.assets_registry_path).read_text())
    rendered = next(Path(item["file"]) for item in assets["assets"].values()
                    if isinstance(item, dict) and item.get("file", "").endswith(".mov"))
    data = subprocess.run(["ffmpeg", "-v", "error", "-i", str(rendered), "-f", "rawvideo",
                           "-pix_fmt", "rgba", "-threads", "1", "-"],
                          check=True, capture_output=True).stdout
    stride = WIDTH * HEIGHT * 4
    assert len(data) == FRAMES * stride, len(data)
    first, last = data[:stride], data[-stride:]
    def pixel(frame, x, y):
        offset = (y * WIDTH + x) * 4
        return tuple(frame[offset:offset + 4])
    assert pixel(first, 5, 35)[3] > 250
    assert pixel(first, 150, 35)[3] < 5
    assert pixel(last, 5, 35)[3] < 5
    assert pixel(last, 150, 35)[3] > 250
    assert first != last
    return {"source_kind": "source", "descriptor": descriptor, "frames": FRAMES,
            "transparent": True, "moving": True}


def ok(result):
    assert result.ok, result.as_dict()
    return result.data


def world_package(client, project: str) -> dict:
    """A genuine managed, self-contained Three.js world, not a fake object ID."""
    script = """
import * as THREE from 'three';
let renderer, scene, camera, cube;
window.astridScene = {
  initialize() {
    renderer = new THREE.WebGLRenderer({preserveDrawingBuffer:true});
    document.body.appendChild(renderer.domElement);
    scene = new THREE.Scene(); scene.background = new THREE.Color(0x186cb2);
    camera = new THREE.PerspectiveCamera(60, 16/9, .1, 100); camera.position.z = 5;
    cube = new THREE.Mesh(new THREE.BoxGeometry(), new THREE.MeshBasicMaterial({color:0x00ff00}));
    scene.add(cube);
  },
  render({sourceTime,width,height}) {
    renderer.setSize(width,height); camera.aspect=width/height; camera.updateProjectionMatrix();
    cube.rotation.y=sourceTime; renderer.render(scene,camera); renderer.getContext().finish();
  },
  dispose() { renderer?.dispose(); }
};
"""
    bundled = subprocess.run([str(ROOT / "remotion/node_modules/.bin/esbuild"),
                              "--bundle", "--format=iife", "--minify"],
                             input=script, text=True, capture_output=True, check=True,
                             cwd=ROOT / "remotion").stdout
    html = "<html><head><style>body{margin:0}</style></head><body><script>" + bundled + "</script></body></html>"
    entry_bytes = html.encode()
    entry = ok(client.media.import_bytes(project=project, data=entry_bytes,
                                         filename="scene.html", media_type="text/html"))
    body = {"manifest": {"formatVersion": 1, "entry": "scene.html",
                         "duration": FRAMES / FPS, "authoredFps": FPS},
            "entry": {"object_id": entry["object_id"],
                      "digest": "sha256:" + hashlib.sha256(entry_bytes).hexdigest(),
                      "media_type": "text/html", "size": len(entry_bytes), "filename": "scene.html"},
            "assets": []}
    encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    stored = ok(client.media.import_bytes(
        project=project, data=encoded.encode(), filename="scene.json", media_type="application/json"))
    revision = "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()
    return {"revision": revision, "source": {"objectId": stored["object_id"], "revision": revision},
            "packageBody": encoded, "html": html}


def save_film(client, descriptor: dict) -> tuple[str, str, dict]:
    from astrid.sdk.timeline._clip_commands import capture_clip_add
    from astrid.sdk.timeline.capture import capture_track_create
    from astrid.sdk.timeline.commands import execute

    created = ok(client.projects.create(slug="cr6-example", name="Renderer example"))
    project = created["project_id"]
    ok(client.timelines.create_empty(project=project, timeline_id="film", config=canvas(), fps=FPS))
    package = world_package(client, project)
    opened = ok(client.timelines.open_bundle(project, "film"))
    bundle = opened["bundle"]
    commands = []
    for track in ("square", "world"):
        command = capture_track_create(bundle, "parent", {"id": track, "kind": "visual", "label": track})
        commands.append(command)
        bundle = execute(bundle, [command]).bundle
    clips = [element_clip(descriptor),
             {"id": "world-1", "track": "world", "clipType": "haus.astrid.liveScene",
              "at": 0, "hold": FRAMES / FPS, "app": {"liveScene": package}}]
    for row in clips:
        command = capture_clip_add(bundle, "parent", row)
        commands.append(command)
        bundle = execute(bundle, [command]).bundle
    head = ok(client.timelines.history(project, "film", limit=100))["head"]
    saved = ok(client.timelines.commit(project, "film", {
        "api_version": 1, "project_id": project, "timeline_id": "film",
        "base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"],
        "commands": commands,
    }, idempotency_key="cr6-place-example-and-world"))
    revision = saved["accepted_revision_id"]
    reopened = ok(client.timelines.open_bundle(project, "film", revision_id=revision))["bundle"]
    assert reopened["parent"]["clips"] == clips
    assert reopened["parent"]["config"]["clips"] == clips
    config = copy.deepcopy(reopened["parent"]["config"])
    config["registry"] = reopened["parent"]["registry"]
    config.setdefault("app", {})["canonicalComposition"] = {
        "projectId": project, "parentDocumentId": "film", "headRevisionId": revision,
    }
    return project, revision, config


def browser_credential(daemon, work: Path) -> Path:
    """Provision the normal scoped product identity, kept on the proxy server."""
    token = secrets.token_urlsafe(24)
    actor = "cr6-browser"
    request = urllib.request.Request(daemon.endpoint + "/v1/credentials", method="POST",
        data=json.dumps({"actor_id": actor, "credential": token, "scope": "astrid"}).encode(),
        headers={"Authorization": "Bearer " + daemon.token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 201
    target = work / "browser-credential.json"
    with open(target, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        json.dump({"version": 1, "scope": "astrid", "actor_id": actor, "token": token}, stream)
    return target


def verify_film(client, exported, work: Path) -> dict:
    """Read the managed film and observe both the Python element and the world."""
    rows = exported.outputs["managed_outputs"]
    video, = [row for row in rows if row["output_port"] == "video"]
    assert video["task_id"] == exported.kernel_task_id
    path = work / "film.mp4"
    path.write_bytes(client.media.read_bytes(video["object_id"]))
    pixels = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo",
        "-pix_fmt", "rgb24", "-threads", "1", "-"], check=True, capture_output=True).stdout
    stride = WIDTH * HEIGHT * 3
    assert len(pixels) == FRAMES * stride, len(pixels)
    def near(frame, x, y, color):
        offset = frame * stride + (y * WIDTH + x) * 3
        actual = tuple(pixels[offset:offset + 3])
        assert all(abs(a - b) < 35 for a, b in zip(actual, color)), (frame, x, y, actual)
    near(0, 5, 35, (240, 210, 20))       # Python square, left at the start.
    near(FRAMES - 1, 150, 35, (240, 210, 20))  # And right at the end.
    near(0, 80, 45, (0, 255, 0))        # The world's actual Three.js cube.
    near(0, 150, 75, (24, 108, 178))     # World visible through element alpha.
    return {"frames": FRAMES, "python_element": True, "world": True,
            "object_id": video["object_id"]}


def serve(work: Path) -> None:
    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.sdk.client import AstridClient
    from tests.helpers.runtime import new_runtime_daemon

    descriptor = discovered()
    subprocess.run([sys.executable, str(ROOT / "scripts/gen_element_catalog.py")],
                   cwd=ROOT, check=True, stdout=sys.stderr)
    (work / "discovery.json").write_text(json.dumps(descriptor, indent=2))
    # The host runs in-process here, so this process is the launch owner and
    # must publish the production Remotion launch proof itself: there is no
    # separate ``--defer-remotion-validation`` host launch to carry it, and a
    # proof runner that only supplies environment variables cannot qualify.
    # Mirror tests/helpers/remotion_validation: one standalone context, an
    # absolute Node, and no loader or interpreter-startup overrides (which the
    # runtime refuses; ``environment()`` above injects PYTHONDONTWRITEBYTECODE).
    from astrid.core.env_vars import ASTRID_NODE_EXECUTABLE
    from astrid.core.rendering.remotion_runtime import prepare_remotion_validation
    from tests.helpers.remotion_validation import _LOADER_INTERPRETER_OVERRIDES

    validation_environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("DYLD_", "LD_"))
        and name not in _LOADER_INTERPRETER_OVERRIDES
        and name != "PYTHONDONTWRITEBYTECODE"
    }
    validation_environment[ASTRID_NODE_EXECUTABLE] = str(
        Path(validation_environment[ASTRID_NODE_EXECUTABLE]).expanduser().resolve(strict=True))
    reference = prepare_remotion_validation(
        artifact_directory=work / "remotion-validation",
        host_environment=validation_environment,
        python_executable=sys.executable,
        launch_id=secrets.token_hex(16),
        contexts={"standalone": dict(validation_environment)},
    )
    os.environ.update(validation_environment)
    os.environ.update(reference)
    daemon = new_runtime_daemon(work / "realm", support_root=work / "support",
                                authoring_profile="astrid").start()
    host = None
    try:
        # The film's clip names ``hello_renderer`` as its renderer owner, so the
        # host must discover that source pack alongside the bundled rendering
        # pack; discovery inventory admits exactly the configured roots.
        host = GenericPackHost(pack_roots=[ROOT / "astrid/packs/rendering",
                                           ROOT / "astrid/packs/hello_renderer"],
            client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
            executor_id="astrid-pack-host", attempt_root=work / "attempts")
        host.discover()
        # This is the production schema/origin/custody gate. Never replace it
        # with a fake inventory, selected map, manual claim or manual settlement.
        host.register(deliberate=True)
        client = AstridClient.open(endpoint=daemon.endpoint, credential=daemon.credential_path,
            realm_id=daemon.service.realm["id"], actor_id="owner", client_name="cr6-example",
            client_version="1", protocol_version="workspace.v1")
        project, revision, config = save_film(client, descriptor)
        credential_file = browser_credential(daemon, work)
        failure: list[BaseException] = []
        stop = threading.Event()
        def claim_loop():
            try:
                while not stop.is_set():
                    host.run(once=True)
                    stop.wait(0.1)
            except BaseException as error:
                failure.append(error)
                stop.set()
        worker = threading.Thread(target=claim_loop, name="cr6-real-host", daemon=True)
        worker.start()
        try:
            exported = client.invoke_result("rendering.render", kind="executor", project=project,
                inputs={"timeline_ref": "film", "output_name": "example.mp4"}, wait=True,
                read_managed_outputs=True, timeout_seconds=180, poll_seconds=0.1)
            assert exported.ok, exported.to_dict()
            if failure:
                raise failure[0]
            (work / "film-export.json").write_text(json.dumps(exported.to_dict(), indent=2, default=str))
            (work / "film-pixels.json").write_text(json.dumps(verify_film(client, exported, work)))
            (work / "saved-timeline.json").write_text(json.dumps(config))
            print(json.dumps({"endpoint": daemon.endpoint, "credentialFile": str(credential_file),
                "project": project, "revision": revision, "clip": CLIP_ID,
                "source": str(ROOT), "config": config, "descriptor": descriptor}), flush=True)
            for line in sys.stdin:
                if json.loads(line).get("command") == "stop":
                    break
                if failure:
                    raise failure[0]
        finally:
            stop.set()
            host.shutdown()
            worker.join(timeout=20)
            assert not worker.is_alive(), "real host did not stop"
    finally:
        if host is not None:
            host.shutdown()
        daemon.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("probe", "serve"))
    parser.add_argument("work", type=Path)
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if not args.staged:
        source = stage_source(work)
        command = [sys.executable, str(source / Path(__file__).relative_to(ROOT)),
                   args.mode, str(work), "--staged"]
        return subprocess.run(command, cwd=source, env=environment(source, work)).returncode
    if args.mode == "probe":
        # Keep dependency diagnostics off the JSON response channel.
        with contextlib.redirect_stdout(sys.stderr):
            result = probe(work)
        print(json.dumps(result), flush=True)
    else:
        serve(work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
