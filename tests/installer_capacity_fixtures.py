"""Synthetic receipt setup for existing tests exercising real installer staging.

Not release measurements. Keep the existing safety assertions and supply the
newly required manifest data explicitly rather than bypassing admission.
"""
from astrid.installer.capacity import DESTINATIONS, TARGETS, capacity_revision


def with_capacity(manifest, monkeypatch=None, tmp_path=None):
    if monkeypatch is not None:
        # Mocked uv processes cannot report the actual directory via the CLI.
        monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
        monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path / "uv-python"))
    manifest["capacity"] = {
        "schema_version": 1,
        "revision": capacity_revision(manifest),
        "targets": {
            target: {
                "evidence": {"url": "https://example.invalid/synthetic-capacity",
                             "sha256": "1" * 64, "method": "test fixture only"},
                "destinations": {
                    name: {"measured_peak_bytes": 100, "margin_bytes": 10, "peak_bytes": 110}
                    for name in DESTINATIONS
                },
            } for target in TARGETS
        },
    }
    return manifest
