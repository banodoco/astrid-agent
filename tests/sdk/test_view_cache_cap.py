import os

from astrid.sdk import media_open
from astrid.sdk.media_views import prune_view_cache, view_cache_cap_bytes


def _file(path, size, age):
    path.write_bytes(b"x" * size)
    stamp = 1_000_000 - age
    os.utime(path, (stamp, stamp))


def test_prune_evicts_least_recently_used_first(tmp_path):
    tmp_path = tmp_path / "cache"
    tmp_path.mkdir()
    _file(tmp_path / "old", 100, 5000)
    _file(tmp_path / "mid", 100, 3000)
    _file(tmp_path / "new", 100, 1000)
    freed = prune_view_cache(tmp_path, max_bytes=250, now=1_000_000)
    assert freed == 100
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mid", "new"]


def test_prune_spares_keep_inprogress_recent_and_symlinks(tmp_path):
    tmp_path = tmp_path / "cache"
    tmp_path.mkdir()
    _file(tmp_path / "keep", 100, 9000)
    _file(tmp_path / ".partial.tmp", 100, 9000)
    _file(tmp_path / "recent", 100, 1)
    (tmp_path / "link").symlink_to(tmp_path / "recent")
    _file(tmp_path / "victim", 100, 8000)
    prune_view_cache(tmp_path, max_bytes=1, keep=tmp_path / "keep", now=1_000_000)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".partial.tmp", "keep", "link", "recent"]


def test_cap_env_and_disable(tmp_path):
    assert view_cache_cap_bytes("X", {}) == 1024 * 1024 * 1024
    assert view_cache_cap_bytes("X", {"X": "2"}) == 2 * 1024 * 1024
    assert view_cache_cap_bytes("X", {"X": "bogus"}) == 1024 * 1024 * 1024
    _file(tmp_path / "a", 100, 9000)
    assert prune_view_cache(tmp_path, max_bytes=view_cache_cap_bytes("X", {"X": "0"}), now=1_000_000) == 0


def test_media_open_default_cache_is_capped_but_explicit_root_is_not(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRID_MEDIA_OPEN_CACHE_MB", "0.0001")  # ~104 bytes
    monkeypatch.setattr("astrid.sdk.storage_root.resolve_runtime_data_root", lambda *a, **k: tmp_path)
    root = tmp_path / "astrid-open"
    root.mkdir()
    _file(root / "stale-old.bin", 500, 5000)
    media_open._materialize(b"y" * 200, filename="a.bin", media_type="application/octet-stream", cache_root=None)
    assert not (root / "stale-old.bin").exists()
    assert len(list(root.iterdir())) == 1  # the file just written survives
    explicit = tmp_path / "mine"
    explicit.mkdir()
    _file(explicit / "stale.bin", 500, 5000)
    media_open._materialize(b"z" * 200, filename="b.bin", media_type="application/octet-stream", cache_root=explicit)
    assert (explicit / "stale.bin").exists()
