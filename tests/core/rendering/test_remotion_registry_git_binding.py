"""A managed checkout binds bounded Git metadata, never the object store.

Hashing every file under ``<checkout>/.git`` walked gigabytes of
``.git/objects/**`` packfiles on every launch. Object IDs are content-addressed,
so the refs, the index and the ordinary Git metadata files already bind the
selected commit; this test keeps the corpus bounded to exactly those inputs.
"""
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack import source_setup
from astrid.core.rendering import remotion_runtime as runtime

_GIT_DIR = '.git'
_GIT_METADATA = ['HEAD', 'config', 'config.worktree', 'index', 'packed-refs',
                 'refs/heads/main', 'refs/remotes/origin/main']


def _inventory(checkout: Path, subpath: str = '.') -> SimpleNamespace:
    return SimpleNamespace(sources=[SimpleNamespace(pack_root=str(checkout), pack_subpath=subpath)])


def _managed_checkout(tmp_path, monkeypatch) -> Path:
    """One ordinary managed checkout with Git metadata and a tracked pack."""
    checkout = tmp_path / 'managed'
    git = checkout / _GIT_DIR
    for directory in ('refs/heads', 'refs/remotes/origin', 'objects/pack'):
        (git / directory).mkdir(parents=True, exist_ok=True)
    (git / 'HEAD').write_text('ref: refs/heads/main\n')
    (git / 'index').write_bytes(b'DIRC\x00\x00\x00\x02')
    (git / 'packed-refs').write_text('# pack-refs with: peeled fully-peeled sorted \n')
    (git / 'config').write_text('[core]\n\trepositoryformatversion = 0\n')
    (git / 'config.worktree').write_text('[extensions]\n\tworktreeConfig = true\n')
    (git / 'refs' / 'heads' / 'main').write_text('a' * 40 + '\n')
    (git / 'refs' / 'remotes' / 'origin' / 'main').write_text('b' * 40 + '\n')
    tracked = checkout / 'packs' / 'one'
    tracked.mkdir(parents=True, exist_ok=True)
    (tracked / 'pack.yaml').write_text('name: one\n')
    monkeypatch.setattr(source_setup, 'active_source_inventory',
                        lambda *, verify=True: _inventory(checkout))
    return checkout


def _observation(checkout: Path) -> dict:
    """The bounded corpus one managed checkout contributes to registry inputs."""
    return {'module_files': [], 'roots': [str(checkout)], 'package_roots': [],
            'optional_files': [str(path) for path in runtime._managed_registry_configuration()],
            'search_paths': []}


def _members(inventory: dict) -> list[str]:
    return [name for value in inventory.values() if isinstance(value, list) for name in value]


def test_the_corpus_binds_exactly_the_bounded_git_metadata(tmp_path, monkeypatch):
    checkout = _managed_checkout(tmp_path, monkeypatch)
    bound = runtime._managed_registry_configuration()
    assert sorted(str(path.relative_to(checkout / _GIT_DIR)) for path in bound) == _GIT_METADATA
    assert not any('objects' in path.parts for path in bound)


def test_loose_git_objects_are_neither_inventoried_nor_hashed(tmp_path, monkeypatch):
    checkout = _managed_checkout(tmp_path, monkeypatch)
    before = runtime._registry_inputs(_observation(checkout))
    assert not any(Path(name).parts[0] == _GIT_DIR for name in _members(before['inventory']))
    assert not any('objects' in name for name in _members(before['inventory']))

    objects = checkout / _GIT_DIR / 'objects'
    (objects / 'ab').mkdir(parents=True, exist_ok=True)
    (objects / 'ab' / ('c' * 38)).write_bytes(b'loose object')
    (objects / 'pack' / 'pack-0123456789abcdef0123456789abcdef01234567.pack').write_bytes(b'P' * 65536)
    assert runtime._registry_inputs(_observation(checkout)) == before


@pytest.mark.parametrize('relative', _GIT_METADATA)
def test_every_bounded_git_metadata_file_changes_the_corpus_digest(tmp_path, monkeypatch, relative):
    checkout = _managed_checkout(tmp_path, monkeypatch)
    before = runtime._registry_inputs(_observation(checkout))
    path = checkout / _GIT_DIR / relative
    assert path.is_file(), relative
    path.write_bytes(path.read_bytes() + b'# changed\n')
    after = runtime._registry_inputs(_observation(checkout))
    assert after['files_sha256'] != before['files_sha256']
    assert after['inventory'][str(path)] is True


def test_a_new_ref_changes_the_corpus_digest(tmp_path, monkeypatch):
    checkout = _managed_checkout(tmp_path, monkeypatch)
    before = runtime._registry_inputs(_observation(checkout))
    added = checkout / _GIT_DIR / 'refs' / 'heads' / 'feature'
    added.write_text('c' * 40 + '\n')
    after = runtime._registry_inputs(_observation(checkout))
    assert after['files_sha256'] != before['files_sha256']
    assert after['inventory'][str(added)] is True


def test_tracked_files_still_change_the_corpus_digest(tmp_path, monkeypatch):
    checkout = _managed_checkout(tmp_path, monkeypatch)
    before = runtime._registry_inputs(_observation(checkout))
    (checkout / 'packs' / 'one' / 'pack.yaml').write_text('name: two\n')
    assert runtime._registry_inputs(_observation(checkout)) != before


def _content_reads(monkeypatch, root: Path) -> list[str]:
    original = Path.open
    root_text = str(root.resolve())
    reads: list[str] = []

    def observed(path, mode='r', *args, **kwargs):
        if mode == 'rb' and str(Path(path).resolve()).startswith(root_text + os.sep):
            reads.append(str(path))
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', observed)
    return reads


def test_digest_memo_reuses_bytes_but_detects_a_mutation_between_passes(tmp_path, monkeypatch):
    clock = time.time_ns
    # Old enough for the conservative racily-clean rule to allow memo reuse.
    monkeypatch.setattr(runtime.time, 'time_ns', lambda: clock() + 10_000_000_000)
    checkout = _managed_checkout(tmp_path, monkeypatch)
    observation = _observation(checkout)
    reads = _content_reads(monkeypatch, checkout)
    memo: dict = {}

    first = runtime._registry_inputs(observation, digest_memo=memo)
    hashed = len(reads)
    assert hashed == first['file_count']
    assert runtime._registry_inputs(observation, digest_memo=memo) == first
    assert len(reads) == hashed, 'an unchanged held-lock corpus must not be re-read'

    (checkout / _GIT_DIR / 'HEAD').write_bytes(b'ref: refs/heads/other\n')
    mutated = runtime._registry_inputs(observation, digest_memo=memo)
    assert mutated != first and mutated['files_sha256'] != first['files_sha256']
    assert len(reads) > hashed, 'a mutation between passes must be re-read'


@pytest.mark.parametrize('defect', ['pointer', 'symlink', 'commondir', 'include'])
def test_git_indirection_refusals_survive_bounded_binding(tmp_path, monkeypatch, defect):
    checkout = tmp_path / 'managed'
    checkout.mkdir()
    git = checkout / _GIT_DIR
    if defect == 'pointer':
        git.write_text('gitdir: ../foreign-git\n')
    elif defect == 'symlink':
        foreign = tmp_path / 'foreign-git'
        foreign.mkdir()
        git.symlink_to(foreign, target_is_directory=True)
    else:
        git.mkdir()
        if defect == 'commondir':
            (git / 'commondir').write_text('../common\n')
        else:
            (git / 'config').write_text('[include]\n path = ../foreign-config\n')

    def inventory(*, verify=True):
        assert verify is False, 'verified inventory/Git must never be reached'
        return _inventory(checkout)

    monkeypatch.setattr(source_setup, 'active_source_inventory', inventory)
    with pytest.raises(runtime.RemotionValidationError, match='Git'):
        runtime._managed_registry_configuration()
