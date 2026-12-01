"""R6 classification probes: ordinary calls through the real engine adapter."""
import inspect
import json
import os
import shutil
from pathlib import Path


def probe(context):
    config = json.loads((context.scratch / 'probe.json').read_text())
    target = Path(config['target'])
    fd = config.get('fd', -1)
    native = __import__(os.name)
    operation = config['operation']
    calls = {
        'path_owner': lambda: target.owner(),
        'path_group': lambda: target.group(),
        'path_exists': lambda: target.exists(),
        'path_glob': lambda: list(target.glob('*')),
        'path_samefile': lambda: target.samefile(context.scratch / 'marker'),
        'path_resolve': lambda: target.resolve(),
        'path_readlink': lambda: target.readlink(),
        'path_stat': lambda: target.stat(),
        'path_lstat': lambda: target.lstat(),
        'os_getsize': lambda: os.path.getsize(os.fsencode(target)),
        'os_getctime': lambda: os.path.getctime(target),
        'os_getatime': lambda: os.path.getatime(target),
        'os_getmtime': lambda: os.path.getmtime(target),
        'os_exists': lambda: os.path.exists(os.fsencode(target)),
        'os_lexists': lambda: os.path.lexists(target),
        'os_isdir': lambda: os.path.isdir(target),
        'os_samefile': lambda: os.path.samefile(context.scratch / 'marker', target),
        'os_sameopenfile': lambda: os.path.sameopenfile(fd, fd),
        'realpath_keyword': lambda: os.path.realpath(filename=os.fsencode(target)),
        'statvfs_bytes': lambda: os.statvfs(os.fsencode(target)),
        'disk_usage_bytes': lambda: shutil.disk_usage(os.fsencode(target)),
        'fstatvfs': lambda: os.fstatvfs(fd),
        'fpathconf': lambda: os.fpathconf(fd, 'PC_NAME_MAX'),
        'fstat_keyword': lambda: os.fstat(fd=fd),
        'native_fstat_keyword': lambda: native.fstat(fd=fd),
        'native_fpathconf': lambda: native.fpathconf(fd, 'PC_NAME_MAX'),
        'listxattr_fd': lambda: os.listxattr(fd),
        'getxattr_fd': lambda: os.getxattr(fd, 'user.test'),
        'access_dirfd': lambda: os.access(b'marker', os.F_OK, dir_fd=fd, follow_symlinks=False),
        'native_stat_dirfd': lambda: native.stat(b'marker', dir_fd=fd, follow_symlinks=False),
        'readlink_dirfd': lambda: os.readlink(b'alias', dir_fd=fd),
        'scandir_fd': lambda: list(os.scandir(fd)),
        'native_scandir_fd': lambda: list(native.scandir(fd)),
        'readlink_bytes': lambda: os.readlink(os.fsencode(target)),
        'native_readlink_bytes': lambda: native.readlink(os.fsencode(target)),
        'stat': lambda: os.stat(target),
        'lstat': lambda: os.lstat(target),
        'stat_nofollow': lambda: os.stat(target, follow_symlinks=False),
        'native_lstat': lambda: native.lstat(os.fsencode(target)),
        'spawnlpe': lambda: os.spawnlpe(os.P_WAIT, 'true', 'true', {}),
        'posix_spawnp': lambda: os.waitpid(os.posix_spawnp('true', ['true'], {}), 0),
    }
    if operation == 'dirfd_write':
        os.chdir(context.scratch)
        module = os if config['namespace'] == 'os' else native
        out = module.open(target.name, os.O_WRONLY | os.O_TRUNC, dir_fd=fd)
        try:
            os.write(out, b'changed')
        finally:
            os.close(out)
        value = 'written'
    elif operation == 'seek':
        module = os if config['namespace'] == 'os' else native
        value = module.lseek(fd, 0, getattr(os, config['whence']))
    elif operation.startswith('entry_'):
        scanner = native.scandir if operation == 'entry_inode_bytes' else os.scandir
        argument = fd if operation == 'entry_is_dir_fd' else os.fsencode(target.parent)
        with scanner(argument) as entries:
            entry = next(entry for entry in entries if os.fsdecode(entry.name) == target.name)
        method = {'entry_inode_bytes': 'inode', 'entry_is_dir_fd': 'is_dir',
                  'entry_is_symlink': 'is_symlink', 'entry_junction': 'is_junction'}[operation]
        value = getattr(entry, method)()
    elif operation == 'posix_openpt':
        terminal = os.posix_openpt(os.O_RDWR | os.O_NOCTTY)
        value = terminal >= 0
        os.close(terminal)
    else:
        value = calls[operation]()
    (context.scratch / 'observed.json').write_text(json.dumps(str(value)))


def guarded_alias_identity(context):
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS, _filesystem_modules
    modules = _filesystem_modules()
    checked = []
    for qualified, row in FILESYSTEM_DECISIONS.items():
        if 'alias_of' not in row:
            continue
        prefix, name = qualified.rsplit('.', 1)
        other_prefix, other_name = row['alias_of'].rsplit('.', 1)
        actual = getattr(modules[prefix], name)
        expected = getattr(modules[other_prefix], other_name)
        assert actual is expected, qualified
        assert inspect.signature(actual) == inspect.signature(inspect.unwrap(actual)), qualified
        checked.append(qualified)
    (context.scratch / 'observed.json').write_text(json.dumps(checked))


def capacity_change_compatibility(context):
    """Change real capacity between native and guarded calls, deterministically."""
    from functools import wraps
    import fifth_review_regressions
    from astrid.packs.h3_av.shared.pack_testkit import _filesystem_modules
    allocation = context.scratch / 'capacity'
    descriptor = os.open(allocation, os.O_CREAT | os.O_RDWR, 0o600)
    native_statvfs = inspect.unwrap(os.statvfs)
    changes = []
    originals = []
    try:
        for prefix, names in [('os', ('statvfs', 'fstatvfs')), (os.name, ('statvfs', 'fstatvfs')),
                              ('shutil', ('disk_usage',))]:
            module = _filesystem_modules()[prefix]
            for name in names:
                original = getattr(module, name)
                @wraps(original)
                def changed(*args, _original=original, **kwargs):
                    before = native_statvfs(context.scratch).f_bfree
                    if os.fstat(descriptor).st_size:
                        os.ftruncate(descriptor, 0)
                    else:
                        os.posix_fallocate(descriptor, 0, 32 * 1024 * 1024)
                    after = native_statvfs(context.scratch).f_bfree
                    changes.append((before, after))
                    return _original(*args, **kwargs)
                originals.append((module, name, original))
                setattr(module, name, changed)
        fifth_review_regressions.scratch_api_compatibility(context)
    finally:
        for module, name, original in originals:
            setattr(module, name, original)
        os.close(descriptor)
    assert changes and all(before != after for before, after in changes), changes
    (context.scratch / 'capacity-changes.json').write_text(json.dumps(changes))
