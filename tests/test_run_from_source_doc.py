"""run-from-source.md must give the Runtime the chat service declaration.

Chat is a Runtime-supervised service: the Runtime starts it only when the source
profile names a services declaration, and the editor's `--acp` flag starts nothing.
"""
from pathlib import Path

DOC = (Path(__file__).resolve().parents[1] / "docs/setup/run-from-source.md").read_text(encoding="utf-8")


def test_runtime_start_declares_services_in_the_manifest_first():
    declare = DOC.index("python -m astrid.services declare")
    manifest = DOC.index('"service_declaration"')
    create = DOC.index("python -m astrid_runtime workspace create")
    run = DOC.index("python -m astrid_runtime run")
    assert declare < manifest < create < run


def test_editor_step_does_not_claim_acp_flag_enables_chat():
    editor = DOC[DOC.index("## 5. Run the editor from source"):]
    assert "turns it on" not in editor
    assert "Without `--acp`" not in editor


def test_editor_step_matches_the_runtime_hosted_origin_off():
    # Step 3 starts the Runtime with --hosted-origin off (no browser door). The editor
    # launcher refuses to attach to a Runtime without a door unless it is told the
    # hosted origin is off too.
    assert "--hosted-origin off" in DOC[:DOC.index("## 5. Run the editor from source")]
    editor = DOC[DOC.index("## 5. Run the editor from source"):]
    assert "ASTRID_APP_LOOPBACK_ORIGIN=off" in editor
