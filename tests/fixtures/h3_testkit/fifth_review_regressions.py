"""R5 API inventory and signature controls, with synthetic HOME supplied by tests."""
import inspect
import json
import os
import shutil
from pathlib import Path


def metadata_probe(context):
    native = __import__(os.name)
    config = json.loads((context.scratch / 'probe.json').read_text())
    target = Path(config['target'])
    calls = {
        'fstatvfs': lambda: os.fstatvfs(0),
        'pathconf': lambda: os.pathconf(path=target, name='PC_NAME_MAX'),
        'pathconf_fd': lambda: os.pathconf(path=0, name='PC_NAME_MAX'),
        'fpathconf': lambda: os.fpathconf(0, 'PC_NAME_MAX'),
        'statvfs_fd': lambda: os.statvfs(path=0),
        'disk_usage': lambda: shutil.disk_usage(path=target),
        'fstat_keyword': lambda: os.fstat(fd=0),
        'native_stat': lambda: native.stat(path=target, follow_symlinks=False),
        'native_fstatvfs': lambda: native.fstatvfs(0),
        'native_pathconf': lambda: native.pathconf(path=target, name='PC_NAME_MAX'),
        'listdir_keyword': lambda: os.listdir(path=target),
        'scandir_keyword': lambda: list(os.scandir(path=target)),
        'walk': lambda: list(os.walk(top=target)),
        'path_stat': lambda: target.stat(follow_symlinks=False),
        'path_resolve': lambda: target.resolve(),
        'access_keyword': lambda: os.access(path=target, mode=os.F_OK, follow_symlinks=False),
        'readlink_keyword': lambda: os.readlink(path=target),
        'getxattr_keyword': lambda: os.getxattr(path=target, attribute='user.test', follow_symlinks=False),
        'listxattr_keyword': lambda: os.listxattr(path=target, follow_symlinks=False),
        'native_entry': lambda: next(native.scandir(path=context.scratch.parent / 'public')).stat(),
    }
    value = calls[config['operation']]()
    (context.scratch / 'observed.json').write_text(json.dumps(str(value)))


def scratch_api_compatibility(context):
    """Call every installed path/fd metadata wrapper in every native call form."""
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS, _filesystem_modules
    target = context.scratch / 'marker'
    target.write_text('inside')
    link = context.scratch / 'link'
    link.symlink_to('marker')
    os.setxattr(target, 'user.test', b'value')
    modules = _filesystem_modules()
    checked = []
    with target.open('rb') as stream:
        fd = stream.fileno()
        directory_fd = os.open(path=context.scratch, flags=os.O_RDONLY)
        try:
            for qualified, decision in FILESYSTEM_DECISIONS.items():
                if decision['guard'] not in ('path', 'fd', 'scandir'):
                    continue
                prefix, name = qualified.rsplit('.', 1)
                function = getattr(modules[prefix], name)
                # wraps() retains the actual native signature, including '/' and '*'.
                signature = inspect.signature(function)
                original = inspect.unwrap(function)
                assert signature == inspect.signature(original)
                first = next(iter(signature.parameters.values()))
                argument = fd if first.name == 'fd' else (
                    context.scratch if name in ('listdir', 'scandir') else link if name == 'readlink' else target)
                tail = {'name': 'PC_NAME_MAX'} if name in ('pathconf', 'fpathconf') else (
                    {'mode': os.F_OK} if name == 'access' else (
                    {'attribute': 'user.test'} if name == 'getxattr' else {}))
                args = [argument, *tail.values()]
                def normalize(value):
                    if name == 'scandir':
                        with value:
                            return sorted(entry.name for entry in value)
                    if name in ('statvfs', 'fstatvfs'):
                        # Successive native calls can observe different capacity.
                        # Free block/inode counters are volatile, not API identity.
                        for field in ('f_bfree', 'f_bavail', 'f_ffree', 'f_favail'):
                            assert isinstance(getattr(value, field), int), (qualified, field)
                        return tuple(getattr(value, field) for field in (
                            'f_bsize', 'f_frsize', 'f_blocks', 'f_files', 'f_flag', 'f_namemax', 'f_fsid'))
                    if name == 'disk_usage':
                        assert value.used + value.free <= value.total, qualified
                        assert all(isinstance(field, int) and field >= 0 for field in value), qualified
                        return value.total  # used/free are live capacity counters.
                    return value
                expected = normalize(original(*args))
                assert normalize(function(*args)) == expected, qualified
                if first.kind != inspect.Parameter.POSITIONAL_ONLY:
                    kwargs = {first.name: argument, **tail}
                    assert normalize(function(**kwargs)) == expected, qualified
                if 'follow_symlinks' in signature.parameters:
                    kwargs = {'follow_symlinks': False}
                    assert normalize(function(*args, **kwargs)) == normalize(original(*args, **kwargs)), qualified
                if 'dir_fd' in signature.parameters:
                    kwargs = {'path': argument.name, **tail, 'dir_fd': directory_fd}
                    assert normalize(function(**kwargs)) == normalize(original(**kwargs)), qualified
                checked.append(qualified)
            # Also exercise the existing open wrappers' complete keyword forms.
            for opener in (open, __import__('io').open):
                with opener(file=target, mode='r', encoding='utf-8') as stream2:
                    assert stream2.read() == 'inside'
            extra = os.open(path='marker', flags=os.O_RDONLY, dir_fd=directory_fd)
            os.close(extra)
        finally:
            os.close(directory_fd)
    (context.scratch / 'observed.json').write_text(json.dumps(checked))


def direntry_public_surface(context):
    native = __import__(os.name)
    (context.scratch / 'marker').write_text('inside')
    public = {name for name in dir(os.DirEntry) if not name.startswith('_')}
    observed = {}
    for scanner in (os.scandir, native.scandir):
        with scanner(path=context.scratch) as entries:
            entry = next(entry for entry in entries if entry.name == 'marker')
        assert {name for name in dir(entry) if not name.startswith('_')} == public
        # The native object is retained only for this ordinary API equivalence test.
        original = entry._entry
        for name in sorted(public):
            actual, expected = getattr(entry, name), getattr(original, name)
            if callable(actual):
                actual, expected = actual(), expected()
            assert actual == expected, name
            observed[name] = str(actual)
        assert entry.is_junction() == original.is_junction()
    (context.scratch / 'observed.json').write_text(json.dumps(observed))
