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
        # Reuse the installed dependency tree, not a second version of the code.
        (source / "remotion/node_modules").symlink_to(modules, target_is_directory=True)
    return source


def environment(source: Path, work: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("ASTRID_PACKS_PATH", "ASTRID_SELECTED_PACK_MAP", "ASTRID_VERIFIED_PACK_RELOCATIONS"):
        env.pop(key, None)
    env.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1",
               ASTRID_RUNTIME_DATA_ROOT=str(work / "data"),
               ASTRID_REMOTION_PROJECT_DIR=str(source / "remotion"))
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


def save_film(client, descriptor: dict, *, with_text: bool = False) -> tuple[str, str, dict]:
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
    for track in ("square", "world", "titles") if with_text else ("square", "world"):
        command = capture_track_create(bundle, "parent", {"id": track, "kind": "visual", "label": track})
        commands.append(command)
        bundle = execute(bundle, [command]).bundle
    clips = [element_clip(descriptor),
             {"id": "world-1", "track": "world", "clipType": "haus.astrid.liveScene",
              "at": 0, "hold": FRAMES / FPS, "app": {"liveScene": package}}]
    if with_text:
        clips.append({"id": "title-1", "track": "titles", "clipType": "text", "at": 0,
                      "hold": FRAMES / FPS, "text": {"content": "CR-9 title", "fontSize": 24}})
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
    daemon = new_runtime_daemon(work / "realm", support_root=work / "support",
                                authoring_profile="astrid").start()
    host = None
    try:
        host = GenericPackHost(pack_roots=[ROOT / "astrid/packs/rendering"],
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


def _clip_http(endpoint: str, token: str, path: str, body: dict, key: str) -> dict:
    request = urllib.request.Request(
        endpoint + path, method="POST",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "Idempotency-Key": key})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())["data"]


def _poll_clip(endpoint: str, token: str, path: str, body: dict, key: str, *, complete) -> dict:
    import time

    deadline = time.monotonic() + 240
    while True:
        data = _clip_http(endpoint, token, path, body, key)
        if complete(data):
            return data
        if time.monotonic() > deadline:
            raise AssertionError(f"clip request did not complete at {path}: {data}")
        time.sleep(0.5)


def _decode_copy(data: bytes) -> tuple:
    stride = WIDTH * HEIGHT * 4
    assert len(data) == FRAMES * stride, len(data)
    first, last = data[:stride], data[-stride:]

    def pixel(frame, x, y):
        offset = (y * WIDTH + x) * 4
        return tuple(frame[offset:offset + 4])

    return pixel(first, 5, 35), pixel(last, 5, 35)


def joined(work: Path) -> dict:
    """CR-9: CLI --clip copy, then an edit the editor door reports out of date."""
    import time

    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.sdk.client import AstridClient
    from astrid.sdk.timeline._scalar_commands import capture_clip_set_params
    from astrid.sdk.timeline.commands import execute
    from tests.helpers.runtime import new_runtime_daemon

    descriptor = discovered()
    subprocess.run([sys.executable, str(ROOT / "scripts/gen_element_catalog.py")],
                   cwd=ROOT, check=True, stdout=sys.stderr)
    daemon = new_runtime_daemon(work / "realm", support_root=work / "support",
                                authoring_profile="astrid").start()
    host = None
    try:
        host = GenericPackHost(pack_roots=[ROOT / "astrid/packs/rendering"],
            client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
            executor_id="astrid-pack-host", attempt_root=work / "attempts")
        host.discover()
        host.register(deliberate=True)
        client = AstridClient.open(endpoint=daemon.endpoint, credential=daemon.credential_path,
            realm_id=daemon.service.realm["id"], actor_id="owner", client_name="cr9-joined",
            client_version="1", protocol_version="workspace.v1")
        project, revision, config = save_film(client, descriptor, with_text=True)
        assert [clip["id"] for clip in config["clips"]] == [CLIP_ID, "world-1", "title-1"]
        credential_file = browser_credential(daemon, work)
        token = json.loads(credential_file.read_text())["token"]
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

        worker = threading.Thread(target=claim_loop, name="cr9-real-host", daemon=True)
        worker.start()
        try:
            started = time.monotonic()
            exported = client.invoke_result("rendering.render", kind="executor", project=project,
                inputs={"timeline_ref": "film", "output_name": "joined.mp4"}, wait=True,
                read_managed_outputs=True, timeout_seconds=240, poll_seconds=0.1)
            export_seconds = time.monotonic() - started
            assert exported.ok, exported.to_dict()
            if failure:
                raise failure[0]
            rows = exported.outputs["managed_outputs"]
            video_row, = [row for row in rows if row["output_port"] == "video"]
            film_path = work / "joined.mp4"
            film_path.write_bytes(client.media.read_bytes(video_row["object_id"]))
            pixels = subprocess.run(["ffmpeg", "-v", "error", "-i", str(film_path), "-f", "rawvideo",
                "-pix_fmt", "rgb24", "-threads", "1", "-"], check=True, capture_output=True).stdout
            stride = WIDTH * HEIGHT * 3
            assert len(pixels) == FRAMES * stride
            def near(frame, x, y, color):
                offset = frame * stride + (y * WIDTH + x) * 3
                actual = tuple(pixels[offset:offset + 3])
                assert all(abs(a - b) < 35 for a, b in zip(actual, color)), (frame, x, y, actual)
            near(0, 5, 35, (240, 210, 20))
            near(FRAMES - 1, 150, 35, (240, 210, 20))

            # The public CLI, in a fresh process, renders the Python clip copy.
            owner_credential = json.loads(Path(daemon.credential_path).read_text())
            connection = work / "prepared-connection.json"
            connection.write_text(json.dumps({
                "endpoint": daemon.endpoint,
                "credential_file": str(daemon.credential_path),
                "realm_id": daemon.service.realm["id"],
                "actor_id": owner_credential.get("actor_id", "owner"),
            }))
            cli_env = dict(environment(ROOT, work), ASTRID_PREPARED_CONNECTION=str(connection))
            argv = [sys.executable, "-m", "astrid", "timelines", "render", "film",
                    "--project", "cr6-example", "--clip", CLIP_ID, "--json"]
            started = time.monotonic()
            cli = subprocess.run(argv, cwd=ROOT, env=cli_env, capture_output=True, text=True, timeout=300)
            cli_seconds = time.monotonic() - started
            assert cli.returncode == 0, cli.stdout + cli.stderr
            payload = json.loads(cli.stdout)
            assert payload["ok"] is True, payload
            cli_outputs = payload["data"]["outputs"]
            cli_task = payload["data"]["kernel_task_id"]
            cli_identity = cli_outputs["render_identity"]
            copy_path = Path(cli_outputs["clip_copy"])
            sheet_path = Path(cli_outputs["contact_sheet"])
            if not copy_path.is_absolute():
                copy_path = ROOT / copy_path
            if not sheet_path.is_absolute():
                sheet_path = ROOT / sheet_path
            assert copy_path.is_file() and sheet_path.is_file(), (copy_path, sheet_path)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(copy_path), "-f", "rawvideo",
                                  "-pix_fmt", "rgba", "-threads", "1", "-"],
                                 check=True, capture_output=True).stdout
            first_pixel, faded_pixel = _decode_copy(raw)
            assert first_pixel[3] > 250 and faded_pixel[3] < 10, (first_pixel, faded_pixel)
            from PIL import Image
            with Image.open(sheet_path) as sheet:
                assert sheet.size == (WIDTH * 3, HEIGHT), sheet.size
            cli_bytes = copy_path.read_bytes()

            reused = subprocess.run(argv, cwd=ROOT, env=cli_env, capture_output=True, text=True, timeout=300)
            assert reused.returncode == 0, reused.stdout + reused.stderr
            assert json.loads(reused.stdout)["data"]["outputs"]["reused"] is True

            # An edit through the canonical commit door: new colour, new revision.
            opened = ok(client.timelines.open_bundle(project, "film"))
            bundle = opened["bundle"]
            command = capture_clip_set_params(bundle, f"parent/clip:{CLIP_ID}",
                                              values={"color": "#2140f0"})
            bundle = execute(bundle, [command]).bundle
            head = ok(client.timelines.history(project, "film", limit=100))["head"]
            saved = ok(client.timelines.commit(project, "film", {
                "api_version": 1, "project_id": project, "timeline_id": "film",
                "base_revision_id": head["revision_id"], "base_publication_id": head["publication_id"],
                "commands": [command],
            }, idempotency_key="cr9-edit-color"))
            new_revision = saved["accepted_revision_id"]
            reopened = ok(client.timelines.open_bundle(project, "film", revision_id=new_revision))["bundle"]
            square, = [clip for clip in reopened["parent"]["clips"] if clip["id"] == CLIP_ID]
            assert square["params"]["color"] == "#2140f0", square

            # The editor's request door: lookup reports the old copy out of date.
            body = {"project": project, "revision": new_revision, "clip": CLIP_ID}
            found = _poll_clip(daemon.endpoint, token, "/v1/clip-renders/lookup", body,
                               "cr9-lookup-" + new_revision[:16],
                               complete=lambda d: d.get("phase") == "complete" and d.get("copy"))
            assert found["copy"]["current"] is False, found
            assert found["copy"]["task_id"] == cli_task, found
            assert found["copy"]["render_identity"] != cli_identity, found

            # The editor's button re-renders it against the same real Runtime.
            done = _poll_clip(daemon.endpoint, token, "/v1/clip-renders", body,
                              "cr9-render-" + new_revision[:16],
                              complete=lambda d: d.get("phase") == "complete"
                              and (d.get("copy") or {}).get("current") is True)
            assert done["copy"]["task_id"] != cli_task, done
            assert set(done["copy"]["outputs"]) == {"clip_copy", "contact_sheet"}, done
            new_bytes = client.media.read_bytes(done["copy"]["outputs"]["clip_copy"]["object_id"])
            assert new_bytes != cli_bytes
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-f", "rawvideo",
                                  "-pix_fmt", "rgba", "-threads", "1", "-"],
                                 input=new_bytes, check=True, capture_output=True).stdout
            blue_pixel, _ = _decode_copy(raw)
            assert blue_pixel[3] > 250 and abs(blue_pixel[0] - 33) < 35 \
                and abs(blue_pixel[1] - 64) < 35 and abs(blue_pixel[2] - 240) < 35, blue_pixel
            if failure:
                raise failure[0]
            return {
                "project": project, "revision": revision, "new_revision": new_revision,
                "descriptor": descriptor,
                "film": {"frames": FRAMES, "task_id": exported.kernel_task_id,
                         "seconds": round(export_seconds, 3)},
                "cli": {"task_id": cli_task, "render_identity": cli_identity,
                        "reused_second_call": True, "seconds": round(cli_seconds, 3),
                        "copy_frames": FRAMES, "contact_sheet": [WIDTH * 3, HEIGHT]},
                "lookup": {"current": False, "task_id": found["copy"]["task_id"],
                           "render_identity": found["copy"]["render_identity"]},
                "rerender": {"task_id": done["copy"]["task_id"], "current": True,
                             "render_identity": done["copy"]["render_identity"]},
                "clips": [clip["id"] for clip in config["clips"]],
            }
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
    parser.add_argument("mode", choices=("probe", "serve", "joined"))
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
    elif args.mode == "joined":
        with contextlib.redirect_stdout(sys.stderr):
            result = joined(work)
        print(json.dumps(result), flush=True)
    else:
        serve(work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
