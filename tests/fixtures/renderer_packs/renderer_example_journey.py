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


def stage_source(work: Path, *, install_example: bool = True, modules: bool = True) -> Path:
    """Install the pack in a disposable source tree, exactly as the guide says.

    ``TH-4``'s staging builds a host installation instead of a source checkout:
    the example is then *not* copied into ``astrid/packs`` (it arrives through
    the release selection alone) and the browser dependency tree stays out.
    """
    source = work / "agent"
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
        ".git", ".venv", "node_modules", "__pycache__", "*.pyc", ".pytest_cache",
        ".mypy_cache", ".ruff_cache", "dist", "out", "runs", "test-results",
    ))
    if install_example:
        shutil.copytree(PACK, source / "astrid/packs/hello_renderer")
    node_modules = ROOT / "remotion/node_modules"
    if modules and node_modules.is_dir():
        # Materialise the dependency tree inside the disposable project: render
        # admission refuses a package that resolves outside its project (RS1.3b),
        # so the installed tree must be copied in, not symlinked out.
        shutil.copytree(node_modules, source / "remotion/node_modules")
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


# --- TH-4: stage and withhold both owners on one frozen host ----------------
#
# The host is one disposable installation of this checkout (``stage_source``
# with the example left out of ``astrid/packs``), so its own bundled packs root
# is the world owner and the example has to arrive as a pack release. Both
# owners are then withheld on their own, with the withheld bytes still on disk.

WORLD_PACK_ID = "threejs_worlds"
EXAMPLE_PACK_ID = "hello_renderer"
WORLD_CLIP_TYPE = "haus.astrid.liveScene"
_SOURCE_COMMIT_ENV = "CR6_SOURCE_COMMIT"
_SOURCE_TREE_ENV = "CR6_SOURCE_TREE"


def source_identity(root: Path) -> tuple[str | None, str | None]:
    """The commit and tree the frozen host was built from, when the checkout has them."""
    def read(*args: str) -> str | None:
        try:
            result = subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            return None
        return result.stdout.strip() or None

    return read("rev-parse", "HEAD"), read("rev-parse", "HEAD^{tree}")


def _file_digests(root: Path) -> dict[str, str]:
    """The sha256 of every regular file below *root*, keyed by relative POSIX path."""
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if not path.is_file() or path.is_symlink() or "__pycache__" in relative.parts:
            continue
        digests[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _digest_diff(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    """What actually differs between two measured trees; never a literal."""
    return {"added": sorted(set(after) - set(before)),
            "removed": sorted(set(before) - set(after)),
            "changed": sorted(name for name in set(before) & set(after) if before[name] != after[name])}


def _tree_diff(before: Path, after: Path) -> dict:
    """A measured per-file tree difference, with what it compared."""
    left, right = _file_digests(before), _file_digests(after)
    return {**_digest_diff(left, right), "compared": {"before_files": len(left), "after_files": len(right)}}


def _bundled_packs(host: Path) -> list[str]:
    """The pack ids one host installation actually bundles."""
    root = host / "astrid" / "packs"
    return sorted(path.name for path in root.iterdir() if path.is_dir() and (path / "pack.yaml").is_file())


def _host_build(host: Path, files: dict[str, str] | None = None) -> dict:
    """Identify one frozen host installation: its distribution and its bundled packs."""
    from importlib import metadata

    packs = host / "astrid" / "packs"
    files = _file_digests(packs) if files is None else files
    return {"distribution": "astrid", "version": metadata.version("astrid"),
            "root": str(host), "packs_root": str(packs), "files": len(files),
            "packs_identity": hashlib.sha256(
                json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "source": {"commit": os.environ.get(_SOURCE_COMMIT_ENV) or None,
                       "tree": os.environ.get(_SOURCE_TREE_ENV) or None},
            "bundled_packs": _bundled_packs(host)}


def _refusal(action) -> dict:
    """Run one lookup that must be refused and record its actual error class and message."""
    try:
        resolved = action()
    except Exception as exc:  # noqa: BLE001 - the refusal itself is the observation
        return {"error": type(exc).__name__, "code": getattr(exc, "code", None), "message": str(exc)}
    return {"error": None, "code": None, "message": None, "resolved": repr(resolved)}


def _scene_package() -> dict:
    """A self-consistent live-scene package envelope, built without a media client."""
    html = "<html><head><style>body{margin:0}</style></head><body></body></html>"
    entry = html.encode()
    body = {"manifest": {"formatVersion": 1, "entry": "scene.html", "duration": FRAMES / FPS,
                         "authoredFps": FPS},
            "entry": {"object_id": "scene-entry",
                      "digest": "sha256:" + hashlib.sha256(entry).hexdigest(),
                      "media_type": "text/html", "size": len(entry), "filename": "scene.html"},
            "assets": []}
    encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    revision = "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()
    return {"revision": revision, "source": {"objectId": "scene-package", "revision": revision},
            "packageBody": encoded, "html": html}


def _world_clip() -> dict:
    return {"id": "world-1", "track": "worlds", "clipType": WORLD_CLIP_TYPE, "at": 0,
            "hold": FRAMES / FPS, "app": {"liveScene": _scene_package()}}


def _world_film() -> dict:
    return {"theme_overrides": {"visual": {"canvas": {"width": WIDTH, "height": HEIGHT, "fps": FPS}}},
            "tracks": [{"id": "worlds", "kind": "visual", "label": "worlds"}], "clips": [_world_clip()]}


def _world_lookup() -> dict:
    """The world lookup: the admitted owner, the claim it resolves and the route it selects."""
    from astrid.core.rendering import worlds as ownership
    from astrid.core.rendering.routing import choose_renderer, remotion_requirements
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    owner = ownership.worlds_owner()
    lookup: dict = {"owner": None, "claim": None, "adapter": None, "chooser": None, "requirements": None}
    if owner is not None:
        lookup.update(
            owner={"pack_id": owner.pack_id, "root": str(owner.root), "runner": owner.runner,
                   "surface": owner.surface},
            claim=elements.renderer_for(_world_clip()).id,
            adapter=elements.clip_adapter(_world_clip()),
            chooser=list(choose_renderer(_world_film(), remotion_ok=True)),
            requirements=list(remotion_requirements(_world_film(), "rendering.ffmpeg")),
        )
    return lookup


def _world_refusal() -> dict:
    """Every world entry point, refused while no admitted pack captures live scenes."""
    from astrid.core.rendering import worlds as ownership
    from astrid.core.rendering.routing import choose_renderer, remotion_requirements
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    owner = ownership.worlds_owner()
    return {"owner": None if owner is None else owner.pack_id,
            "renderer_for": _refusal(lambda: elements.renderer_for(_world_clip())),
            "clip_adapter": _refusal(lambda: elements.clip_adapter(_world_clip())),
            "chooser": _refusal(lambda: choose_renderer(_world_film(), remotion_ok=True)),
            "requirements": _refusal(lambda: remotion_requirements(_world_film(), "rendering.ffmpeg"))}


def _example_lookup(reference: dict | None = None) -> dict:
    """The example lookup: the descriptors the installed pack admits and how they resolve."""
    from astrid.core.element.catalog import list_element_descriptors
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements

    descriptors = list_element_descriptors(pack_id=EXAMPLE_PACK_ID)
    lookup: dict = {"descriptors": descriptors, "adapter": None, "problem": None, "stale_reference": None}
    if descriptors:
        current = element_clip(descriptors[0])
        lookup.update(adapter=elements.clip_adapter(current),
                      problem=elements.clip_resolution_problem(current, lookup=elements._ElementLookup(None)))
    if reference is not None:
        lookup["stale_reference"] = _refusal(lambda: elements.clip_adapter(reference))
    return lookup


def _publish_release(tree: Path, work: Path) -> tuple[Path, str]:
    """Publish one flat release tree as the bare Git source the release process reads."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tree), *args], check=True, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "TH-4 release")
    git("config", "user.email", "th4@example.invalid")
    git("add", "-A")
    git("commit", "-m", "flat release tree")
    bare = work / "released.git"
    subprocess.run(["git", "clone", "--bare", str(tree), str(bare)], check=True, text=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return bare, git("rev-parse", "HEAD")


def stage_packs(work: Path) -> dict:
    """TH-4: stage both owners on one frozen host, then withhold each independently.

    The frozen host is the host installation staged at ``work/agent``. Its own
    bundled packs root carries the world owner (``threejs_worlds``, identified by
    its pack digest and the host's build identity); the example
    (``hello_renderer``) is added to that host's collection through the approved
    one-level bundle (PK-10) and the release manifest's selection (PK-8b) as pack
    files plus the transaction's own generated records. Withholding the example
    selection leaves its bytes in the retired generation; withholding the world
    removes it from the host build while its bytes stay beside it. Every
    identity, diff, pin and refusal below is measured from those trees.
    """
    import importlib.metadata

    from astrid.core.element.catalog import list_element_descriptors
    from astrid.core.pack import loader
    from astrid.core.pack.discovery import discover_pack_metadata
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.install import resolve_bundle, write_flat_release_tree
    from astrid.core.pack.release_manifest import bundle_release_pins, install_release_manifest
    from astrid.core.pack.transaction import read_group, read_retired_group

    host = work / "agent"
    distribution = host / "astrid" / "packs"
    collection = work / "home" / "Astrid" / "packs"
    for name in ("ASTRID_PACKS_PATH", "ASTRID_SOURCE_DECLARATIONS", "ASTRID_SOURCE_STATE", "ASTRID_SOURCE_DATA"):
        os.environ.pop(name, None)
    os.environ["ASTRID_PACKS_PATH"] = str(collection)

    host_before = _file_digests(distribution)
    build = _host_build(host, host_before)
    world_root = distribution / WORLD_PACK_ID
    assert WORLD_PACK_ID in build["bundled_packs"], build["bundled_packs"]

    # The extracted pack published as its own release source, and the reviewed
    # one-level bundle (PK-10) that carries it with the example as its child.
    release = work / "release" / WORLD_PACK_ID
    release.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(world_root, release)
    bundle = work / "bundle"
    (bundle / "subpacks").mkdir(parents=True)
    shutil.copytree(release, bundle, dirs_exist_ok=True)
    shutil.copytree(PACK, bundle / "subpacks" / EXAMPLE_PACK_ID)
    layout = resolve_bundle(bundle)
    flat = work / "flat"
    assert write_flat_release_tree(layout, flat) == dict(layout.digests)
    bare, commit = _publish_release(flat, work)
    pins = bundle_release_pins(layout, repo=str(bare), commit=commit)
    manifest = {"packs": pins, "requested_packs": [EXAMPLE_PACK_ID]}
    packages = {"pillow": importlib.metadata.version("Pillow")}
    install = {"packs_root": str(collection), "python_packages": packages}

    # The frozen host's bundled default is the world owner, and its bytes are the
    # approved pin for that pack: the installation ships the reviewed pack.
    world_pin = pins[WORLD_PACK_ID]
    bundled = {"pack_id": WORLD_PACK_ID, "kind": "bundled-default", "root": str(world_root),
               "digest": pack_digest(world_root), "pin": world_pin,
               "matches_approved_pin": pack_digest(world_root) == layout.digests[WORLD_PACK_ID] == world_pin["digest"],
               "installed_in_collection": False}
    owner = _world_lookup()["owner"]
    assert owner is not None and owner["pack_id"] == WORLD_PACK_ID, owner
    assert Path(owner["root"]) == world_root.resolve(), (owner["root"], world_root)
    bundled.update(runner=owner["runner"], surface=owner["surface"])

    # A bundled default is part of the installation, not a collection pack: the
    # approved selection refuses to install it and the collection stays empty.
    bundled["install_refusal"] = _refusal(lambda: install_release_manifest(
        manifest={"packs": pins, "requested_packs": [WORLD_PACK_ID]}, **install))
    assert bundled["install_refusal"]["error"] is not None, bundled["install_refusal"]
    assert read_group(collection).paths == {}, read_group(collection).paths

    # Add the example by pack files and normal generation alone.
    added = install_release_manifest(manifest=manifest, **install)
    state = read_group(collection)
    staged = collection / EXAMPLE_PACK_ID
    definitions = json.loads((staged / ".build" / "definitions.json").read_text())
    example = {"pack_id": EXAMPLE_PACK_ID, "kind": "installed", "root": str(staged),
               "digest": pack_digest(staged), "pin": read_pin(staged / "PIN"),
               "build": {"source": definitions["source"], "subpath": definitions["subpath"],
                         "definitions": definitions["definitions"],
                         "definitions_digest": state.admissions[EXAMPLE_PACK_ID]["definitionsDigest"],
                         "admission": state.admissions[EXAMPLE_PACK_ID]},
               "install": {"transaction": added.transaction_id, "revision": added.revision,
                           "changed_ids": list(added.changed_ids), "paths": sorted(state.paths),
                           "python_packages": packages},
               "source_match": read_pin(staged / "PIN")["source"] == f"{bare.as_uri()}#{EXAMPLE_PACK_ID}",
               "matches_approved_pin": pack_digest(staged) == layout.digests[EXAMPLE_PACK_ID],
               "pack_only_addition": _tree_diff(flat / EXAMPLE_PACK_ID, staged)}
    admitted = {row.id: {"source_kind": row.source_kind, "root": str(row.pack_dir)}
                for row in discover_pack_metadata() if row.id in (WORLD_PACK_ID, EXAMPLE_PACK_ID)}
    descriptors = list_element_descriptors(pack_id=EXAMPLE_PACK_ID)
    assert [row["id"] for row in descriptors] == [ELEMENT_ID], descriptors
    example_reference = element_clip(descriptors[0])
    admitted_host = {"world": _world_lookup(), "example": _example_lookup(), "discovery": admitted}

    # Withhold the example on its own: the selection publishes its removal and the
    # bytes this transaction retired stay restorable, but the lookup refuses.
    withheld = install_release_manifest(manifest={"packs": pins, "requested_packs": []}, **install)
    retired = read_retired_group(packs_root=collection, transaction_id=withheld.transaction_id)
    retained_example = retired.paths[EXAMPLE_PACK_ID]
    example_withheld = {"transaction": withheld.transaction_id, "revision": withheld.revision,
                        "changed_ids": list(withheld.changed_ids),
                        "paths": sorted(read_group(collection).paths),
                        "retired": {"generation": retired.transaction_id, "revision": retired.revision,
                                    "root": str(retained_example), "digest": pack_digest(retained_example),
                                    "matches_approved_pin":
                                        pack_digest(retained_example) == layout.digests[EXAMPLE_PACK_ID]},
                        "world_still_admitted": _world_lookup()["claim"],
                        "lookup": _example_lookup(example_reference)}
    restored_example = install_release_manifest(manifest=manifest, **install)
    example_restored = {"transaction": restored_example.transaction_id, "revision": restored_example.revision,
                        "paths": sorted(read_group(collection).paths), "lookup": _example_lookup()}

    # Withhold the world on its own: this host build no longer carries the pack,
    # while the withheld bytes stay restorable beside the installation.
    retained = work / "retained" / WORLD_PACK_ID
    retained.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(world_root), str(retained))
    host_bundled_after = _bundled_packs(host)
    world_withheld = {"root": str(world_root), "retained": str(retained),
                      "retained_digest": pack_digest(retained),
                      "matches_approved_pin": pack_digest(retained) == layout.digests[WORLD_PACK_ID],
                      "host_bundled_before": build["bundled_packs"],
                      "host_bundled_after": host_bundled_after,
                      "removed_from_host": sorted(set(build["bundled_packs"]) - set(host_bundled_after)),
                      "example_still_admitted": _example_lookup(),
                      "lookup": _world_refusal()}
    shutil.copytree(retained, world_root)
    world_restored = {"lookup": _world_lookup(), "bundled_packs": _bundled_packs(host),
                      "restored_from": str(retained), "restored_digest": pack_digest(world_root)}

    host_after = _file_digests(distribution)
    return {
        "host": {**build, "diff": _digest_diff(host_before, host_after),
                 "untouched": host_before == host_after},
        "selected_roots": {"distribution": str(loader.packs_root()), "collection": str(collection)},
        "release": {"repository": bare.as_uri(), "commit": commit, "pins": pins,
                    "pack_ids": list(layout.pack_ids()), "digests": dict(layout.digests)},
        "owners": {WORLD_PACK_ID: bundled, EXAMPLE_PACK_ID: example},
        "admitted": admitted_host,
        "withheld": {EXAMPLE_PACK_ID: example_withheld, WORLD_PACK_ID: world_withheld},
        "restored": {EXAMPLE_PACK_ID: example_restored, WORLD_PACK_ID: world_restored},
    }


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
    #
    # Use the product's own launch path (``_prepare_render_validation``), not a
    # single ``standalone`` context: the render is dispatched to a *worker*
    # child, so the artifact must carry the exact worker projection the host
    # will hand it. A lone ``{"standalone": ...}`` context (what
    # tests/helpers/remotion_validation uses for an in-process render) fails the
    # worker with ``worker Remotion readiness context is unavailable: missing or
    # invalid launch validation``.
    from astrid.core.rendering import remotion_runtime
    from astrid.sdk.host_bootstrap import _prepare_render_validation

    validation_environment = dict(os.environ)
    launch = _prepare_render_validation(ROOT, validation_environment, work / "runtime-support",
        sys.executable, (ROOT / "astrid/packs/rendering", ROOT / "astrid/packs/hello_renderer"))
    assert launch is not None, "the proof run could not qualify its Remotion runtime"
    os.environ.update({name: validation_environment[name]
                       for name in remotion_runtime._REF_ENV_KEYS
                       if name in validation_environment})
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
                read_managed_outputs=True,
                timeout_seconds=int(os.environ.get("CR6_RENDER_WAIT_S", "180")), poll_seconds=0.1)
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
    parser.add_argument("mode", choices=("probe", "serve", "stage"))
    parser.add_argument("work", type=Path)
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if not args.staged:
        # ``stage`` builds a host installation: the example is not copied into it
        # and the browser dependency tree is not needed to stage pack files.
        source = stage_source(work, install_example=args.mode != "stage", modules=args.mode != "stage")
        command = [sys.executable, str(source / Path(__file__).relative_to(ROOT)),
                   args.mode, str(work), "--staged"]
        env = environment(source, work)
        commit, tree = source_identity(ROOT)
        env.update({_SOURCE_COMMIT_ENV: commit or "", _SOURCE_TREE_ENV: tree or ""})
        return subprocess.run(command, cwd=source, env=env).returncode
    if args.mode == "probe":
        # Keep dependency diagnostics off the JSON response channel.
        with contextlib.redirect_stdout(sys.stderr):
            result = probe(work)
        print(json.dumps(result), flush=True)
    elif args.mode == "stage":
        # The receipt is the only thing on stdout: a run that raises prints nothing
        # and its traceback stays on stderr, so a caller can never read a partial one.
        with contextlib.redirect_stdout(sys.stderr):
            receipt = stage_packs(work)
        print(json.dumps(receipt), flush=True)
    else:
        serve(work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
