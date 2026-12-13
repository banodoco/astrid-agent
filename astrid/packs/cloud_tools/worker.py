"""Reproducible cloud_tools worker bundle and isolated job layout.

The worker build manifest pins the exact worker files, the entrypoint and
the Python requirement. Building a bundle offline re-admits those declared
files through the bounded transfer in `transfer.py`; a rebuilt bundle that
does not reproduce the declared digests is refused, never deployed.

Jobs run in an isolated per-job directory that is separate from the model
cache in both directions. A job writes into a staging output directory;
only a completed run is renamed to `output`, and a failed run leaves no
partial output behind.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from astrid.packs.cloud_tools.transfer import (
    DEFAULT_LIMITS,
    DriftError,
    FileEntry,
    ManifestError,
    TransferLimits,
    TransferManifest,
    TraversalError,
    admit_bundle,
    assert_separate_trees,
    validate_relative_path,
    verify_manifest,
)

WORKER_SCHEMA = "astrid.cloud_tools.worker/v1"
MANIFEST_FILENAME = "worker-manifest.json"
DEFAULT_MANIFEST_PATH = Path(__file__).with_name(MANIFEST_FILENAME)
OUTPUT_DIRNAME = "output"

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class WorkerManifestError(ManifestError):
    """The worker build manifest is malformed."""


@dataclass(frozen=True)
class WorkerManifest:
    files: TransferManifest
    entrypoint: str = "worker.py"
    python_requires: str = ">=3.11"
    #: The image recipe the deployable app builds (``modal_worker.py``), if
    #: the bundle has one. The pack pins it here, beside the worker files.
    image: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.image is not None and not isinstance(self.image, Mapping):
            raise WorkerManifestError("worker manifest image must be an object")
        object.__setattr__(self, "entrypoint", validate_relative_path(self.entrypoint))
        if self.entrypoint not in {entry.path for entry in self.files.entries}:
            raise WorkerManifestError(
                f"entrypoint {self.entrypoint!r} is not a declared worker file"
            )
        if not isinstance(self.python_requires, str) or not self.python_requires.strip():
            raise WorkerManifestError("worker manifest must declare python_requires")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORKER_SCHEMA,
            "python_requires": self.python_requires,
            "entrypoint": self.entrypoint,
            "files": [entry.to_dict() for entry in self.files.entries],
            **({} if self.image is None else {"image": dict(self.image)}),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: Any) -> "WorkerManifest":
        if not isinstance(data, Mapping) or not set(data) <= {
            "schema", "python_requires", "entrypoint", "files", "image",
        } or not {"schema", "python_requires", "entrypoint", "files"} <= set(data):
            raise WorkerManifestError(f"malformed worker manifest: {data!r}")
        if data["schema"] != WORKER_SCHEMA:
            raise WorkerManifestError(f"unsupported worker schema: {data['schema']!r}")
        return cls(
            files=TransferManifest(entries=tuple(
                FileEntry.from_dict(item) for item in _require_file_list(data["files"])
            )),
            entrypoint=data["entrypoint"],
            python_requires=data["python_requires"],
            image=data.get("image"),
        )

    @classmethod
    def from_json(cls, text: str) -> "WorkerManifest":
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise WorkerManifestError(f"worker manifest is not JSON: {exc}") from exc
        return cls.from_dict(data)


def _require_file_list(data: Any) -> list[Any]:
    if not isinstance(data, list):
        raise WorkerManifestError("worker manifest files must be a list")
    return data


def load_worker_manifest(path: Path | None = None) -> WorkerManifest:
    """Load the shipped worker build manifest (or the one at `path`)."""
    manifest_path = Path(path) if path is not None else DEFAULT_MANIFEST_PATH
    return WorkerManifest.from_json(manifest_path.read_text(encoding="utf-8"))


def verify_worker_bundle(
    root: Path,
    manifest: WorkerManifest | None = None,
    limits: TransferLimits = DEFAULT_LIMITS,
    *,
    allow_extra: bool = False,
) -> WorkerManifest:
    """Check every declared worker file digest and size under `root`."""
    manifest = manifest if manifest is not None else load_worker_manifest()
    verify_manifest(root, manifest.files, limits, allow_extra=allow_extra)
    return manifest


@dataclass(frozen=True)
class WorkerBundle:
    destination: Path
    manifest: WorkerManifest

    @property
    def total_bytes(self) -> int:
        return self.manifest.files.total_bytes


def build_worker_bundle(
    source_root: Path,
    destination: Path,
    manifest: WorkerManifest | None = None,
    limits: TransferLimits = DEFAULT_LIMITS,
    *,
    model_cache: Path | None = None,
) -> WorkerBundle:
    """Rebuild the admitted worker bundle at `destination`, offline.

    Only files declared in the manifest are copied, and only after their
    digests and sizes verify. A drifted or partial rebuild leaves no
    destination behind (see `transfer.admit_bundle`).
    """
    manifest = manifest if manifest is not None else load_worker_manifest()
    admission = admit_bundle(
        Path(source_root),
        Path(destination),
        manifest.files,
        limits,
        model_cache=model_cache,
    )
    return WorkerBundle(destination=admission.destination, manifest=manifest)


def validate_job_id(job_id: Any) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id) or ".." in job_id:
        raise TraversalError(f"unsafe job id: {job_id!r}")
    return job_id


@dataclass(frozen=True)
class JobPaths:
    job_dir: Path
    model_cache: Path
    output_dir: Path


def plan_job_paths(job_root: Path, model_cache: Path, job_id: str) -> JobPaths:
    """Resolve one job layout and refuse any overlap with the model cache."""
    job_id = validate_job_id(job_id)
    root = Path(job_root).resolve()
    cache = Path(model_cache).resolve()
    assert_separate_trees(root, cache)
    job_dir = (root / job_id).resolve()
    assert_separate_trees(job_dir, cache)
    return JobPaths(
        job_dir=job_dir,
        model_cache=cache,
        output_dir=job_dir / OUTPUT_DIRNAME,
    )


def run_job(
    paths: JobPaths,
    work: Callable[[Path, Path], None],
) -> Path:
    """Run `work(staging_output, job_dir)` and publish output only on success.

    `work` writes into a staging sibling of `output`. If it raises, the
    staging tree is removed and no partial output remains. A pre-existing
    `output` directory is refused before work starts.
    """
    assert_separate_trees(paths.job_dir, paths.model_cache)
    if paths.output_dir.exists():
        raise DriftError(f"job output already exists: {paths.output_dir}")
    paths.job_dir.mkdir(parents=True, exist_ok=True)
    staging = paths.job_dir / f".{OUTPUT_DIRNAME}.partial-{uuid.uuid4().hex}"
    try:
        staging.mkdir()
        work(staging, paths.job_dir)
        os.replace(staging, paths.output_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return paths.output_dir
