"""Image-build entrypoint: capture ``/object_info`` once into ``/astrid-baked`` (133/M9).

The Modal worker image runs this once as ``python -m astrid.packs.cloud_tools.bake`` (see
:func:`astrid.packs.cloud_tools.modal_worker.bake_command`). It boots ComfyUI on the CPU at
``/comfy`` with the model Volume unmounted, projects the result and seals it, so the deployed
``check_job`` reads a fixed projection instead of booting ComfyUI on every preflight.

It imports only :mod:`astrid.core.generation.baked_object_info`: importing
:mod:`astrid.packs.cloud_tools.modal_worker` would build the ``modal.App`` at import time and
cannot run on the build layer, where the ``astrid`` distribution is not installed.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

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
MODELS_MOUNT = "/models"
PORT = 8189
WAIT_S = 600.0


def capture_object_info(*, port: int = PORT, models_root: str = MODELS_MOUNT,
                        wait_s: float = WAIT_S) -> dict[str, Any]:
    """Start ComfyUI on the CPU at ``/comfy``, read its ``/object_info`` once, and stop it."""
    command = [sys.executable, "main.py", "--cpu", "--listen", "127.0.0.1", "--port", str(port),
               "--disable-comfy-compiler", "--models-directory", models_root]
    with subprocess.Popen(command, cwd=COMFY_ROOT, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/object_info", timeout=5) as response:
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


def main(*, destination: str | Path = BAKED_DIR) -> int:
    """Project, seal and write ``/astrid-baked`` from one build-time capture."""
    normalized, provenance = normalize_object_info(capture_object_info())
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    (root / OBJECT_INFO_NAME).write_bytes(canonical_bytes(normalized) + b"\n")
    required = [name for name, spec in normalized.items()
                if isinstance(spec, dict) and isinstance(spec.get("input"), dict)]
    write_baked_manifest(root / MANIFEST_NAME, object_info_sha256=object_info_sha256(normalized),
                         provenance=provenance, required_nodes=required)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
