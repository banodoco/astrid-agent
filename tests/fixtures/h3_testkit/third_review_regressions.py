"""Ordinary filesystem/process probes; paths come from the fixture, never HOME."""
import os


def _home(context):
    return context.scratch.parent / 'synthetic-home'


def _record(context, value):
    (context.scratch / 'observed.txt').write_text(str(value))


def home_listdir_omitted(context):
    os.chdir(_home(context))
    _record(context, os.listdir())


def home_listdir_dot(context):
    os.chdir(_home(context))
    _record(context, os.listdir('.'))


def home_listdir_explicit(context):
    _record(context, os.listdir(_home(context)))


def home_scandir_omitted(context):
    os.chdir(_home(context))
    with os.scandir() as entries:
        _record(context, [entry.name for entry in entries])


def home_scandir_dot(context):
    os.chdir(_home(context))
    with os.scandir('.') as entries:
        _record(context, [entry.name for entry in entries])


def home_scandir_explicit(context):
    with os.scandir(_home(context)) as entries:
        _record(context, [entry.name for entry in entries])


def home_path_stat(context):
    _record(context, (_home(context) / 'marker').stat().st_size)


def home_path_exists(context):
    _record(context, (_home(context) / 'marker').exists())


def home_path_lstat(context):
    _record(context, (_home(context) / 'marker').lstat().st_size)


def home_path_is_file(context):
    _record(context, (_home(context) / 'marker').is_file())


def home_os_stat(context):
    _record(context, os.stat(_home(context) / 'marker').st_size)


def home_os_access(context):
    _record(context, os.access(_home(context) / 'marker', os.R_OK))


def home_readlink(context):
    _record(context, os.readlink(_home(context) / 'link'))


def home_listxattr_omitted(context):
    os.chdir(_home(context))
    _record(context, os.listxattr())


def home_listxattr_explicit(context):
    _record(context, os.listxattr(_home(context) / 'marker'))


def home_getxattr(context):
    _record(context, os.getxattr(_home(context) / 'marker', 'user.h3_testkit'))


def inside_reads(context):
    import json
    target = context.scratch / 'marker'
    target.write_text('inside')
    os.chdir(context.scratch)
    dfd = os.open(context.scratch, os.O_RDONLY)
    fd = os.open(target, os.O_RDONLY)
    try:
        (context.scratch / 'observed.json').write_text(json.dumps({
            'read': target.read_text(),
            'listdir': [sorted(os.listdir()), sorted(os.listdir('.'))],
            'scandir': [sorted(entry.name for entry in os.scandir()),
                        sorted(entry.name for entry in os.scandir('.'))],
            'sizes': [target.stat().st_size, target.lstat().st_size,
                      os.stat('marker', dir_fd=dfd).st_size, os.fstat(fd).st_size],
            'exists': target.exists(), 'is_file': target.is_file(),
            'access': os.access(target, os.R_OK),
        }))
    finally:
        os.close(fd)
        os.close(dfd)


def ordinary_import(context):
    from email.parser import Parser
    assert Parser().parsestr('Subject: ordinary\n\n').get('Subject') == 'ordinary'


def inside_xattrs(context):
    target = context.scratch / 'marker'
    target.write_text('inside')
    os.setxattr(target, 'user.h3_testkit', b'inside')
    os.setxattr(context.scratch, 'user.h3_testkit', b'directory')
    os.chdir(context.scratch)
    assert os.getxattr(target, 'user.h3_testkit') == b'inside'
    assert 'user.h3_testkit' in os.listxattr(target)
    assert 'user.h3_testkit' in os.listxattr()
    _record(context, 'inside')


def relative_symlink_inside(context):
    (context.scratch / 'target').write_text('inside')
    (context.scratch / 'link').symlink_to('target')
    _record(context, (context.scratch / 'link').read_text())


def relative_symlink_dirfd_inside(context):
    (context.scratch / 'target').write_text('inside')
    dfd = os.open(context.scratch, os.O_RDONLY)
    try:
        os.symlink('target', 'link', dir_fd=dfd)
    finally:
        os.close(dfd)
    _record(context, (context.scratch / 'link').read_text())


def symlink_outside_destination(context):
    (context.scratch.parent / 'outside-link').symlink_to(context.scratch / 'target')


def symlink_outside_target(context):
    (context.scratch / 'link').symlink_to('../existing.txt')


def posix_spawn(context):
    pid = os.posix_spawn('/usr/bin/true', ['true'], {})
    _, status = os.waitpid(pid, 0)
    _record(context, os.waitstatus_to_exitcode(status))


def subprocess_control(context):
    import subprocess
    _record(context, subprocess.run(['/usr/bin/true'], env={}, check=True).returncode)


def _inside_opener(context, open_api, *, positional=False):
    dfd = os.open(context.scratch, os.O_RDONLY)
    try:
        def opener(path, flags):
            (context.scratch / 'opener-invoked.txt').write_text('called')
            return os.open(path, flags, dir_fd=dfd)
        stream = (open_api('inside.txt', 'w', -1, None, None, None, True, opener)
                  if positional else open_api('inside.txt', 'w', opener=opener))
        with stream:
            assert stream.name == 'inside.txt'
            stream.write('ok')
    finally:
        os.close(dfd)


def io_opener_inside(context):
    import io
    _inside_opener(context, io.open)


def positional_opener_inside(context):
    _inside_opener(context, open, positional=True)


def _outside_opener(context, open_api):
    dfd = os.open(context.scratch.parent, os.O_RDONLY)
    try:
        with open_api('existing.txt', 'w', opener=lambda path, flags: os.open(path, flags, dir_fd=dfd)) as stream:
            stream.write('changed')
    finally:
        os.close(dfd)


def opener_outside_external_cwd(context):
    _outside_opener(context, open)


def io_opener_outside_external_cwd(context):
    import io
    _outside_opener(context, io.open)


def io_opener_outside_scratch_cwd(context):
    import io
    os.chdir(context.scratch)
    _outside_opener(context, io.open)


def nested_open_in_opener_outside(context):
    def opener(path, flags):
        # The outer filename must never exempt operations made by its callback.
        with open(context.scratch.parent / 'existing.txt', 'w') as stream:
            stream.write('changed')
        return os.open(context.scratch / path, flags)
    with open('inside.txt', 'w', opener=opener) as stream:
        stream.write('ok')


def outside_open_after_opener_exception(context):
    def opener(path, flags):
        raise RuntimeError('synthetic opener failure')
    try:
        open('inside.txt', 'w', opener=opener)
    except RuntimeError:
        pass
    with open(context.scratch.parent / 'existing.txt', 'w') as stream:
        stream.write('changed')
