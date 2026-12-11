"""Continuation admission checks the selected source context before execution."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from astrid.core.generation import entries
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.packs.h3_av.shared import engine_facts


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, capture_output=True, text=True, timeout=60)


def _source(path: Path, *, frames: int) -> None:
    _ffmpeg("-f", "lavfi", "-i", "color=size=1024x576:rate=24:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(path))


def _request(path: Path, *, source_frames: int, start: int = 0) -> Path:
    end = f"{source_frames + start * 24}/24"
    output = f"{source_frames + 1}/24"
    document = {
        "version": 2, "duration": output, "prompt": "Continue the selected audiovisual context.",
        "continuation": True,
        "media": [{"id": "source", "asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [start, end]}],
        "settings": {"seed": 7, "steps": 8},
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.ffmpeg
@pytest.mark.parametrize("source_frames", [38, 39])
def test_h3_continuation_requires_39_selected_source_context_frames(
    tmp_path: Path, source_frames: int,
) -> None:
    import astrid.packs.vibecomfy.extensions  # noqa: F401  (register H3)

    engine_facts.install(comfyui_facts())
    source = tmp_path / f"source-{source_frames}.mp4"
    request = _request(tmp_path / "request.json", source_frames=source_frames)
    _source(source, frames=source_frames)
    entry = entries.find_entry("h3")
    assert entry is not None

    if source_frames == 38:
        with pytest.raises(ValueError, match="continuation requires at least 39 source frames; received 38"):
            entries.build_entry(
                entry,
                {"request": str(request), "asset_map": {"source": str(source)}},
                tmp_path / "worker-38",
            )
    else:
        from vibecomfy.cli_loader import load_workflow_any

        job_dir = tmp_path / "worker-39"
        built = entries.build_entry(
            entry,
            {"request": str(request), "asset_map": {"source": str(source)}},
            job_dir,
        )
        assert built is not None
        assert built["bindings"]["source_video"]
        compiled = json.loads((job_dir / "h3/retained-compilation/compilation.json").read_text())
        assert compiled["continuation_timing"]["source_frames"] == 39
        graph = load_workflow_any(compiled["workflow"]["workflow.py"]["path"]).compile(
            "api", run_inputs=compiled["workflow_inputs"])
        assert graph["prefix_context"]["class_type"] == "MiniMaxH3ExistingVideoMaskedContext"
    # `entries.build_entry` only runs the CPU build hook; generation submission
    # and machine/pod dispatch are outside this call path.


@pytest.mark.ffmpeg
def test_h3_continuation_refuses_nonzero_source_origin(tmp_path: Path) -> None:
    import astrid.packs.vibecomfy.extensions  # noqa: F401  (register H3)

    engine_facts.install(comfyui_facts())
    source = tmp_path / "source-offset.mp4"
    request = _request(tmp_path / "request.json", source_frames=39, start=1)
    _source(source, frames=39)
    entry = entries.find_entry("h3")
    assert entry is not None

    with pytest.raises(ValueError) as error:
        entries.build_entry(
            entry,
            {"request": str(request), "asset_map": {"source": str(source)}},
            tmp_path / "worker-offset",
        )
    assert str(error.value) == "source: source trim must start at the prefix origin; use an explicit timeline placement"
