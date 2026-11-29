"""RS1b custody regressions, from honestly admitted CPU media.

These tests deliberately require refusal from the existing reload boundary.
They do not supply a scratch-side replacement for host admission authority.
"""
import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from astrid.packs.h3_av.shared import stages
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


@pytest.fixture
def admitted_build(tmp_path):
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


def _write(root, state):
    (root / stages.STATE_NAME).write_text(json.dumps(state))


def test_rs19_untouched_reopened_build_preserves_intent(admitted_build):
    root, state = admitted_build
    loaded = stages.load_build_state(root)
    assert loaded["preparation"]["job_digest"] == state["preparation"]["job_digest"]
    assert loaded["plan"]["compilation_digest"] == state["plan"]["compilation_digest"]
    assert loaded["request_object"].value["prompt"] == "Change left half"


@pytest.mark.parametrize("replacement", [None, "0" * 64])
def test_rs19_reload_refuses_missing_or_changed_compilation(admitted_build, replacement):
    root, state = admitted_build
    if replacement is None:
        del state["plan"]["compilation_digest"]
    else:
        state["plan"]["compilation_digest"] = replacement
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs110_reload_refuses_independently_valid_outer_request(admitted_build):
    root, state = admitted_build
    original_job = state["preparation"]["job_digest"]
    state["request"]["prompt"] = "An unrelated request"
    state["request_digest"] = normalize_request(state["request"]).digest
    assert state["preparation"]["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)


def test_rs18_reload_refuses_derived_permission_replacement_with_matching_metadata(admitted_build):
    root, state = admitted_build
    original_job = state["preparation"]["job_digest"]
    record = next(row for row in state["preparation"]["assets"]
                  if row.get("binding", "").startswith("permission_mask_"))
    original = Image.open(record["path"]).convert("L")
    assert original.getpixel((48, 32)) == 0
    Image.new("L", (64, 64), 255).save(record["path"])
    data = Path(record["path"]).read_bytes()
    record.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    assert state["preparation"]["job_digest"] == original_job
    _write(root, state)
    with pytest.raises(ValueError):
        stages.load_build_state(root)
