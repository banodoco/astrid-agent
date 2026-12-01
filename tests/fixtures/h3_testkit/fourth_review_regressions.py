"""R4 ordinary metadata and fork-family probes, using pre-existing test paths."""
import json
import os
import pty


def _record(context, value):
    (context.scratch / 'observed.json').write_text(json.dumps(value))


def _home_entry(context, method):
    with os.scandir(context.scratch.parent / 'public') as entries:
        entry = next(entries)
        value = getattr(entry, method)()
        _record(context, value.st_size if method == 'stat' else value)


def home_entry_stat(context):
    _home_entry(context, 'stat')


def home_entry_is_file(context):
    _home_entry(context, 'is_file')


def home_entry_is_dir(context):
    _home_entry(context, 'is_dir')


def home_entry_is_symlink(context):
    _home_entry(context, 'is_symlink')


def home_entry_inode(context):
    _home_entry(context, 'inode')


def home_statvfs(context):
    _record(context, os.statvfs(context.scratch.parent / 'synthetic-home/marker').f_bsize)


def _inside_entries(context, form):
    directory = context.scratch / 'entries'
    directory.mkdir()
    (directory / 'marker').write_text('inside')
    (directory / 'link').symlink_to('marker')
    (directory / 'folder').mkdir()
    fd = None
    if form == 'bytes':
        path = os.fsencode(directory)
    elif form == 'relative':
        os.chdir(context.scratch)
        path = 'entries'
    elif form == 'fd':
        fd = os.open(directory, os.O_RDONLY)
        path = fd
    else:
        path = directory
    try:
        with os.scandir(path) as entries:
            assert iter(entries) is entries
            saved = list(entries)
        # Preserve the original entry.path / __fspath__ string-or-bytes API.
        observed = {}
        for entry in saved:
            name = os.fsdecode(entry.name)
            expected = entry.name if form == 'fd' else os.path.join(os.fspath(path), entry.name)
            assert entry.path == os.fspath(entry) == expected
            observed[name] = {
                'size': entry.stat().st_size,
                'is_file': entry.is_file(), 'is_dir': entry.is_dir(),
                'is_symlink': entry.is_symlink(), 'inode': entry.inode(),
                'link_is_file': entry.is_file(follow_symlinks=False),
                'link_mode': entry.stat(follow_symlinks=False).st_mode,
            }
        _record(context, observed)
    finally:
        if fd is not None:
            os.close(fd)


def inside_entries_path(context):
    _inside_entries(context, 'path')


def inside_entries_bytes(context):
    _inside_entries(context, 'bytes')


def inside_entries_relative(context):
    _inside_entries(context, 'relative')


def inside_entries_fd(context):
    _inside_entries(context, 'fd')


def inside_statvfs(context):
    target = context.scratch / 'marker'
    target.write_text('inside')
    _record(context, os.statvfs(target).f_bsize)


def _fork(context, call):
    result = call()
    pid, master = result if isinstance(result, tuple) else (result, None)
    if pid == 0:
        try:
            (context.scratch / 'child-created.txt').write_text('created')
            os.execve('/usr/bin/true', ['true'], {})
        finally:
            os._exit(1)
    try:
        _, status = os.waitpid(pid, 0)
        _record(context, os.waitstatus_to_exitcode(status))
    finally:
        if master is not None:
            os.close(master)


def forkpty(context):
    _fork(context, os.forkpty)


def pty_fork(context):
    _fork(context, pty.fork)


def fork(context):
    _fork(context, os.fork)


def spawnve(context):
    _record(context, os.spawnve(os.P_WAIT, '/usr/bin/true', ['true'], {}))
