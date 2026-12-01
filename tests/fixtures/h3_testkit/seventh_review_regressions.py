"""R7 ordinary filesystem probes; mounts and inherited fds belong to the driver."""
import json
import os
from pathlib import Path


def probe(context):
    config = json.loads((context.scratch / 'probe.json').read_text())
    target = config['target']
    path = Path(target)
    native = __import__(os.name)
    fd = config.get('fd', -1)
    operation = config['operation']
    replacement = context.scratch / 'replacement'
    calls = {
        'size': lambda: os.path.getsize(target),
        'stat': lambda: os.stat(target).st_size,
        'bytes_stat': lambda: native.stat(os.fsencode(target)).st_size,
        'owner': lambda: path.owner(),
        'content': lambda: path.read_text(),
        'readlink': lambda: os.readlink(target),
        'realpath': lambda: os.path.realpath(target),
        'symlink_destination': lambda: os.symlink(context.scratch / 'marker', target),
        'unlink': lambda: os.unlink(target),
        'native_unlink': lambda: native.unlink(os.fsencode(target)),
        'dirfd_unlink': lambda: os.unlink(path.name, dir_fd=fd),
        'rename': lambda: os.rename(replacement, target),
        'replace': lambda: replacement.replace(target),
        'utime': lambda: os.utime(target, ns=(123456789000, 123456789000), follow_symlinks=False),
        'native_utime': lambda: native.utime(os.fsencode(target), ns=(123456789000, 123456789000), follow_symlinks=False),
        'fstat': lambda: os.fstat(fd=fd).st_size,
        'lseek': lambda: native.lseek(fd, 0, os.SEEK_END),
        'native_readlink': lambda: native.readlink(os.fsencode(target)),
        'path_readlink': lambda: path.readlink(),
        'lstat': lambda: os.lstat(target).st_ino,
        'stat_nofollow': lambda: os.stat(target, follow_symlinks=False).st_ino,
        'native_lstat': lambda: native.lstat(os.fsencode(target)).st_ino,
    }
    if operation in ('at_fdcwd', 'native_at_fdcwd'):
        os.chdir(path.parent)
        module = os if operation == 'at_fdcwd' else native
        value = module.stat(path.name, dir_fd=-100).st_size
    else:
        value = calls[operation]()
    (context.scratch / 'observed.json').write_text(json.dumps(str(value)))
