#!/usr/bin/env python3
"""Build the OH3-3 installed-path probe (`oh3-3-installed-probe.py`).

Embeds astrid-agent@e26129bf6 astrid/packs/h3_av/shared/{attention_broker,engine_facts,errors,request}.py
verbatim (base64) plus their sha256, so the Modal container runs the pinned product bytes and
re-checks each hash before import — the same embedding contract as `probe2-gpu-rerun/probe2r.py`.

Run:
    python3 evidence/oh3-3-installed/build.py            # writes the probe next to this file
    ~/.local/bin/omp-modal run evidence/oh3-3-installed/oh3-3-installed-probe.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import pathlib

PIN = "e26129bf6efb6562e458385f84fec5c5079556a4"
HERE = pathlib.Path(__file__).resolve().parent
SRC = pathlib.Path("/home/ec2-user/astrid/agent-work/astrid-agent/astrid/packs/h3_av/shared")
PA = pathlib.Path("/home/ec2-user/astrid/agent-work/astrid-agent/astrid/core/pack/provider_admission.py")
FILES = ["attention_broker.py", "engine_facts.py", "errors.py", "request.py"]

blobs = {}
manifest = {}
for name in FILES:
    raw = (SRC / name).read_bytes()
    blobs[name] = base64.b64encode(raw).decode()
    manifest[name] = hashlib.sha256(raw).hexdigest()
manifest["provider_admission.py"] = hashlib.sha256(PA.read_bytes()).hexdigest()

TEMPLATE = pathlib.Path(HERE / "probe_template.py").read_text()
src = (TEMPLATE
       .replace("@@PIN@@", PIN)
       .replace("@@BLOBS@@", json.dumps(blobs, sort_keys=True))
       .replace("@@MANIFEST@@", json.dumps(manifest, sort_keys=True)))
out = HERE / "oh3-3-installed-probe.py"
out.write_text(src)
print("wrote", out, len(src), "bytes")
print(json.dumps(manifest, indent=2))
