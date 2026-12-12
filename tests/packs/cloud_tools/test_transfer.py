"""Offline proof for the cloud_tools worker bundle and bounded transfer (133 M2).

Covers: rebuilding a tiny admitted bundle offline, checking every declared
digest and size, rejecting drift and traversal, keeping job files out of the
model cache, and cleaning partial output on failure. No network, no Modal
SDK, no credentials.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from astrid.packs.cloud_tools import transfer, worker
from astrid.packs.cloud_tools.transfer import (
    DriftError,
    FileEntry,
    LimitError,
    ManifestError,
    TransferLimits,
    TransferManifest,
    TraversalError,
    admit_bundle,
    build_manifest,
    validate_relative_path,
    verify_manifest,
)
from astrid.packs.cloud_tools.worker import (
    WorkerManifest,
    build_worker_bundle,
    load_worker_manifest,
    plan_job_paths,
    run_job,
    validate_job_id,
    verify_worker_bundle,
)

TINY_LIMITS = TransferLimits(max_files=16, max_file_bytes=4096, max_total_bytes=8192)

_PACK_DIR = Path(__file__).resolve().parents[3] / "astrid" / "packs" / "cloud_tools"


def _make_tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _tiny_source(tmp_path: Path) -> Path:
    return _make_tree(
        tmp_path / "source",
        {
            "worker.py": b"# tiny worker\nprint('run')\n",
            "payload/engine.py": b"def run():\n    return 1\n",
            "payload/data.bin": bytes(range(256)),
        },
    )


def _worker_manifest_for(source: Path) -> WorkerManifest:
    return WorkerManifest(
        files=build_manifest(source, TINY_LIMITS),
        entrypoint="worker.py",
    )


def _partial_leftovers(parent: Path) -> list[Path]:
    return [p for p in parent.iterdir() if ".partial-" in p.name]


# -- shipped reproducible worker manifest ------------------------------------


def test_shipped_worker_manifest_verifies_pinned_files() -> None:
    manifest = load_worker_manifest()
    assert manifest.entrypoint == "worker.py"
    assert {entry.path for entry in manifest.files.entries} == {
        "transfer.py",
        "worker.py",
    }
    # The pack directory also holds files owned by later tasks, so the
    # shipped pin is checked against its declared files only.
    verify_worker_bundle(_PACK_DIR, manifest, allow_extra=True)


def test_shipped_manifest_round_trips() -> None:
    manifest = load_worker_manifest()
    assert WorkerManifest.from_json(manifest.to_json()) == manifest
    assert TransferManifest.from_json(manifest.files.to_json()) == manifest.files


# -- offline rebuild of a tiny admitted bundle -------------------------------


def test_rebuild_tiny_bundle_offline_is_deterministic(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = _worker_manifest_for(source)

    first = build_worker_bundle(source, tmp_path / "bundle-a", manifest, TINY_LIMITS)
    second = build_worker_bundle(source, tmp_path / "bundle-b", manifest, TINY_LIMITS)

    assert first.manifest == second.manifest
    assert first.total_bytes == second.total_bytes == manifest.files.total_bytes
    for entry in manifest.files.entries:
        expected = (source / entry.path).read_bytes()
        assert (first.destination / entry.path).read_bytes() == expected
        assert (second.destination / entry.path).read_bytes() == expected
    verify_worker_bundle(first.destination, manifest, TINY_LIMITS)


def test_rebuild_rejects_drifted_source_without_output(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = _worker_manifest_for(source)
    (source / "payload" / "data.bin").write_bytes(b"tampered")

    with pytest.raises(DriftError):
        build_worker_bundle(source, tmp_path / "bundle", manifest, TINY_LIMITS)

    assert not (tmp_path / "bundle").exists()
    assert _partial_leftovers(tmp_path) == []


# -- every declared digest and size ------------------------------------------


def test_verify_rejects_digest_drift_same_size(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    target = source / "payload" / "data.bin"
    data = bytearray(target.read_bytes())
    data[0] ^= 0xFF
    target.write_bytes(bytes(data))

    with pytest.raises(DriftError, match="digest drift"):
        verify_manifest(source, manifest, TINY_LIMITS)


def test_verify_rejects_size_drift(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    with (source / "worker.py").open("ab") as handle:
        handle.write(b"x")

    with pytest.raises(DriftError, match="size drift"):
        verify_manifest(source, manifest, TINY_LIMITS)


def test_verify_rejects_missing_file(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    (source / "worker.py").unlink()

    with pytest.raises(DriftError, match="missing"):
        verify_manifest(source, manifest, TINY_LIMITS)


def test_verify_rejects_undeclared_extra_file(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    (source / "sneak.txt").write_bytes(b"undeclared")

    with pytest.raises(DriftError, match="undeclared"):
        verify_manifest(source, manifest, TINY_LIMITS)
    # Declared files still verify when extras are explicitly allowed.
    verify_manifest(source, manifest, TINY_LIMITS, allow_extra=True)


# -- traversal ----------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    ["../evil.txt", "a/../../evil.txt", "/abs.txt", "a//b.txt", "./x.txt", "", "a\\b.txt", "C:/evil.txt"],
)
def test_traversal_paths_rejected(bad_path: str) -> None:
    with pytest.raises(TraversalError):
        validate_relative_path(bad_path)
    with pytest.raises((TraversalError, ManifestError)):
        FileEntry(path=bad_path, sha256="0" * 64, size=1)


def test_symlink_in_source_tree_rejected(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    (source / "link.txt").symlink_to(outside)

    with pytest.raises(TraversalError):
        build_manifest(source, TINY_LIMITS)


def test_declared_symlink_rejected_on_verify(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    target = source / "worker.py"
    target.unlink()
    target.symlink_to(tmp_path / "elsewhere.py")

    with pytest.raises(TraversalError):
        verify_manifest(source, manifest, TINY_LIMITS)


def test_manifest_strictness_rejects_drifted_shape() -> None:
    good = FileEntry(path="a.txt", sha256="0" * 64, size=1)
    with pytest.raises(ManifestError):
        TransferManifest(entries=(good, good))
    with pytest.raises(ManifestError):
        FileEntry(path="a.txt", sha256="not-hex", size=1)
    with pytest.raises(ManifestError):
        FileEntry(path="a.txt", sha256="0" * 64, size=True)
    with pytest.raises(ManifestError):
        TransferManifest.from_dict({"schema": "other/v9", "files": []})
    with pytest.raises(ManifestError):
        TransferManifest.from_dict(
            {"schema": transfer.MANIFEST_SCHEMA, "files": [], "extra": 1}
        )
    with pytest.raises(ManifestError):
        WorkerManifest.from_dict(
            {
                "schema": worker.WORKER_SCHEMA,
                "python_requires": ">=3.11",
                "entrypoint": "missing.py",
                "files": [],
            }
        )


# -- bounded transfer ----------------------------------------------------------


def test_limits_reject_oversize_bundle_before_any_write(tmp_path: Path) -> None:
    source = _make_tree(tmp_path / "source", {"big.bin": b"x" * 2048})
    manifest = build_manifest(source)  # declared under the default bounds
    tight = TransferLimits(max_files=4, max_file_bytes=1024, max_total_bytes=1024)
    destination = tmp_path / "job"

    with pytest.raises(LimitError):
        admit_bundle(source, destination, manifest, tight)

    assert not destination.exists()
    assert _partial_leftovers(tmp_path) == []


def test_limits_reject_too_many_files(tmp_path: Path) -> None:
    source = _make_tree(
        tmp_path / "source", {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"}
    )
    with pytest.raises(LimitError):
        build_manifest(
            source, TransferLimits(max_files=2, max_file_bytes=16, max_total_bytes=64)
        )


def test_admit_refuses_to_clobber_non_empty_destination(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    destination = _make_tree(tmp_path / "job", {"keep.txt": b"keep"})

    with pytest.raises(DriftError):
        admit_bundle(source, destination, manifest, TINY_LIMITS)

    assert (destination / "keep.txt").read_bytes() == b"keep"


# -- job files stay out of the model cache -------------------------------------


def test_admission_into_model_cache_rejected(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    cache = tmp_path / "model-cache"
    cache.mkdir()

    with pytest.raises(TraversalError):
        admit_bundle(source, cache / "job", manifest, TINY_LIMITS, model_cache=cache)
    with pytest.raises(TraversalError):
        admit_bundle(source, tmp_path / "job", manifest, TINY_LIMITS, model_cache=tmp_path)
    with pytest.raises(TraversalError):
        admit_bundle(source, cache, manifest, TINY_LIMITS, model_cache=cache)

    assert list(cache.iterdir()) == []


def test_admitted_job_files_land_in_job_tree_not_cache(tmp_path: Path) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    cache = tmp_path / "model-cache"
    cache.mkdir()
    job = tmp_path / "jobs" / "job-1"

    admission = admit_bundle(
        source, job, manifest, TINY_LIMITS, model_cache=cache
    )

    assert admission.destination == job
    assert (job / "worker.py").is_file()
    assert list(cache.iterdir()) == []


def test_plan_job_paths_separates_cache_and_job(tmp_path: Path) -> None:
    cache = tmp_path / "model-cache"
    paths = plan_job_paths(tmp_path / "jobs", cache, "job-1")
    assert paths.job_dir == (tmp_path / "jobs" / "job-1").resolve()
    assert paths.output_dir == paths.job_dir / "output"

    with pytest.raises(TraversalError):
        plan_job_paths(cache, cache, "job-1")
    with pytest.raises(TraversalError):
        plan_job_paths(tmp_path / "jobs", tmp_path / "jobs" / "cache", "job-1")


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "", ".", "..", "a..b", "-x"])
def test_bad_job_ids_rejected(bad_id: str) -> None:
    with pytest.raises(TraversalError):
        validate_job_id(bad_id)


# -- partial output is cleaned ---------------------------------------------------


def test_failed_admission_cleans_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _tiny_source(tmp_path)
    manifest = build_manifest(source, TINY_LIMITS)
    calls = {"count": 0}
    real_copy = transfer._copy_file

    def flaky_copy(src: Path, dst: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated copy failure")
        real_copy(src, dst)

    monkeypatch.setattr(transfer, "_copy_file", flaky_copy)
    destination = tmp_path / "job"

    with pytest.raises(OSError, match="simulated copy failure"):
        admit_bundle(source, destination, manifest, TINY_LIMITS)

    assert calls["count"] == 2
    assert not destination.exists()
    assert _partial_leftovers(tmp_path) == []
    assert (source / "worker.py").is_file()


def test_run_job_publishes_output_only_on_success(tmp_path: Path) -> None:
    paths = plan_job_paths(tmp_path / "jobs", tmp_path / "cache", "job-ok")

    def work(staging: Path, job_dir: Path) -> None:
        assert job_dir == paths.job_dir
        (staging / "result.txt").write_bytes(b"done")

    result = run_job(paths, work)

    assert result == paths.output_dir
    assert (result / "result.txt").read_bytes() == b"done"
    assert _partial_leftovers(paths.job_dir) == []


def test_run_job_failure_cleans_partial_output(tmp_path: Path) -> None:
    paths = plan_job_paths(tmp_path / "jobs", tmp_path / "cache", "job-fail")

    def work(staging: Path, job_dir: Path) -> None:
        (staging / "partial.txt").write_bytes(b"partial")
        raise RuntimeError("engine failed")

    with pytest.raises(RuntimeError, match="engine failed"):
        run_job(paths, work)

    assert not paths.output_dir.exists()
    assert _partial_leftovers(paths.job_dir) == []
    assert list(paths.job_dir.iterdir()) == []


def test_run_job_refuses_pre_existing_output(tmp_path: Path) -> None:
    paths = plan_job_paths(tmp_path / "jobs", tmp_path / "cache", "job-done")
    paths.output_dir.mkdir(parents=True)

    with pytest.raises(DriftError):
        run_job(paths, lambda staging, job_dir: None)
