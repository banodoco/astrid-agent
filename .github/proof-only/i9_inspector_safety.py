"""Proof-only marker retention and exact statement checks; no product I/O."""
import hashlib
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024
ESCAPE = re.compile(rb'\\(?:u00[0-7][0-9a-fA-F]|x[0-7][0-9a-fA-F]|[\\/"nrt])|%[0-7][0-9a-fA-F]|&#(?:x[0-9a-fA-F]{1,2}|[0-9]{1,3});', re.I)
UUID = rb'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
ENDPOINT = rb'ws://127\.0\.0\.1:9229/' + UUID + rb'(?![a-z0-9_/?#%&=.-])'
KNOWN = re.compile(rb'Debugger (?:listening|ending) on ' + ENDPOINT + rb'|For help, see: https://nodejs\.org/en/docs/inspector(?![a-z0-9_/?#%&=.-])|Debugger attached\.(?![a-z0-9_])|Waiting for the debugger to disconnect\.\.\.(?![a-z0-9_])|' + ENDPOINT, re.I)
SUSPECT = re.compile(rb'debugger|inspector|--inspect|devtools\s+listening|wss?\s*:\s*/\s*/[^\s"\x00]{0,512}(?::9229\b|/' + UUID + rb')|(?:localhost|127\.0\.0\.1|\[::1\]):9229\b', re.I)
REPLACEMENT = b'[diagnostic notice omitted]'

class Unsafe(Exception):
    """Never include the offending bytes in the exception or output."""


def decode_token(token):
    if token.startswith(b'\\'):
        t = token[1:]
        if t[:1].lower() in (b'u', b'x'):
            return bytes([int(t[1:], 16)])
        return {b'n': b'\n', b'r': b'\r', b't': b'\t'}.get(t, t)
    if token.startswith(b'%'):
        return bytes([int(token[1:], 16)])
    t = token[2:-1]
    n = int(t[1:], 16) if t[:1].lower() == b'x' else int(t)
    return bytes([n]) if n < 128 else token


def canonical(data):
    """Recursive ASCII escape decoding, with each byte mapped to raw offsets.

    This is only a recognition view; unrelated raw bytes are never rewritten.
    Sparse map: unchanged bytes are represented by their contiguous raw range.
    """
    view = data
    spans = None
    for _ in range(16):
        matches = [m for m in ESCAPE.finditer(view) if decode_token(m.group()) != m.group()]
        if not matches:
            return view, spans
        # Escaped text is bounded separately to avoid per-byte map memory blowup.
        if len(view) > 2 * 1024 * 1024:
            raise Unsafe()
        if spans is None:
            spans = [(i, i+1) for i in range(len(view))]
        parts, mapped, end = [], [], 0
        for m in matches:
            a, b = m.span()
            parts.extend((view[end:a], decode_token(m.group())))
            mapped.extend(spans[end:a])
            mapped.append((spans[a][0], spans[b-1][1]))
            end = b
        parts.append(view[end:]); mapped.extend(spans[end:])
        view, spans = b''.join(parts), mapped
    raise Unsafe()


def residual(data):
    view, _ = canonical(data)
    # Detect NUL-padded/UTF-16/32 marker forms conservatively; do not corrupt
    # an unknown binary encoding to redact it. Unknown forms block retention.
    return any(SUSPECT.search(v) for v in (data, view, data.replace(b'\0', b''), view.replace(b'\0', b'')))


def sanitize(data):
    if len(data) > MAX_BYTES:
        raise Unsafe()
    view, spans = canonical(data)
    ranges = []
    for match in KNOWN.finditer(view):
        a, b = match.span()
        ranges.append((spans[a][0], spans[b-1][1]) if spans else (a,b))
    result, end = [], 0
    for a,b in ranges:
        if a < end:
            raise Unsafe()
        result.extend((data[end:a], REPLACEMENT)); end = b
    result.append(data[end:])
    clean = b''.join(result)
    if residual(clean):
        raise Unsafe()
    return clean


def bounded_read(f):
    data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise Unsafe()
    return data


def regular(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise Unsafe()


def files(root):
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise Unsafe()
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=lambda _: (_ for _ in ()).throw(Unsafe())):
        for name in sorted(dirs + names):
            path = Path(directory) / name
            if residual(os.fsencode(name)):
                raise Unsafe()
            if name in dirs:
                if not stat.S_ISDIR(path.lstat().st_mode):
                    raise Unsafe()
            else:
                regular(path)
                yield path


def clean_tree(root):
    # Scan all regular files, including hidden/nested files and binary bytes.
    # Unknown marker anywhere refuses the entire upload. Second pass verifies
    # the complete post-redaction tree, not merely files that were changed.
    for path in files(root):
        with path.open('rb') as f:
            raw = bounded_read(f)
        clean = sanitize(raw)
        if clean != raw:
            path.write_bytes(clean)
    verify_tree(root)


def verify_tree(root):
    for path in files(root):
        with path.open('rb') as f:
            if residual(bounded_read(f)):
                raise Unsafe()


def clean_stream(source, sink, receipt):
    # Buffer before emitting any bytes: chunk-split or nested unknown markers
    # cannot be leaked to Actions logs. Pending is set by the shell first.
    receipt.write_text('pending\n')
    # Drain to EOF even on overflow so the child can still finish its refusal,
    # cleanup and audit. Never emit a partial or unverified stream.
    data = bytearray()
    overflow = False
    while True:
        chunk = source.read(64 * 1024)
        if not chunk:
            break
        if len(data) + len(chunk) > MAX_BYTES:
            overflow = True
            data.clear()
        if not overflow:
            data.extend(chunk)
    if overflow:
        raise Unsafe()
    clean = sanitize(bytes(data))
    sink.write(clean); sink.flush()
    receipt.write_text('clean\n')


def refusal_location(source, marker, script_id):
    if source.count(marker) != 1:
        raise Unsafe()
    statement = re.compile(r'''\bthrow\s+new\s+Error\(\s*(['"])''' + re.escape(marker) + r'''\1\s*\)\s*;''')
    matches = list(statement.finditer(source))
    if len(matches) != 1:
        raise Unsafe()
    match = matches[0]
    prefix = source[:match.start()]
    # CDP columns count UTF-16 code units, not Python code points.
    if '\u2028' in prefix or '\u2029' in prefix or '\r' in prefix.replace('\r\n', ''):
        raise Unsafe()
    line, tail = prefix.count('\n'), prefix.rsplit('\n',1)[-1]
    location = {'scriptId': script_id, 'lineNumber': line, 'columnNumber': len(tail.encode('utf-16-le'))//2}
    return location, hashlib.sha256(match.group().encode('utf-8')).hexdigest()


def require_location(expected, actual):
    if not isinstance(actual, dict) or any(type(actual.get(k)) is not type(v) or actual.get(k) != v for k,v in expected.items()):
        raise Unsafe()


def require_pause(expected, breakpoint_id, paused):
    if paused.get('hitBreakpoints') != [breakpoint_id]:
        raise Unsafe()
    frames = paused.get('callFrames')
    if not isinstance(frames, list) or not frames:
        raise Unsafe()
    require_location(expected, frames[0].get('location'))
    return frames[0]['callFrameId']


def selftest():
    import io,json
    def rejects(fn):
        try: fn()
        except Unsafe: return
        raise AssertionError('unsafe negative accepted')
    endpoint = b'ws://127.0.0.1:9229/01234567-89ab-cdef-0123-456789abcdef'
    actual = b'Debugger listening on ' + endpoint + b'\nFor help, see: https://nodejs.org/en/docs/inspector\nDebugger attached.\nWaiting for the debugger to disconnect...\n'
    escaped = actual.replace(b'/', b'\\/').replace(b'\n', b'\\n')
    nested = escaped.replace(b'\\', b'\\\\')
    hexed = actual.replace(b'Debugger', b'\\u0044ebugger').replace(b'ws:', b'ws\\x3a')
    for value in (actual, escaped, nested, hexed, actual.replace(b' ', b'%20'), actual.replace(b'/', b'&#47;')):
        assert not residual(sanitize(b'prefix '+value+b' suffix'))
        assert sanitize(b'prefix '+value+b' suffix').startswith(b'prefix ')
    jsoned=json.dumps({'message':actual.decode()}).encode(); assert json.loads(sanitize(jsoned))['message'].count('[diagnostic notice omitted]')==4
    double=json.dumps(jsoned.decode()).encode(); assert json.loads(json.loads(sanitize(double)))['message'].count('[diagnostic notice omitted]')==4
    for value in (b'Debugger listening on ws://localhost:9229/nope', b'unknown inspector banner', b'\\u0069nspector unknown', b'Debugger attached. unknown debugger', b'--inspect-brk', b'ws://127.0.0.1:9229/not-a-uuid', endpoint+b'?unknown=1', b'Debugger attached.extra', nested+b'\\u0069nspector unknown', 'Debugger attached.'.encode('utf-16-le')):
        rejects(lambda value=value: sanitize(value))
    assert sanitize(b'raw refusal\x00\xff unchanged') == b'raw refusal\x00\xff unchanged'
    with tempfile.TemporaryDirectory() as t:
        root=Path(t); (root/'nested').mkdir(); (root/'nested'/'raw.bin').write_bytes(b'\xff'+actual); (root/'.hidden').write_bytes(nested)
        rejects(lambda: verify_tree(root))
        clean_tree(root); verify_tree(root)
        (root/'nested'/'unknown').write_bytes(b'unknown inspector marker'); rejects(lambda: clean_tree(root)); (root/'nested'/'unknown').unlink()
        (root/'nested'/'link').symlink_to(root/'.hidden'); rejects(lambda: clean_tree(root)); (root/'nested'/'link').unlink()
        receipt=root/'state'; sink=io.BytesIO(); clean_stream(io.BytesIO(actual),sink,receipt); assert receipt.read_text()=='clean\n' and not residual(sink.getvalue())
        sink=io.BytesIO(); rejects(lambda: clean_stream(io.BytesIO(actual+b' unknown inspector marker'),sink,receipt)); assert not sink.getvalue() and receipt.read_text()=='pending\n'
        class Split(io.BytesIO):
            def read(self, n=-1): return super().read(min(n, 3))
        sink=io.BytesIO(); clean_stream(Split(actual),sink,receipt); assert not residual(sink.getvalue()) and receipt.read_text()=='clean\n'
        # Exercise overflow without allocating 64 MiB: drain, emit nothing, hold upload.
        global MAX_BYTES
        original_limit=MAX_BYTES
        try:
            MAX_BYTES=8
            source=Split(b'0123456789abcdef'); sink=io.BytesIO()
            rejects(lambda: clean_stream(source,sink,receipt))
            assert source.tell()==16 and not sink.getvalue() and receipt.read_text()=='pending\n'
        finally:
            MAX_BYTES=original_limit
    marker='Unexpected Remotion PCM/AAC stitch command; refusing an uncorrected MP4'
    loc, digest=refusal_location('const a="😀"; if(b){throw new Error("'+marker+'");} after();',marker,'1')
    assert loc['columnNumber']==20 and len(digest)==64,loc
    require_location(loc,dict(loc))
    shifted=loc|{'columnNumber':loc['columnNumber']+1}
    rejects(lambda: require_location(loc,shifted))
    rejects(lambda: require_location(loc,loc|{'scriptId':'2'}))
    rejects(lambda: refusal_location('log("'+marker+'");',marker,'1'))
    pause={'hitBreakpoints':['bp'],'callFrames':[{'location':loc,'callFrameId':'frame'}]}
    assert require_pause(loc,'bp',pause)=='frame'
    rejects(lambda: require_pause(loc,'bp',pause|{'callFrames':[{'location':shifted,'callFrameId':'frame'}]}))
    rejects(lambda: require_pause(loc,'bp',pause|{'hitBreakpoints':['other']}))
    print('proof-only safety synthetic controls passed')


if __name__ == '__main__':
    try:
        mode,*args=sys.argv[1:]
        if mode=='selftest': selftest()
        elif mode=='tree': clean_tree(Path(args[0]))
        elif mode=='verify': verify_tree(Path(args[0]))
        elif mode=='stream': clean_stream(sys.stdin.buffer,sys.stdout.buffer,Path(args[0]))
        else: raise Unsafe()
    except (Exception, KeyboardInterrupt):
        print('proof-only safety gate refused',file=sys.stderr)
        sys.exit(1)
