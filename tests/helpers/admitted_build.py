"""An honestly admitted H3 build, from real CPU media, for custody and commitment tests.

Replaces the fixture that lived in the removed donor tests (``tests/packs/h3_av/test_rs1_custody``).
The build is produced by the pinned Steerable Motion snapshot's own modules; nothing is forged.
Import the fixture into a test module with ``from tests.helpers.admitted_build import admitted_build``.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from tests.helpers.steerable_motion import import_module


@pytest.fixture
def admitted_build(tmp_path, steerable_motion_host):
    stages = import_module(steerable_motion_host, "generation.stages")
    compile_preparation = import_module(steerable_motion_host, "generation.compile").compile_preparation
    prepare_request = import_module(steerable_motion_host, "generation.prepare").prepare_request
    normalize_request = import_module(steerable_motion_host, "generation.request").normalize_request

    source = tmp_path / "source.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "color=c=blue:s=64x64:r=24:d=1", "-f", "lavfi", "-i",
        "anullsrc=r=48000:cl=stereo", "-frames:v", "24", "-t", "1",
        "-c:v", "ffv1", "-pix_fmt", "gbrp", "-c:a", "pcm_s16le", str(source),
    ], check=True, capture_output=True, timeout=60)
    document = {
        "version": 2, "prompt": "Change left half", "duration": 1,
        "output": {"size": [64, 64]}, "settings": {"turbo": {"enabled": False}},
        "media": [{"id": "source", "asset": "source", "role": "timeline",
                   "modality": "video", "at": {"frame": 0}, "range": [0, 1],
                   "edit": [{"stream": "video", "during": [0, 1],
                             "mask": {"rectangle": [0, 0, 32, 64], "canvas": [64, 64]}}]}],
    }
    request = normalize_request(document)
    preparation = prepare_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "prepare")
    compilation = compile_preparation(preparation, out_dir=tmp_path / "compile")
    prepared_source = next(row["path"] for row in preparation["assets"]
                           if row.get("sha256") == preparation["occurrence_bindings"][0]["prepared_sha256"])
    root = tmp_path / "build"
    stages.save_build_state(root, request=request, document=document, preparation=preparation,
                            source=prepared_source, plan=stages._sealed_plan(compilation, preparation=preparation))
    # Establish genuine reachability before any mutation; do not forge a job.
    loaded = stages.load_build_state(root)
    assert loaded["request_object"].digest == request.digest
    assert loaded["preparation"]["job_digest"] == preparation["job_digest"]
    return root, json.loads((root / stages.STATE_NAME).read_text())
