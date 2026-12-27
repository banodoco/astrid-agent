# Provenance

- **Guide:** `docs/packs/workflows-point.md`, frozen by PG17-2 at commit
  `28e226f75fcb32897ea7b2c02f66ee4c738fc4b0` (`PG17-2 (17)`).
- **Author:** `timeline-format-17-PG17-3-1`, an independent author separate from
  the PG17-1 and PG17-2 authors. Authored from the frozen guide, not copied from
  the in-test fixtures in `tests/core/generation/test_portable_video_tool.py`.
- **Undeclared prerequisites:** none. The pack depends only on the public
  `vibecomfy.workflows`, `generation.grouped_entries` and `generation.defaults`
  points and on Plan 12 W4's public `wan2gp.generate_video` entry. It imports no
  Astrid module and no private symbol, and it never edits the host. Its ComfyUI
  graph is stored as a bare API graph, the shape the pinned VibeComfy (`d9cdf4dd`)
  loads directly (R1.4); no test-side patch stands in for the loader.
