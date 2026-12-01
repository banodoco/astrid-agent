"""DIAGNOSTIC ONLY (not for merge): print normalized compile outputs for the request fixtures."""
import copy, hashlib, json, zipfile
from pathlib import Path

import tests.packs.h3_av.test_edit_inputs as t
from astrid.packs.h3_av.shared.compile import compile_preparation


def _dump(name, raw, tmp_path):
    root = tmp_path
    compile_preparation(t._prepare(raw, root), out_dir=root / "out")
    out = {"name": name, "digests": t._digests(root), "zip_members": {}}
    for p in sorted((root / "out").rglob("*.zip")):
        with zipfile.ZipFile(p) as z:
            out["zip_members"][p.name] = {i.filename: hashlib.sha256(z.read(i)).hexdigest() for i in sorted(z.infolist(), key=lambda i: i.filename)}
    out["compilation"] = json.loads((root / "out" / "compilation.json").read_text().replace(str(root), "<D>"))
    print("DIAG-JSON " + json.dumps(out, sort_keys=True))


def test_diag_watermark(tmp_path):
    _dump("watermark", t.WATERMARK, tmp_path)
# trailer fix
