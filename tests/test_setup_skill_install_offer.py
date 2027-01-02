"""94-H: setup consumes the manual route, not an installer."""
import copy
import shlex
from pathlib import Path

import pytest

from astrid.core.generation import cli, preflight
from astrid.sdk.generation import GenerationFacade
from tests.core.generation.test_generate_targets_desktop import URL
from tests.core.generation.test_generate_targets_desktop import scenario as scenario  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("astrid/packs/setup/docs/SKILL.md", "docs/setup/SKILL.md")


@pytest.fixture(params=GUIDES)
def guide(request):
    text = (ROOT / request.param).read_text(encoding="utf-8")
    return text.split("## 4. Set up generation\n", 1)[1].split("\n## ", 1)[0]


def test_no_target_guide_is_not_an_installer(guide):
    branch = guide.split("**No target and no managed installer (Linux/CPU).**", 1)[1]
    branch = " ".join(branch.split("For a closed Desktop", 1)[0].split())
    for phrase in (
        "`ladder.stopped_at` is `installed`",
        "`no_install_found`",
        "`next_action.who=person`",
        "Astrid has no managed ComfyUI install for this route.",
        "manually install and start their own ComfyUI",
        "CPU mode on Linux without a GPU",
        "`available=false`",
        "do not run an installer or preview",
        "Wait until the person has started ComfyUI",
        "`then_argv` (`generate targets --placement auto`)",
        "never an install signal",
        "Attachment still needs its own consent",
    ):
        assert phrase in branch, phrase
    assert branch.index("knows an existing ComfyUI address") < branch.index("manually install")
    assert "check it explicitly as below before suggesting an install" in branch
    assert branch.index("Wait until") < branch.index("`then_argv`")
    for forbidden in ("engines install", "comfyui install", "machines claim", "curl ", "git clone"):
        assert forbidden not in guide, forbidden
    tail = " ".join(guide.split("**No local GPU or ComfyUI?**", 1)[1].split())
    assert "Lack of a GPU alone is not absence." in tail
    assert "for confirmed absence use the manual Linux/CPU route" in tail
    assert "not the managed engine instructions" in tail
    assert "not a setup fallback and not an automatic fallback to an earlier release" in tail
    assert "Never rent a RunPod GPU automatically." in tail
    # A6/C10: the shipped guidance carries no release-number claim at all.
    assert "Release" not in guide


def test_unavailable_managed_install_step_and_guide_carry_no_release_claim(
    guide, request, monkeypatch,
):
    """A6/C10: the refusal names the limitation, and the guide repeats it verbatim."""
    state, _ = request.getfixturevalue("scenario")
    state["installations"] = []
    state["servers"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: "linux")
    payload = GenerationFacade().targets()
    assert payload["status"] == "blocked"
    action = payload["next_action"]
    alternative = action["alternative"]
    assert alternative["available"] is False and alternative["kind"] == "separate_copy"
    limitation = "Astrid has no managed ComfyUI install for this route."
    assert alternative["step"].startswith(limitation)
    assert limitation in action["step"]
    assert "Release" not in action["step"] and "Release" not in alternative["step"]
    # The shipped guide both quotes the emitted limitation and names the same
    # recovery the code emits, so the two cannot drift apart.
    flat = " ".join(guide.split())
    assert limitation in flat
    assert "manually install and start your own ComfyUI" in alternative["step"]
    assert "manually install and start their own ComfyUI" in flat


def test_guide_matches_emitted_manual_action_and_recheck(
    guide, scenario, monkeypatch, generation_settings_store,
):
    state, _ = scenario
    state["installations"] = []
    state["servers"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: "linux")
    before = copy.deepcopy((generation_settings_store.documents, generation_settings_store.receipts))
    facade = GenerationFacade()
    payload = facade.targets()
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "installed"
    assert payload["ladder"]["rungs"][0]["reason"] == "no_install_found"
    action = payload["next_action"]
    assert action["who"] == "person" and action["argv"] is None
    assert action["alternative"]["available"] is False
    assert "requires_consent" not in action
    assert "Astrid has no managed ComfyUI install for this route." in action["step"]
    assert "CPU mode" in action["step"]
    assert " ".join(action["then_argv"][1:]) in guide
    parser = cli._parser()
    parsed = parser.parse_args(action["then_argv"][2:])
    assert parsed.modality == "targets" and parsed.placement == "auto"

    # The person starts an existing ComfyUI; both routes remain read-only.
    state["servers"] = [{"url": URL}]

    def probe(url, path):
        assert url == URL
        if path == "/system_stats":
            return {"system": {"comfyui_version": "0.8"}, "devices": []}
        assert path == "/object_info"
        return {"ExampleNode": {}}

    monkeypatch.setattr(preflight, "_comfy_get_json", probe)
    checked = facade.targets(placement=parsed.placement)
    assert checked["status"] == "ready"
    assert checked["target"]["endpoint"] == URL
    assert checked["next_action"]["requires_consent"] == "attach_existing"
    assert "On that yes, save the connection" in guide
    assert "Stop this route on refusal." in guide
    explicit = next(line for line in guide.splitlines()
                    if line.endswith("generate targets --placement URL"))
    argv = shlex.split(explicit)[2:]
    parsed = parser.parse_args([URL if arg == "URL" else arg for arg in argv])
    assert parsed.modality == "targets" and parsed.placement == URL
    transient = facade.targets(placement=parsed.placement)
    assert transient["status"] == "ready" and transient["next_action"] is None
    assert "An explicit URL recheck with no attach action is" in guide
    assert "transient: do not save it." in guide
    assert (generation_settings_store.documents, generation_settings_store.receipts) == before
