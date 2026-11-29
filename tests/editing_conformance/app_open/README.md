# Preliminary App parser/loader probe

This is **incomplete**, not the Release 16 qualification harness or row 3 projection. It tests only a saved transcript refresh association and two parser mutations. The loader is seeded with its default empty config and registry, so this does not demonstrate that any clip opens. Other routes, native operations, deterministic media fixture, projection, timing and composition checks, network guard, and dependency negative preflights are not implemented.

From sibling checkouts, install App dependencies using `npm ci --legacy-peer-deps`, set up Agent with `bash scripts/worker-env/agent-setup.sh`, then run:

```sh
cd /home/user/codex/q5/astrid-agent
unshare -rn -- bash scripts/worker-env/agent-pytest.sh -q -rA tests/editing_conformance/test_agent_writes_open_in_app.py
```

The `.mts` bridge takes a path to a JSON object containing a `bundle` property and optionally App provider `config` and `registry` seeds. It calls the App's actual `parseTimelineBundle`, `InMemoryDataProvider`, and `loadTimelineJsonFromProvider`, printing loader JSON. The test uses the sibling `astrid-app` path: the worker pytest wrapper clears `ASTRID_APP_ROOT`. The bridge uses the App's `tsx` and `TSX_TSCONFIG_PATH` for aliases. The process must be isolated externally; this probe has no internal network guard. The output is not the versioned row 3 projection and must not be used for journey comparison.
