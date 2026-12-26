"""CT-2 (R19 re-derivation): collect only what the result manifest lists; report the rest.

Release 19 lane `generation-speed`, Plan 132 `CT-11` Part 2; banodoco/astrid-dev#5142.
The authenticated pod inventory is the signed list of everything the pod kept;
the result manifest (``manifest.json``) is authenticated first, exactly its
declared entries are collected, and every other inventory row is reported as a
``not_fetched`` row carrying its digest.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from astrid.core._shared.result_manifest import RESULT_MANIFEST_NAME
from astrid.packs.runpod import machine as rm


def _entry(data: bytes) -> dict:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


class _Ops:
    """The pod-agent transport: serve bytes by remote path, record every request."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.gets: list[str] = []

    def get(self, remote: str, local: str | Path) -> None:
        self.gets.append(remote)
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(self.files[remote])


class FailingOps(_Ops):
    """A transport that writes the requested bytes and then dies mid-file."""

    def __init__(self, files: dict[str, bytes], failing: str):
        super().__init__(files)
        self.failing = failing

    def get(self, remote: str, local: str | Path) -> None:
        super().get(remote, local)
        if remote == self.failing:
            raise OSError("connection reset mid-file")


def _collection(tmp_path: Path, declared: dict[str, bytes], extras: dict[str, bytes] | None = None, *,
                outputs: object = None, logs_unavailable: dict[str, str] | None = None,
                failing: str | None = None):
    extras = extras or {}
    out = "/root/run/out"
    tree = {f"{out}/{name}": data for name, data in {**declared, **extras}.items()}
    if outputs is None:
        outputs = [{"path": name, "name": "take", "role": "result", "ordinal": i, "is_primary": i == 0,
                    "content_hash": "sha256:" + _entry(data)["sha256"], "bytes": len(data)}
                   for i, (name, data) in enumerate(declared.items())]
    tree[f"{out}/{RESULT_MANIFEST_NAME}"] = json.dumps({"outputs": outputs}).encode()
    inventory = {name[len(out) + 1:]: _entry(data) for name, data in tree.items()}
    body = json.dumps({"schema_version": 1, "files": inventory}, sort_keys=True, indent=2) + "\n"
    tree[f"{out}/{rm.MANIFEST_NAME}"] = body.encode()
    ops = _Ops(tree) if failing is None else FailingOps(tree, f"{out}/{failing}")
    destination = tmp_path / "outputs"
    not_fetched: list[dict] = []
    files = rm.RunPodMachine._fetch_verified(
        ops, out, destination, tmp_path / "scratch",
        hashlib.sha256(body.encode()).hexdigest(),
        logs_unavailable=logs_unavailable, not_fetched=not_fetched)
    return files, not_fetched, destination, ops, out


def _installed(destination: Path) -> set[str]:
    return {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()}


@pytest.mark.parametrize("count", [1, 3, 12])
def test_fetches_the_manifest_then_only_declared_entries(tmp_path, count):
    declared = {f"artifacts/take-{i}.bin": f"take-{i}-bytes".encode() for i in range(count)}
    extras = {"staging/intermediate.bin": b"unlisted staging bytes",
              "duplicate/take-0.bin": b"take-0-bytes",
              "staging/unlisted.log": b"unlisted log"}
    files, not_fetched, destination, ops, out = _collection(tmp_path, declared, extras)
    # Exactly the authenticated inventory manifest, the result manifest, then the declared entries.
    assert ops.gets == [f"{out}/{rm.MANIFEST_NAME}", f"{out}/{RESULT_MANIFEST_NAME}",
                        *[f"{out}/{name}" for name in sorted(declared)]]
    assert set(files) == {RESULT_MANIFEST_NAME, *declared}
    assert {name: Path(files[name]).read_bytes() for name in declared} == declared
    assert _installed(destination) == set(files)
    # Every file the job left behind is reported with its inventory digest.
    assert not_fetched == [{"path": name, "status": "not_fetched", **_entry(data)}
                           for name, data in sorted(extras.items())]


def test_declared_directory_entry_selects_only_its_children(tmp_path):
    declared = {"artifacts/a.bin": b"a-bytes", "artifacts/b.bin": b"b-bytes"}
    extras = {"artifacts/huge-intermediate.bin": b"not declared"}
    outputs = [{"path": "artifacts", "name": "take", "entries": [
        {"path": "a.bin", "content_hash": "sha256:" + _entry(b"a-bytes")["sha256"]},
        {"path": "b.bin", "content_hash": "sha256:" + _entry(b"b-bytes")["sha256"]}]}]
    files, not_fetched, destination, _ops, _out = _collection(tmp_path, declared, extras, outputs=outputs)
    assert set(files) == {RESULT_MANIFEST_NAME, *declared}
    assert _installed(destination) == set(files)
    assert not_fetched == [{"path": "artifacts/huge-intermediate.bin", "status": "not_fetched",
                            **_entry(b"not declared")}]


def test_optional_logs_follow_the_result_on_their_bounded_path(tmp_path):
    declared = {"artifacts/take-0.bin": b"take-0-bytes"}
    extras = {"logs/job.log": b"the job log"}
    files, not_fetched, destination, _ops, _out = _collection(tmp_path, declared, extras,
                                                              logs_unavailable={})
    assert set(files) == {RESULT_MANIFEST_NAME, *declared, "logs/job.log"}
    assert Path(files["logs/job.log"]).read_bytes() == b"the job log"
    assert _installed(destination) == set(files)
    assert not_fetched == []


@pytest.mark.parametrize("path", ["../escape", "/absolute", "artifacts/missing.bin"])
def test_refuses_unsafe_or_unrecorded_output_entries(tmp_path, path):
    outputs = [{"path": path, "name": "take"}]
    with pytest.raises(rm.DigestMismatch):
        _collection(tmp_path, {"artifacts/take-0.bin": b"take-0-bytes"}, outputs=outputs)
    assert _installed(tmp_path / "outputs") == set()


def test_outputs_must_be_a_list(tmp_path):
    with pytest.raises(rm.MachineError, match="result manifest outputs must be a list"):
        _collection(tmp_path, {"artifacts/take-0.bin": b"take-0-bytes"}, outputs={"path": "x"})
    assert _installed(tmp_path / "outputs") == set()


def test_a_missing_result_manifest_is_refused(tmp_path):
    out = "/root/run/out"
    tree = {f"{out}/artifacts/take-0.bin": b"take-0-bytes"}
    body = json.dumps({"schema_version": 1, "files": {
        "artifacts/take-0.bin": _entry(b"take-0-bytes")}}, sort_keys=True) + "\n"
    tree[f"{out}/{rm.MANIFEST_NAME}"] = body.encode()
    with pytest.raises(rm.MachineError, match="remote job reported no result manifest"):
        rm.RunPodMachine._fetch_verified(_Ops(tree), out, tmp_path / "outputs", tmp_path / "scratch",
                                         hashlib.sha256(body.encode()).hexdigest(), not_fetched=[])
    assert _installed(tmp_path / "outputs") == set()


@pytest.mark.parametrize("failing", [RESULT_MANIFEST_NAME, "artifacts/take-0.bin"])
def test_a_mid_file_download_failure_installs_nothing(tmp_path, failing):
    """R19-R finding 1: ``ops.get`` can write bytes and then raise; those bytes must not land."""
    declared = {"artifacts/take-0.bin": b"take-0-bytes", "artifacts/take-1.bin": b"take-1-bytes"}
    with pytest.raises(OSError, match="connection reset mid-file"):
        _collection(tmp_path, declared, failing=failing)
    assert _installed(tmp_path / "outputs") == set()


def test_a_clean_download_installs_every_declared_entry(tmp_path):
    declared = {"artifacts/take-0.bin": b"take-0-bytes", "artifacts/take-1.bin": b"take-1-bytes"}
    files, not_fetched, destination, _ops, _out = _collection(tmp_path, declared)
    assert set(files) == {RESULT_MANIFEST_NAME, *declared}
    assert _installed(destination) == set(files)
    assert not_fetched == []
