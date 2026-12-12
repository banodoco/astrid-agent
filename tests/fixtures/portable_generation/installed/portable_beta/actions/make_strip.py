"""Separately authored ordinary action: no H3 imports, patches or generation nodes."""
from pathlib import Path
import hashlib
import json
import struct
import zlib


def run():
    def chunk(kind, value):
        return struct.pack('>I', len(value)) + kind + value + struct.pack('>I', zlib.crc32(kind + value) & 0xffffffff)

    width = height = 64
    pixels = (b'\x00' + bytes((140, 90, 30)) * width) * height
    image = (b'\x89PNG\r\n\x1a\n'
             + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
             + chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b''))
    output = Path('outputs/strip.png')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(image)
    receipt = {'schema_version': 1, 'kind': 'portable_beta_strip', 'inputs': {},
               'created': '2026-12-12T00:00:00Z', 'warnings': [],
               'outputs': [{'name': 'image', 'path': output.name, 'type': 'file',
                            'content_hash': 'sha256:' + hashlib.sha256(image).hexdigest(),
                            'bytes': len(image), 'media_type': 'image/png', 'is_primary': True}]}
    (output.parent / 'manifest.json').write_text(json.dumps(receipt, sort_keys=True))
    return {'image': output.name}
