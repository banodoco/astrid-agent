"""Image-build entrypoint: capture ``/object_info`` once into ``/astrid-baked`` (133/M9).

The Modal worker image runs this once as ``python -m astrid.packs.cloud_tools.bake`` (see
:func:`astrid.packs.cloud_tools.modal_worker.bake_command`). It boots ComfyUI on the CPU at
``/comfy`` with the model Volume unmounted, projects the result and seals it, so the deployed
``check_job`` reads a fixed projection instead of booting ComfyUI on every preflight.

It imports only :mod:`astrid.core.generation.baked_object_info`: importing
:mod:`astrid.packs.cloud_tools.modal_worker` would build the ``modal.App`` at import time and
cannot run on the build layer, where the ``astrid`` distribution is not installed.

Boot the engine once and it creates its model directories under ``--models-directory``. The deployed
container mounts the models Volume *at* ``/models``, so anything the build left there is shadowed at
best and a stale directory tree at worst. :func:`empty_mountpoint` is therefore the bake's own last
act, and :func:`assert_empty_mountpoint` refuses a build that could not leave it empty.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from astrid.core.generation.baked_object_info import (
    BAKED_DIR,
    MANIFEST_NAME,
    OBJECT_INFO_NAME,
    canonical_bytes,
    normalize_object_info,
    object_info_sha256,
    write_baked_manifest,
)

COMFY_ROOT = "/comfy"
#: The path the deployed container mounts the models Volume over. Nothing is ever created under it:
#: the build's own engine is pointed at :data:`BAKE_MODELS_ROOT` instead, and the mount point is
#: checked empty before the image is sealed.
MODELS_MOUNT = "/models"
#: The build-time models directory. The engine creates its model folders the first time it boots, so
#: it is booted at a scratch path of the build's own: behind the Volume mount, a directory created
#: under ``/models`` could never hold a model, and a custom node's ``hunyuan_foley`` folder would
#: simply be shadowed by the mount.
BAKE_MODELS_ROOT = "/tmp/astrid-bake-models"
PORT = 8189
WAIT_S = 600.0


def _loopback_object_info_url(port: int) -> str:
    """Return the owned loopback ``/object_info`` URL, or refuse any other target.

    The build layer talks only to the ComfyUI server this module started on this
    machine's ``127.0.0.1``. A literal loopback host, an explicit port and a bare
    ``/object_info`` path are the whole caller contract sealed by
    ``tests/test_721_http_policy_guard.py``.
    """
    url = f"http://127.0.0.1:{port}/object_info"
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("bake capture requires the owned loopback ComfyUI endpoint")
    return url


def capture_object_info(*, port: int = PORT, models_root: str = BAKE_MODELS_ROOT,
                        wait_s: float = WAIT_S) -> dict[str, Any]:
    """Start ComfyUI on the CPU at ``/comfy``, read its ``/object_info`` once, and stop it.

    It is pointed at the build's own scratch models root, never at the runtime mount point: the
    capture is about the nodes and the engine's own graph surface, never about a checkpoint (the
    mounted Volume carries those).
    """
    command = [sys.executable, "main.py", "--cpu", "--listen", "127.0.0.1", "--port", str(port),
               "--disable-comfy-compiler", "--models-directory", models_root]
    url = _loopback_object_info_url(port)
    with subprocess.Popen(command, cwd=COMFY_ROOT, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    with urllib.request.urlopen(url, timeout=5) as response:
                        return json.load(response)
                except (urllib.error.URLError, OSError, ValueError):
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(1.0)
        finally:
            server.terminate()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()


def empty_mountpoint(path: str | Path = MODELS_MOUNT) -> list[str]:
    """Leave ``path`` empty, and report the entries the build's own engine created there.

    The bake boots ComfyUI once, and ComfyUI — or a custom node it imports — creates its model
    directories the first time it runs. The deployed container mounts the models Volume at ``path``,
    so those directories would be shadowed by the mount and could never hold a model: they are build
    residue, and the image is sealed without them.
    """
    root = Path(path)
    if not root.exists():
        return []
    removed = []
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        removed.append(entry.name)
    assert_empty_mountpoint(root)
    return removed


def assert_empty_mountpoint(path: str | Path = MODELS_MOUNT) -> Path:
    """The models mount point, refused while it still holds a file or a directory, hidden ones too."""
    root = Path(path)
    leftovers = sorted(entry.name for entry in root.iterdir()) if root.is_dir() else []
    if leftovers:
        raise RuntimeError(
            f"the image build left {', '.join(leftovers)} inside {root}; the models Volume is "
            "mounted there, so nothing may be sealed underneath it")
    return root


def main(*, destination: str | Path = BAKED_DIR,
         models_root: str | Path = BAKE_MODELS_ROOT) -> int:
    """Project, seal and write ``/astrid-baked`` from one build-time capture."""
    normalized, provenance = normalize_object_info(capture_object_info(models_root=str(models_root)))
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    (root / OBJECT_INFO_NAME).write_bytes(canonical_bytes(normalized) + b"\n")
    required = [name for name, spec in normalized.items()
                if isinstance(spec, dict) and isinstance(spec.get("input"), dict)]
    write_baked_manifest(root / MANIFEST_NAME, object_info_sha256=object_info_sha256(normalized),
                         provenance=provenance, required_nodes=required)
    # The engine is sealed. The build then proves the runtime mount point is exactly as the runtime
    # will find it — empty, with nothing of the image's own underneath to shadow the Volume — and
    # refuses to seal an image that wrote there; its own scratch root goes with it.
    empty_mountpoint(MODELS_MOUNT)
    shutil.rmtree(models_root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
