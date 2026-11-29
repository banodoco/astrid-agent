from __future__ import annotations

import re
from pathlib import Path

from astrid.sdk.contracts import DomainResult
from astrid.sdk.remote import RemoteMedia


class _Runtime:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self.names: list[str] = []

    def ingest_project_object_stream(self, project, stream, **kwargs):
        key = kwargs["idempotency_key"]
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,255}", key)
        assert key not in self.keys, f"duplicate key: {key}"
        self.keys.append(key)
        self.names.append(kwargs["filename"])
        return {"data": {"stored": True}, "receipt": None}


def _import(runtime: _Runtime, directory: Path, **options):
    return RemoteMedia(runtime).import_directory(project="demo", directory=directory, **options)


def test_directory_include_filters_files(tmp_path: Path) -> None:
    (tmp_path / "a.mp4").write_bytes(b"video")
    (tmp_path / "order.json").write_text("{}")
    runtime = _Runtime()
    result = _import(runtime, tmp_path, include=["*.mp4"])
    assert result.ok
    assert runtime.names == ["a.mp4"]


def test_directory_dry_run_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "a.mp4").write_bytes(b"video")
    runtime = _Runtime()
    result = _import(runtime, tmp_path, dry_run=True)
    assert result.ok
    assert runtime.keys == []
    assert len(result.data) == 1
    assert result.data[0]["path"] == "a.mp4"
    assert result.data[0]["dry_run"] is True
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,255}", result.data[0]["idempotency_key"])


def test_directory_keys_are_valid_unique_and_stable(tmp_path: Path) -> None:
    (tmp_path / "My Clip 01.mp4").write_bytes(b"one")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "x.mp4").write_bytes(b"two")
    (tmp_path / "b" / "x.mp4").write_bytes(b"three")
    runtime = _Runtime()
    first = _import(runtime, tmp_path)
    keys = list(runtime.keys)
    assert first.ok
    assert len(keys) == 3
    assert len(set(keys)) == 3

    replay_runtime = _Runtime()
    second = _import(replay_runtime, tmp_path)
    assert second.ok
    assert replay_runtime.keys == keys


def test_directory_nonrecursive_skips_subfolders(tmp_path: Path) -> None:
    (tmp_path / "top.mp4").write_bytes(b"top")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "inside.mp4").write_bytes(b"nested")
    runtime = _Runtime()
    result = _import(runtime, tmp_path, recursive=False)
    assert result.ok
    assert len(runtime.keys) == 1


def test_directory_plain_unique_name_keeps_legacy_key(tmp_path: Path) -> None:
    (tmp_path / "plain.mp4").write_bytes(b"one")
    (tmp_path / "My Clip.mp4").write_bytes(b"two")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "x.mp4").write_bytes(b"three")
    (tmp_path / "b" / "x.mp4").write_bytes(b"four")
    runtime = _Runtime()
    assert _import(runtime, tmp_path).ok
    assert "import-plain.mp4" in runtime.keys
    assert "import-x.mp4" not in runtime.keys
    assert "import-My Clip.mp4" not in runtime.keys
    assert len(set(runtime.keys)) == 4

    custom = _Runtime()
    assert _import(custom, tmp_path, idempotency_key="batch").ok
    assert "batch-plain.mp4" in custom.keys
