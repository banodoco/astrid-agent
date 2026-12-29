"""LS-12.1: one host admission content-reads each selected root once.

``_verify_admitted_source`` validates the selected pack map (a full content read
of every selected root) and then projects the source-root identity. That second
projection reuses the digest the validation just read instead of reading the
whole tree again, so first use is not slowed by a duplicate read. The reuse is
bound to the exact resolved identity the validation read and never outlives the
call: a later admission reads afresh, and a same-size edit with a restored
timestamp still changes the digest and is refused.
"""
import os
from collections import Counter
from pathlib import Path

import pytest

from astrid.core.execution import generic_host
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.imports import validate_selected_pack_map


def _roots(tmp_path):
    roots = []
    for name in ("ls12_action", "ls12_dependency"):
        root = tmp_path / name
        root.mkdir()
        (root / "helper.py").write_bytes(b"VALUE = 'old'\n")
        (root / "resource.txt").write_bytes(b"included in the content identity\n")
        roots.append(root.resolve())
    return roots


def _observed_reads(monkeypatch, roots):
    reads = Counter()
    read_bytes = Path.read_bytes

    def observe(path):
        if path.parent in roots:
            reads[path] += 1
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", observe)
    return reads


def _admission(roots, source_roots=None):
    selected = {root.name: {"root": str(root), "source_digest": pack_digest(root)} for root in roots}
    roots_in_play = source_roots if source_roots is not None else roots
    return {"selected_pack_map": selected, "source_roots": [str(root) for root in roots_in_play],
            "source_digest": generic_host._source_digest_for_roots(roots_in_play)}


def test_host_admission_reads_each_selected_source_once(tmp_path, monkeypatch):
    """The source-root projection reuses the digest validation just read."""
    roots = _roots(tmp_path)
    admission = _admission(roots)
    stamps = {root: (root.stat().st_ino, root.stat().st_size,
                     root.stat().st_mtime_ns, root.stat().st_ctime_ns) for root in roots}
    reads = _observed_reads(monkeypatch, roots)

    generic_host._verify_admitted_source(admission)

    for root in roots:
        info = root.stat()
        assert (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) == stamps[root]
        assert reads[root / "helper.py"] == 1
        assert reads[root / "resource.txt"] == 1


def test_later_admission_rereads_and_refuses_a_same_size_restored_time_edit(tmp_path, monkeypatch):
    """No result survives the call, and an in-place edit is still refused."""
    roots = _roots(tmp_path)
    selected = {root.name: {"root": str(root), "source_digest": pack_digest(root)} for root in roots}
    admission = {"selected_pack_map": selected, "source_roots": [str(root) for root in roots],
                 "source_digest": generic_host._source_digest_for_roots(roots)}
    reads = _observed_reads(monkeypatch, roots)

    generic_host._verify_admitted_source(admission)
    reads.clear()
    generic_host._verify_admitted_source(admission)
    assert reads == {root / name: 1 for root in roots for name in ("helper.py", "resource.txt")}

    helper = roots[0] / "helper.py"
    stamp = helper.stat()
    helper.write_bytes(b"VALUE = 'new'\n")
    os.utime(helper, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert helper.stat().st_size == stamp.st_size
    assert helper.stat().st_mtime_ns == stamp.st_mtime_ns
    with pytest.raises(generic_host.HostError, match="source digest changed"):
        generic_host._verify_admitted_source(admission)
    with pytest.raises(ValueError, match="source digest changed"):
        validate_selected_pack_map(selected)


def test_host_admission_does_not_substitute_another_selected_root_digest(tmp_path):
    """Reuse is keyed by the resolved root; a neighbouring digest never leaks in."""
    roots = []
    for name, content in (("ls12_first", b"first"), ("ls12_second", b"other")):
        root = tmp_path / name
        root.mkdir()
        (root / "resource.txt").write_bytes(content)
        roots.append(root.resolve())
    selected = {root.name: {"root": str(root), "source_digest": pack_digest(root)} for root in roots}
    admission = {"selected_pack_map": selected, "source_roots": [str(roots[0])],
                 "source_digest": selected[roots[1].name]["source_digest"]}
    with pytest.raises(generic_host.HostError, match="source digest changed"):
        generic_host._verify_admitted_source(admission)
