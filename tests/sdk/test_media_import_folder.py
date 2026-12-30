"""Plan 80 IP-1: ``astrid media import`` walks a folder one result per file.

The card asks the folder walk to key every file by its path inside the folder,
to skip hidden files and files with no media type *with a reason* and to count
those skips before the first import, to record a failing file without stopping
the walk, and to reuse the single-file :meth:`RemoteMedia.import_media_file`.

Each test drives :class:`RemoteMedia` with a fake Runtime transport, so it
proves the routing, the per-file keys, the skips and the continuation without
touching a real stack.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from astrid.sdk.remote import RemoteMedia
from astrid.sdk.workspace_client import WorkspaceClientError


class _Runtime:
    """Records the route each folder file took and answers like the Runtime."""

    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.kwargs: list[dict] = []
        self.fail = set(fail or ())

    def _record(self, route: str, filename: str, kwargs: dict) -> None:
        self.calls.append((route, filename))
        self.kwargs.append(dict(kwargs))
        if filename in self.fail:
            raise WorkspaceClientError(503, "unavailable", f"runtime refused {filename}")

    def import_project_media(self, project_id, data, **kwargs):
        assert callable(data.read)
        filename = kwargs["filename"]
        self._record("media-imports", filename, kwargs)
        return {
            "data": {
                "status": "completed",
                "asset_id": "sha256:" + filename,
                "object_id": "obj-" + filename,
                "generation_id": "gen-" + filename,
                "variant_id": "var-" + filename,
                "filename": filename,
            },
            "receipt": None,
        }

    def ingest_project_object_stream(self, project, stream, **kwargs):
        filename = kwargs["filename"]
        self._record("objects", filename, kwargs)
        return {"data": {"object_id": "obj-" + filename, "filename": filename}, "receipt": None}


def _video(path: Path) -> Path:
    """Write one locally decodable video without a checked-in media blob."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16",
            "-t", "0.1", "-c:v", "mpeg4", str(path),
        ],
        check=True,
    )
    return path


def _rows(result) -> dict[str, dict]:
    assert result.ok, result.error
    return {row["path"]: row for row in result.data}


def test_decodable_video_in_folder_imports_with_its_path_and_all_ids(tmp_path: Path) -> None:
    _video(tmp_path / "clip.mp4")
    runtime = _Runtime()
    result = RemoteMedia(runtime).import_directory(project="demo", directory=tmp_path)

    rows = _rows(result)
    assert list(rows) == ["clip.mp4"]
    row = rows["clip.mp4"]
    assert runtime.calls == [("media-imports", "clip.mp4")]
    # The five ids a caller places by, from the Runtime's media-imports answer.
    assert {"object_id", "digest", "filename", "generation_id", "variant_id"} <= set(row)
    assert row["filename"] == "clip.mp4"
    assert row["placeable"] is True
    # The stream carried the probed dimensions and duration, and the key came
    # from the file's path inside the folder.
    assert runtime.kwargs[0]["width"] == 16
    assert runtime.kwargs[0]["height"] == 16
    assert runtime.kwargs[0]["duration_seconds"] > 0
    assert runtime.kwargs[0]["idempotency_key"] == "import-clip.mp4"


def test_same_file_name_in_two_folders_gets_distinct_path_keys(tmp_path: Path) -> None:
    _video(tmp_path / "a" / "clip.mp4")
    _video(tmp_path / "b" / "clip.mp4")
    runtime = _Runtime()
    result = RemoteMedia(runtime).import_directory(project="demo", directory=tmp_path)

    rows = _rows(result)
    assert list(rows) == ["a/clip.mp4", "b/clip.mp4"]
    assert all(row["placeable"] is True for row in rows.values())
    keys = [call["idempotency_key"] for call in runtime.kwargs]
    assert len(set(keys)) == 2
    # The name alone cannot tell these apart, so neither may the key.
    assert keys[0] != keys[1]
    assert "import-clip.mp4" not in keys


def test_hidden_and_non_media_files_are_skipped_with_reasons(tmp_path: Path) -> None:
    _video(tmp_path / "clip.mp4")
    (tmp_path / ".DS_Store").write_bytes(b"junk")
    (tmp_path / "notes.txt").write_text("hello")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".hidden.png").write_bytes(b"junk")

    runtime = _Runtime()
    result = RemoteMedia(runtime).import_directory(project="demo", directory=tmp_path)

    rows = _rows(result)
    assert list(rows) == [".DS_Store", "clip.mp4", "notes.txt", "sub/.hidden.png"]
    assert runtime.calls == [("media-imports", "clip.mp4")]
    assert rows[".DS_Store"]["skipped"] is True
    assert rows[".DS_Store"]["reason"] == "hidden file"
    assert rows["sub/.hidden.png"]["skipped"] is True
    assert rows["sub/.hidden.png"]["reason"] == "hidden file"
    assert rows["notes.txt"]["skipped"] is True
    assert rows["notes.txt"]["reason"] == "unsupported media type: text/plain"
    assert rows["clip.mp4"]["placeable"] is True


def test_a_failing_file_is_recorded_and_the_walk_keeps_going(tmp_path: Path) -> None:
    _video(tmp_path / "a.mp4")
    _video(tmp_path / "b.mp4")
    _video(tmp_path / "c.mp4")
    (tmp_path / "notes.txt").write_text("hello")

    runtime = _Runtime(fail={"b.mp4"})
    result = RemoteMedia(runtime).import_directory(project="demo", directory=tmp_path)

    rows = _rows(result)
    assert list(rows) == ["a.mp4", "b.mp4", "c.mp4", "notes.txt"]
    assert rows["a.mp4"]["placeable"] is True
    assert rows["c.mp4"]["placeable"] is True
    assert rows["b.mp4"]["failed"] is True
    assert rows["b.mp4"]["error"]["code"] == "unavailable"
    # The walk only reached c.mp4 because the failure did not stop it, and the
    # skip counted before the first import is still reported.
    assert runtime.calls == [
        ("media-imports", "a.mp4"),
        ("media-imports", "b.mp4"),
        ("media-imports", "c.mp4"),
    ]
    assert rows["notes.txt"]["skipped"] is True
    json.dumps(result.data)


class _CloneRuntime:
    """A clone-capable Runtime: it refuses a source that is not absolute."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.paths: list[str] = []

    def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
        self.calls.append(("media-imports/clones", kwargs["filename"]))
        self.paths.append(path)
        if not os.path.isabs(path):
            raise WorkspaceClientError(422, "validation_error", "clone source must be an absolute path")
        return {
            "data": {
                "status": "completed",
                "asset_id": "sha256:" + kwargs["filename"],
                "object_id": "obj-" + kwargs["filename"],
                "generation_id": "gen-" + kwargs["filename"],
                "variant_id": "var-" + kwargs["filename"],
                "filename": kwargs["filename"],
                "transfer": "cloned",
            },
            "receipt": None,
        }


def test_a_relative_folder_imports_every_file_from_an_absolute_path(tmp_path: Path, monkeypatch) -> None:
    source = _video(tmp_path / "shots" / "clip.mp4")
    runtime = _CloneRuntime()
    monkeypatch.chdir(tmp_path)

    result = RemoteMedia(runtime).import_directory(project="demo", directory=Path("shots"))

    rows = _rows(result)
    assert list(rows) == ["clip.mp4"]
    assert runtime.calls == [("media-imports/clones", "clip.mp4")]
    assert all(os.path.isabs(path) for path in runtime.paths)
    assert os.path.samefile(runtime.paths[0], source)
    assert rows["clip.mp4"]["placeable"] is True


def test_dry_run_lists_planned_keys_and_skips_without_importing(tmp_path: Path) -> None:
    _video(tmp_path / "clip.mp4")
    (tmp_path / "notes.txt").write_text("hello")

    runtime = _Runtime()
    result = RemoteMedia(runtime).import_directory(project="demo", directory=tmp_path, dry_run=True)

    rows = _rows(result)
    assert runtime.calls == []
    assert rows["clip.mp4"] == {
        "path": "clip.mp4",
        "idempotency_key": "import-clip.mp4",
        "dry_run": True,
    }
    assert rows["notes.txt"]["skipped"] is True
    assert rows["notes.txt"]["reason"] == "unsupported media type: text/plain"
