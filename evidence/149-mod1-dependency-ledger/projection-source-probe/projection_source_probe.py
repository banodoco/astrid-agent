#!/usr/bin/env python3
"""Probe: does ``$defs.input_binding.source`` admit a ``projection`` source?

Plan 149 (Composable signals and modulation) · MOD-1 dependency ledger.

The MOD-1 card requires the ledger to record "the ``projection`` source that
``$defs.input_binding.source`` must gain" and to quote the allowed sources. This
probe discharges that with a passing/failing case per source branch instead of a
reading alone.

It validates a handful of candidate ``input_binding`` values against the
``$defs.input_binding`` definition of both known copies of the provider schema:

  * astrid-agent  ``astrid/packs/h3_av/extensions/points/provider.schema.json``
                  blob d2ab3e039c3200d12cf792971e1a13782c328b84 (1068 lines)
  * Steerable-Motion ``extensions/points/provider.schema.json``
                  blob b2ba1db186ccdb2f49423cbea8f3a81d2aeabf63 (1125 lines)

CPU-only, deterministic. Needs ``jsonschema``; recorded with jsonschema 4.26.0.

Usage::

    python3 projection_source_probe.py AGENT_SCHEMA SM_SCHEMA
"""
from __future__ import annotations

import json
import sys

import jsonschema

SHIPPED_SOURCES = ["model", "conditioning", "guider", "sampler", "latent",
                   "sigmas", "noise", "length"]

LOADER = {"repository": "https://example.invalid/nodes", "commit": "0" * 40,
          "class": "Loader", "input": "in", "output": "out"}

#: (label, value, expected to validate)
CASES = [
    ("value (constant scalar literal)", {"value": 0.5}, True),
    ("source=model (shipped enum member)", {"source": "model"}, True),
    ("source=length (shipped enum member)", {"source": "length"}, True),
    ("parameter (host parameter)", {"parameter": "strength", "index": 0}, True),
    ("audio_occurrence", {"audio_occurrence": "occ_chorus_2"}, True),
    ("admitted_asset + loader", {"admitted_asset": "curve", "expected_type": "CURVE",
                                 "loader": LOADER}, True),
    ("source=projection (the source MOD-5 must add)", {"source": "projection"}, False),
    ("projection object (the shape the plan wants)", {"projection": {"signal": "kick_events_v1"}}, False),
    ("source=signal (an alternative spelling)", {"source": "signal"}, False),
    ("unknown source", {"source": "wobble"}, False),
]


def load_definition(path):
    schema = json.loads(open(path, encoding="utf-8").read())
    definition = {"$ref": "#/$defs/input_binding", "$defs": schema["$defs"]}
    return schema, definition


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    failures = 0
    for label, path in (("astrid-agent", argv[1]), ("steerable-motion", argv[2])):
        schema, definition = load_definition(path)
        print(f"=== {label}: {path} ===")
        branch = schema["$defs"]["input_binding"]["oneOf"]
        print(f"input_binding branches: {len(branch)}")
        for index, option in enumerate(branch, 1):
            properties = sorted(option.get("properties", {}))
            print(f"  branch {index}: properties={properties} required={sorted(option.get('required', []))}")
            for name in properties:
                enum = option["properties"][name].get("enum")
                if enum:
                    print(f"      {name} enum = {enum}")
        print()
        validator = jsonschema.Draft202012Validator(definition)
        for case_label, value, expected in CASES:
            errors = sorted(validator.iter_errors(value), key=lambda e: list(e.path))
            ok = not errors
            status = "ACCEPTED" if ok else "REJECTED"
            verdict = "ok" if ok == expected else "MISMATCH"
            if verdict == "MISMATCH":
                failures += 1
            print(f"  [{status:>8}] {case_label}")
            if errors:
                print(f"             -> {errors[0].message}")
            print(f"             expected={'accepted' if expected else 'rejected'} ({verdict})")
        print()

    shipped = ", ".join(SHIPPED_SOURCES)
    print("Allowed sources today (both copies):", shipped)
    print("`projection` is absent from both: the enum has no such member and no branch")
    print("accepts a `projection` property, so a projection binding is rejected today.")
    print()
    if failures:
        print(f"PROBE FAILED: {failures} case(s) did not match expectation")
        return 1
    print("PROBE PASS: shipped branches accepted; `projection` and its spellings rejected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
