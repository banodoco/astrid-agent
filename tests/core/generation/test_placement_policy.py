"""Plan 32/133 · Bug #3: one authoritative ``max_lifetime_s``, from the CLI request to the policy.

``astrid generate --approval-ref/--max-lifetime`` builds exactly the mapping ``_machine_policy``
turns into the job policy, so the bound the host approves is the bound the worker digest covers.
An omitted bound stays omitted through resolution; a malformed one is refused before Runtime.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.contracts.errors import AstridError
from astrid.core.execution.machine_run import MachineRunError
from astrid.core.generation import cli_shared, placement as placements
from astrid.core.generation.placement import Placement, PlacementPolicy
from astrid.packs.generation.extensions.points.machine_protocol import (
    DEFAULT_MAX_LIFETIME_S,
    MAX_LIFETIME_S,
    declared_lifetime,
)
from astrid.sdk.generation import (
    GenerationFacade,
    GenerationInputError,
    _admit_generation_placement,
    _machine_policy,
)
from tests.core.generation.test_placement_refused import OfflineApprover
from tests.core.generation.test_runpod_engine_selection import NoPodClient, burst_pack  # noqa: F401

REFERENCE = "a" * 64
MACHINE_REF = "cloud_tools.burst@1.0.0#d95b465c899c"


def _config(tmp_path, text=""):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def _admitted(*, lifecycle="per_call", paid=True, policy=None, approval_ref=None):
    """The one admitted placement and identity ``_machine_policy`` reads."""
    return SimpleNamespace(
        placement=Placement(kind="burst", policy=policy or PlacementPolicy()),
        identity={"machine_ref": MACHINE_REF, "pack_digest": "b" * 64,
                  "lifecycle": lifecycle, "paid": paid},
        approval_ref=approval_ref, runpod=False, check_policy=lambda policy: None,
    )


def test_an_omitted_bound_stays_omitted(tmp_path):
    assert PlacementPolicy().as_mapping() == {"gpu_types": []}
    assert PlacementPolicy.from_mapping({}).requested_max_lifetime_s is None
    declared = PlacementPolicy.from_mapping({"max_lifetime_s": 30})
    assert (declared.max_lifetime_s, declared.requested_max_lifetime_s) == (30.0, 30.0)
    assert declared.as_mapping() == {"gpu_types": [], "max_lifetime_s": 30.0}
    # Resolution never invents one: only a request or setting that supplied a bound keeps it.
    path = _config(tmp_path)
    assert placements.resolve_placement({"kind": "burst"}, path=path).as_mapping()["policy"] == {
        "gpu_types": []}
    bounded = placements.resolve_placement(
        {"kind": "burst", "policy": {"max_lifetime_s": 45}}, path=path)
    assert bounded.as_mapping()["policy"] == {"gpu_types": [], "max_lifetime_s": 45.0}
    assert bounded.policy.requested_max_lifetime_s == 45.0


@pytest.mark.parametrize("unusable", [True, False, 0, -1, float("nan"), float("inf"), "600", [], {}])
def test_an_unusable_declared_bound_is_refused(unusable):
    with pytest.raises(AstridError, match=MAX_LIFETIME_S):
        PlacementPolicy.from_mapping({MAX_LIFETIME_S: unusable})


def test_the_declared_bound_refuses_an_omitted_or_malformed_declaration():
    for missing in ({}, {MAX_LIFETIME_S: None}):
        with pytest.raises(MachineRunError, match=MAX_LIFETIME_S):
            declared_lifetime(missing)
    assert declared_lifetime({MAX_LIFETIME_S: 30}) == 30.0
    assert declared_lifetime({MAX_LIFETIME_S: 30.5}) == 30.5
    for unusable in (True, 0, -1, float("nan"), float("inf"), "600"):
        with pytest.raises(MachineRunError, match=MAX_LIFETIME_S):
            declared_lifetime({MAX_LIFETIME_S: unusable})


def test_a_per_call_policy_always_carries_exactly_one_bound():
    assert _machine_policy(_admitted(), engine="comfyui", consent=())[MAX_LIFETIME_S] == DEFAULT_MAX_LIFETIME_S
    requested = _admitted(policy=PlacementPolicy.from_mapping({MAX_LIFETIME_S: 45}))
    assert _machine_policy(requested, engine="comfyui", consent=())[MAX_LIFETIME_S] == 45.0
    # A retained machine's lease has no call to bound.
    retained = _machine_policy(_admitted(lifecycle="retained"), engine="comfyui", consent=())
    assert MAX_LIFETIME_S not in retained


def test_the_bound_is_inside_the_approved_request():
    policy = {"kind": "burst", "engine": "comfyui", "lifecycle": "per_call", "paid": True,
              "machine_ref": MACHINE_REF, "pack_digest": "b" * 64}
    files = {"python": "a" * 64, "companion": "b" * 64, "source": "c" * 64}
    digests = {placements.paid_request_sha256(policy={**policy, MAX_LIFETIME_S: bound}, metadata={},
                                              files=files, execution={}, build_commitment=None)
               for bound in (30, 60, DEFAULT_MAX_LIFETIME_S)}
    assert len(digests) == 3


@pytest.mark.parametrize("selector", [None, "auto", "managed", "local", "http://127.0.0.1:8188", "burst"])
def test_a_bare_request_is_the_selector_alone(selector):
    assert cli_shared.placement_request(selector) == placements.request_from_selector(selector)


def test_an_approval_rides_beside_an_explicit_machine_kind():
    assert cli_shared.placement_request("burst", REFERENCE) == {"kind": "burst", "approval_ref": REFERENCE}
    for automatic in (None, "auto"):
        with pytest.raises(ValueError, match="explicit --placement machine kind"):
            cli_shared.placement_request(automatic, REFERENCE)


@pytest.mark.parametrize("reference", ["", "a" * 63, "A" * 64, "sha256:" + "a" * 64, 7])
def test_an_unusable_approval_reference_is_a_usage_error(reference):
    with pytest.raises((TypeError, ValueError)):
        cli_shared.placement_request("burst", approval_ref=reference)


@pytest.mark.parametrize("unusable", [True, False, 0, -1, float("nan"), float("inf"), "600"])
def test_an_unusable_bound_is_a_usage_error(unusable):
    with pytest.raises(ValueError, match="--max-lifetime"):
        cli_shared.placement_request("burst", max_lifetime_s=unusable)

def test_the_request_carries_the_bound_into_the_placement_policy(tmp_path):
    request = cli_shared.placement_request("burst", REFERENCE, 45)
    assert request == {"kind": "burst", "approval_ref": REFERENCE, "policy": {"max_lifetime_s": 45.0}}
    # The approval rides beside the placement, which resolution never sees; the bound is in the policy.
    resolved = placements.resolve_placement(
        {key: value for key, value in request.items() if key != "approval_ref"}, path=_config(tmp_path))
    assert resolved.policy.requested_max_lifetime_s == 45.0
    assert resolved.as_mapping()["policy"][MAX_LIFETIME_S] == 45.0


def test_an_unpaid_machine_refuses_a_paid_approval(burst_pack):  # noqa: F811
    with pytest.raises(GenerationInputError, match="does not accept a paid call approval"):
        _admit_generation_placement({"kind": "burst", "approval_ref": REFERENCE}, dry_run=True)


def test_requirements_preview_admits_every_registered_machine_kind(burst_pack):  # noqa: F811
    """A read-only preview admits RunPod, Modal and any other registered machine kind.

    The preview is not a RunPod-only reader: ``_placement`` resolves the selected
    kind through the one SDK admission, so a registered ``generation.machine``
    contribution (here ``burst``) is admitted, while an unknown kind is refused.
    """
    from astrid.core.generation import requirements

    assert requirements._placement("burst").kind == "burst"
    assert requirements.selected_target("burst")["placement_class"] in ("burst", "local")
    with pytest.raises(AstridError, match="unknown placement kind"):
        requirements._placement("bogus")


def _workflow_cli(monkeypatch, calls):
    """Capture every placement the workflow command hands to the facade."""
    from astrid.core.generation import cli

    monkeypatch.setattr(cli, "_generate_facade", lambda: SimpleNamespace(
        workflow=lambda **kwargs: calls.append(kwargs) or {"ok": True}))


def test_workflow_threads_the_approval_and_bound_into_the_placement(monkeypatch):
    from astrid.core.generation import cli

    calls = []
    _workflow_cli(monkeypatch, calls)
    monkeypatch.setattr(cli, "_open_client", lambda: nullcontext("runtime-client"))
    argv = ["workflow", "workflow.json", "--placement", "burst",
            "--approval-ref", REFERENCE, "--max-lifetime", "45", "--no-wait"]
    assert cli.main(argv) == 0
    assert calls[0]["placement"] == {
        "kind": "burst", "approval_ref": REFERENCE, "policy": {"max_lifetime_s": 45.0}}


def test_workflow_without_an_approval_runs_the_plain_placement(monkeypatch):
    from astrid.core.generation import cli, placement

    monkeypatch.setattr(placement, "_runpod_leases", lambda kind: [
        {"machine": "machine-1", "id": "machine-1", "state": "idle", "live": True,
         "release_at": 4102444800.0}])
    calls = []
    _workflow_cli(monkeypatch, calls)
    monkeypatch.setattr(cli, "_open_client", lambda: nullcontext("runtime-client"))
    assert cli.main(["workflow", "workflow.json", "--placement", "runpod", "--no-wait"]) == 0
    # The runpod preflight dry run and the run both carry the same request mapping.
    assert calls[0]["placement"] == {"kind": "runpod"}
    assert calls[-1]["placement"] == {"kind": "runpod"}


def test_workflow_auto_keeps_the_target_route(monkeypatch):
    from astrid.core.generation import cli

    calls = []
    _workflow_cli(monkeypatch, calls)
    monkeypatch.setattr(cli, "_open_client", lambda: nullcontext("runtime-client"))
    assert cli.main(["workflow", "workflow.json", "--no-wait"]) == 0
    # ``auto`` is never collapsed to ``None``: the facade still resolves the saved default.
    assert calls[0]["placement"] == "auto"


@pytest.mark.parametrize("flag,value", [("--approval-ref", "short"), ("--max-lifetime", "-1")])
def test_workflow_unusable_paid_options_are_usage_errors(monkeypatch, flag, value):
    from astrid.core.generation import cli

    monkeypatch.setattr(cli, "_generate_facade",
                        lambda: pytest.fail("an unusable paid option reached the facade"))
    monkeypatch.setattr(cli, "_open_client", lambda: pytest.fail("an unusable paid option opened Runtime"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["workflow", "workflow.json", "--placement", "burst", flag, value])
    assert exc.value.code == 2


@pytest.fixture
def modal_pack(tmp_path, monkeypatch):
    """A registered non-RunPod ``generation.machine`` kind named ``modal``.

    Modal is an installed pack, not a built-in, so the preview can only admit
    it through the one SDK admission path -- exactly like RunPod.
    """
    root = tmp_path / "modal_tools"
    folder = root / "extensions/generation.machine"
    folder.mkdir(parents=True)
    (root / "pack.yaml").write_text(
        "schema_version: 3\nid: modal_tools\nname: Modal tools\nversion: 1.0.0\n"
        "pack_api: '2.0'\ndocumentation: {kind: none, reason: Test fixture.}\n"
        "resources:\n  - {kind: extension, path: extensions/generation.machine/modal.yaml}\n"
        "  - {kind: implementation, path: extensions/generation.machine/machine.py}\n")
    (folder / "modal.yaml").write_text(
        "api: 2\nsummary: Run one Modal call\nexample: test\neffects: edit\n"
        "entry: machine.py:MACHINE\nlifecycle: per_call\npaid: false\n")
    (folder / "machine.py").write_text("""
class Provider:
    def validate_policy(self, policy):
        assert policy['kind'] == 'modal'
    def binding(self, *, pack_roots, holds, credentials, environ): raise AssertionError
    def for_host(self, adapter): raise AssertionError
    def submit(self, job, *, cancelled, before_paid_call=None): raise AssertionError
    def recover(self, attempt): raise AssertionError
    def describe(self, call_id): raise AssertionError
    def poll(self, call_id): raise AssertionError
    def cancel(self, call_id): raise AssertionError
    def fetch(self, call_id, destination): raise AssertionError
MACHINE = Provider()
""")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(tmp_path))
    return root


def test_the_preview_names_a_registered_remote_machine_kind():
    """A Modal placement is remote, never the local managed engine."""
    from astrid.core.generation import requirements

    target = requirements.selected_target("modal")
    assert target["placement_class"] == "modal"
    assert target["location"] == "remote"
    assert target["owner"] is None and target["machine"] is None
    assert target["root"] is None and target["models_root"] is None


def test_then_argv_preserves_the_selected_machine_kind():
    """The recheck keeps ``--placement modal``; it never rewrites it to managed."""
    from astrid.core.generation import requirements

    args = SimpleNamespace(add=[], add_model=[], consent=[], placement="modal")
    value = {"target": requirements.selected_target("modal"), "requirements": [],
             "gaps": [{"code": "model_source_unknown", "state": "unknown",
                       "who": "human", "requirement": None}]}
    issues, fixes = requirements._readiness(value, args, "workflow.json")
    assert issues[0]["code"] == "unknown_input"
    assert fixes[0]["who"] == "human"
    assert fixes[0]["instruction"]["then_argv"][:6] == [
        "astrid", "generate", "requirements", "workflow.json", "--placement", "modal"]


def test_an_unresolved_gap_names_its_node_class_and_model_file():
    """A person reads the node class or model file, not just a code and state.

    ``details`` stays the exact ``{"gap", "state"}`` pair the WS-9 transport
    contract tests, so the readable name rides on ``message`` alone.
    """
    from astrid.core.generation import requirements

    args = SimpleNamespace(add=[], add_model=[], consent=[], placement="managed")
    value = {"target": {"placement_class": "local", "location": "local", "owner": "astrid"},
             "requirements": [
                 {"id": "model:0123456789abcdef0123", "kind": "model",
                  "model": {"name": "h3_vae.safetensors"},
                  "destination": "/models/vae/h3_vae.safetensors"}],
             "gaps": [
                 {"code": "node_class_unresolved", "state": "unknown", "who": "agent",
                  "requirement": "ModelPatchLoader"},
                 {"code": "model_source_unknown", "state": "unknown", "who": "human",
                  "requirement": "model:0123456789abcdef0123"}]}
    issues, _fixes = requirements._readiness(value, args, "workflow.json")
    messages = [issue["message"] for issue in issues]
    assert "node_class_unresolved: unknown (ModelPatchLoader)" in messages
    assert ("model_source_unknown: unknown "
            "(h3_vae.safetensors -> /models/vae/h3_vae.safetensors)") in messages
    for issue, gap in zip(issues, value["gaps"]):
        assert issue["details"] == {"gap": gap, "state": gap["state"]}


def _paid_quote(burst_pack, **options):  # noqa: F811
    """The one standalone paid quote: a dry run with no approval and a real request digest."""
    manifest = burst_pack / "extensions/generation.machine/burst.yaml"
    manifest.write_text(manifest.read_text().replace("paid: false", "paid: true"))
    client = NoPodClient()
    readiness = GenerationFacade().image(placement="burst", entry="z-image", prompt="a boat",
                                         project="project", client=client, wait=False,
                                         dry_run=True, **options)
    assert not client.calls
    return readiness


def test_a_paid_quote_exposes_the_inputs_its_digest_covers(burst_pack):  # noqa: F811
    """The quote and the submission must agree on every input, not just the caller's own."""
    target = _paid_quote(burst_pack)["target"]
    bound = target["bound_inputs"]
    assert bound["prompt"] == "a boat"
    assert type(bound["seed"]) is int
    assert target["request_sha256"] and target["provider_binding"]


def test_a_rolled_seed_quote_hands_back_the_pin_that_reproduces_it(burst_pack):  # noqa: F811
    """A fresh seed is rolled per quote, so the quote itself must name the pin."""
    readiness = _paid_quote(burst_pack)
    seed = readiness["target"]["bound_inputs"]["seed"]
    fix = readiness["fixes"][0]
    assert fix["scope"] == "read_only"
    assert fix["details"]["seed"] == seed
    assert fix["details"]["then_argv"][-3:] == ["--dry-run", "--input", f"seed={seed}"]
    assert f"--input seed={seed}" in fix["details"]["action"]


def test_a_supplied_seed_needs_no_replay_pin(burst_pack):  # noqa: F811
    """An explicit seed is already reproducible; the quote adds no next step."""
    readiness = _paid_quote(burst_pack, seed=41)
    assert readiness["target"]["bound_inputs"]["seed"] == 41
    assert readiness["fixes"] == []


def test_a_host_paid_refusal_names_the_dimension_that_disagreed(tmp_path, monkeypatch):
    """The host says which approved field differs; 'account, project, provider' is not actionable."""
    from astrid.core.execution import generic_host, machine_host
    from astrid.core.execution.host_errors import HostError
    from astrid.core.execution.machine_run import MachineAttempt

    reference = OfflineApprover(tmp_path, monkeypatch).issue()
    monkeypatch.setattr(placements, "paid_request_sha256", lambda **kwargs: "f" * 64)
    monkeypatch.setattr(generic_host, "_admitted_task_spec", lambda task_data: {})

    def refusal(**changes):
        identity = {"account_id": "account", "project_id": "project", "provider_binding": "a" * 64}
        identity.update(changes)
        attempt = MachineAttempt(task_id="task", attempt_id="attempt", approval_sha256="c" * 64,
                                 fence=1, **identity)
        job = SimpleNamespace(policy={"approval_ref": reference},
                              inputs={"python": "sha256:" + "d" * 64}, files=("python",),
                              input_identity={"python": "sha256:" + "d" * 64},
                              require_attempt=lambda: attempt)
        with pytest.raises(HostError) as excinfo:
            machine_host._check_paid_job(job, {}, {"model": "z-image", "mode": "t2i"})
        return str(excinfo.value)

    assert refusal(account_id="other") == "paid execution differs from the approved provider account"
    assert refusal(project_id="other") == "paid execution differs from the approved project"
    assert refusal(provider_binding="e" * 64) == (
        "paid execution differs from the approved machine/pack binding")
    assert refusal() == (
        "paid execution differs from the approved build or inputs "
        "(hint: ensure all inputs including --input seed=<N> and input file contents "
        "match the quoted dry-run)")


def test_a_paid_key_refusal_names_the_project_or_the_inputs(tmp_path, monkeypatch):
    """The SDK splits the same refusal before the private approval is ever read for submission."""
    from astrid.sdk import invocation
    from astrid.sdk.exceptions import CapabilityValidationError

    reference = OfflineApprover(tmp_path, monkeypatch).issue()
    monkeypatch.setattr(invocation, "_paid_machine_request", lambda *args, **kwargs: "f" * 64)
    policy = {"approval_ref": reference}
    with pytest.raises(CapabilityValidationError, match="differs from the approved project"):
        invocation._paid_machine_key(policy, project="other", inputs={}, metadata={},
                                     authority=None, idempotency_key=None)
    with pytest.raises(CapabilityValidationError, match="differs from the approved build or inputs"):
        invocation._paid_machine_key(policy, project="project", inputs={}, metadata={},
                                     authority=None, idempotency_key=None)


def _deferred_target(tmp_path, monkeypatch, entry, placement):
    from astrid.core.generation import entries
    from astrid.core.generation.preflight import GenerationReadinessError

    workflow = SimpleNamespace(inputs={}, nodes={}, edges=(), metadata={}, outputs=())
    monkeypatch.setattr(entries, "_deferred_missing_node_classes",
                        lambda workflow, **kwargs: ["AriaSampler"])
    with pytest.raises(GenerationReadinessError) as excinfo:
        entries.target_schema(entry, workflow, None, engine="comfyui",
                              pending_target={"engine": "comfyui", "placement": placement,
                                              "state": "pending_host_readiness"})
    return excinfo.value.readiness["fixes"]


def test_a_deferred_machine_failure_prepends_a_read_only_preview(tmp_path, monkeypatch):
    """The requirements preview names the whole set; the shipped lookup only names one class."""
    source = tmp_path / "workflow.json"
    source.write_text("{}")
    entry = {"id": "workflow", "engine": "comfyui", "kind": "video", "modes": ["workflow"],
             "bundle": str(source), "consent_source_path": str(source),
             "binds": {}, "defaults": {}, "needs": [], "inputs": []}
    fixes = _deferred_target(tmp_path, monkeypatch, entry, "modal")
    assert fixes[0]["argv"] == ["astrid", "generate", "requirements", str(source),
                                "--placement", "modal", "--json"]
    assert fixes[0]["scope"] == "read_only"
    assert fixes[1]["argv"] == ["vibecomfy", "nodes", "lookup", "--", "AriaSampler"]
    # A class no index resolves is declared by pinning its repository at a
    # commit; the shipped lookup alone leaves an agent with no way forward.
    guidance = fixes[2]["details"]
    assert fixes[2]["scope"] == "read_only" and "argv" not in fixes[2]
    assert guidance["classes"] == ["AriaSampler"]
    assert guidance["then_argv"][:4] == ["astrid", "generate", "import", str(source)]
    assert "--add" in guidance["then_argv"] and "<40-hex-commit>:AriaSampler" in guidance["then_argv"][-1]
    assert "astrid generate requirements" in guidance["action"]


def test_a_local_or_source_less_target_keeps_only_the_shipped_lookup(tmp_path, monkeypatch):
    """No machine kind, or no JSON source to recheck, means no extra command."""
    entry = {"id": "workflow", "engine": "comfyui", "kind": "video", "modes": ["workflow"],
             "bundle": str(tmp_path / "bundle"), "binds": {}, "defaults": {}, "needs": [], "inputs": []}
    assert [fix["argv"][:3] for fix in _deferred_target(tmp_path, monkeypatch, entry, "local")] == [
        ["vibecomfy", "nodes", "lookup"]]
    entry["consent_source_path"] = str(tmp_path / "workflow.json")
    (tmp_path / "workflow.json").write_text("{}")
    assert [fix["argv"][:3] for fix in _deferred_target(tmp_path, monkeypatch, entry, "local")] == [
        ["vibecomfy", "nodes", "lookup"]]


# ---------------------------------------------------------------------------
# Bug #1: a preview stays a preview through the node-code consent gate
# ---------------------------------------------------------------------------

CONSENT_NODE = {"repo": "https://example.test/aria-pack.git", "commit": "a" * 40,
                "requirements_txt": "deps/requirements.txt", "pip_no_deps": ["first==1"]}


def _needs_consent_then_argv(argv):
    """The consent retry emitted for exactly the invocation the CLI replays."""
    from astrid.core.generation import node_approvals
    from astrid.core.generation.consent import consent_command
    from astrid.core.generation.preflight import GenerationReadinessError

    with consent_command(argv):
        with pytest.raises(GenerationReadinessError) as caught:
            node_approvals.authorize_nodes([CONSENT_NODE], placement_class="modal",
                                           retry_argv=["astrid", "generate", *argv], persist=False)
    fix, = caught.value.readiness["fixes"]
    assert fix["who"] == "human" and fix["scope"] == "managed_write"
    return fix["instruction"]["then_argv"]


@pytest.mark.parametrize("placement", ["modal", "runpod", "local"])
def test_a_dry_run_stays_a_dry_run_through_node_consent(placement):
    """Following the consent retry replays the caller's preview, never a live paid call."""
    from astrid.core.generation import cli as generation_cli

    argv = ["workflow", "bundle/workflow.py", "--placement", placement, "--dry-run", "--json"]
    then = _needs_consent_then_argv(argv)

    assert then.count("--dry-run") == 1
    # The retry is the caller's own invocation plus the exact token it displayed.
    assert then[:4] == ["astrid", "generate", *argv[:2]]
    parsed = generation_cli._parser(include_requirements=True).parse_args(then[2:])
    assert parsed.dry_run is True
    assert parsed.placement == placement and parsed.workflow == "bundle/workflow.py"
    assert parsed.consent == [then[-1]] and then[-1].startswith("code=")


def test_a_live_run_still_hands_back_a_runnable_consent_retry():
    """Without --dry-run the retry is the real run: consent is the only thing added."""
    argv = ["workflow", "bundle/workflow.py", "--placement", "modal", "--json"]
    then = _needs_consent_then_argv(argv)
    assert then[:3] == ["astrid", "generate", "workflow"]
    assert "--dry-run" not in then
    assert then[-2] == "--consent" and then[-1].startswith("code=")


def test_a_repeated_dry_run_is_emitted_once():
    """A caller who repeated the flag still gets one, so the retry is unambiguous."""
    argv = ["workflow", "bundle/workflow.py", "--placement", "modal", "--dry-run", "--dry-run", "--json"]
    assert _needs_consent_then_argv(argv).count("--dry-run") == 1


# ---------------------------------------------------------------------------
# Bug #5: a bare refusal names the flag that clears it
# ---------------------------------------------------------------------------


def test_a_bare_missing_input_error_names_the_flag_that_fills_it():
    """Every media/workflow command raises this one error; it must not dead-end."""
    from astrid.core.generation.consent import consent_command

    argv = ("video", "a cat", "--entry", "h3-multiref", "--json")
    with consent_command(argv):
        error = GenerationInputError("missing required entry inputs: image_ref, prompt")
    fix, = error.readiness["fixes"]
    assert fix["scope"] == "read_only" and fix["details"]["who"] == "agent"
    assert fix["details"]["inputs"] == ["image_ref", "prompt"]
    assert fix["details"]["then_argv"] == [
        "astrid", "generate", "video", "a cat", "--entry", "h3-multiref", "--json",
        "--input", "image_ref=<image_ref>", "--input", "prompt=<prompt>"]
    assert "--input image_ref=<image_ref>" in fix["details"]["action"]


def test_a_paid_call_without_an_approval_points_at_the_quote_and_the_operator_doc(burst_pack):  # noqa: F811
    """A paid machine refuses the call with the operator's own next step, never an auto-approval."""
    from astrid.core.generation.consent import consent_command

    manifest = burst_pack / "extensions/generation.machine/burst.yaml"
    manifest.write_text(manifest.read_text().replace("paid: false", "paid: true"))
    argv = ("video", "a boat", "--placement", "burst", "--json")
    with consent_command(argv):
        with pytest.raises(GenerationInputError, match="approved paid execution") as caught:
            _admit_generation_placement({"kind": "burst"}, dry_run=False)
    fix, = caught.value.readiness["fixes"]
    assert fix["scope"] == "read_only" and fix["details"]["who"] == "human"
    assert fix["details"]["then_argv"] == ["astrid", "generate", "video", "a boat", "--placement",
                                           "burst", "--json", "--dry-run"]
    assert fix["details"]["next_step"].startswith("astrid generate video a boat")
    assert fix["details"]["operator_doc"] == "astrid/packs/cloud_tools/docs/SKILL.md"
    assert "never auto-approves a paid call" in fix["details"]["action"]


# ---------------------------------------------------------------------------
# Item A: an unpriced deployment pin names the operator's own fix
# ---------------------------------------------------------------------------


class UnknownPriceError(ValueError):
    """The shipped modal machine's refusal name: the fix is proven by name, not only by message."""


def _refusing_admitted(exc):
    """The admitted placement ``_machine_policy`` reads, with a provider that refuses."""
    def refuse(policy):
        raise exc

    admitted = _admitted()
    admitted.check_policy = refuse
    return admitted


def test_an_unpriced_pin_names_the_operator_pin_and_the_status_recheck():
    """A missing price card blocks the quote with the operator's pin command and a read-only check."""
    exc = UnknownPriceError("the modal deployment pin cannot produce a conservative ceiling")
    with pytest.raises(GenerationInputError, match="refused the generation policy") as caught:
        _machine_policy(_refusing_admitted(exc), engine="comfyui", consent=())
    fix, = caught.value.readiness["fixes"]
    assert fix["scope"] == "read_only" and fix["details"]["who"] == "human"
    assert fix["details"]["then_argv"] == ["astrid", "cloud_tools", "status", "--json"]
    assert fix["details"]["operator_doc"] == "astrid/packs/cloud_tools/docs/SKILL.md"
    assert fix["details"]["action"].startswith("Operator must pin the approved deployment image_id")
    assert "astrid cloud_tools pin --profile" in fix["details"]["action"]
    assert "ASTRID_MODAL_DEPLOYMENT_PROFILE" in fix["details"]["action"]
    assert "machine.py" not in fix["details"]["action"]


def test_a_price_card_message_without_the_refusal_name_is_still_actionable():
    """A provider that spells only the message still gets the operator fix."""
    exc = ValueError("the modal deployment pin has no complete price card (per-second, setup, "
                     "storage and transfer)")
    with pytest.raises(GenerationInputError) as caught:
        _machine_policy(_refusing_admitted(exc), engine="comfyui", consent=())
    fix, = caught.value.readiness["fixes"]
    assert fix["details"]["who"] == "human"


def test_another_policy_refusal_borrows_no_price_card_fix():
    """Only the price-card refusal names the pin; every other refusal keeps its own message."""
    exc = ValueError("the modal machine is a paid per-call machine")
    with pytest.raises(GenerationInputError) as caught:
        _machine_policy(_refusing_admitted(exc), engine="comfyui", consent=())
    assert caught.value.readiness["fixes"] == []


# ---------------------------------------------------------------------------
# Item E: a replayed paid invocation dedupes --json and resolves its path
# ---------------------------------------------------------------------------


def test_a_replayed_paid_invocation_keeps_one_json_and_a_resolved_path():
    """The quote replay carries ``--json``/``--dry-run`` once and names the one workflow file."""
    from astrid.core.generation.consent import consent_command

    argv = ("workflow", "bundle/../bundle/workflow.py", "--placement", "modal", "--json", "--json")
    with consent_command(argv):
        error = GenerationInputError("modal requires approved paid execution before submission")
    fix, = error.readiness["fixes"]
    then = fix["details"]["then_argv"]
    assert fix["scope"] == "read_only" and fix["details"]["who"] == "human"
    assert fix["details"]["operator_doc"] == "astrid/packs/cloud_tools/docs/SKILL.md"
    assert then.count("--json") == 1 and then.count("--dry-run") == 1
    assert then[3] == str(Path("bundle/../bundle/workflow.py").resolve())
    assert then[3].endswith("bundle/workflow.py")


def test_a_preexisting_input_is_not_deduped_by_the_replay():
    """Only boolean idempotent flags dedupe; ``--input`` still names its own value."""
    from astrid.core.generation.consent import consent_command

    argv = ("image", "a cat", "--input", "prompt=<prompt>", "--json")
    with consent_command(argv):
        error = GenerationInputError("missing required entry inputs: image_ref")
    then = error.readiness["fixes"][0]["details"]["then_argv"]
    assert then == ["astrid", "generate", "image", "a cat", "--input", "prompt=<prompt>", "--json",
                    "--input", "image_ref=<image_ref>"]
