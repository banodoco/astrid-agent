"""WS-3d: the verified Runtime context, explicit custody enrollment and its loader.

The Agent state home is the per-test ``ASTRID_HOME`` the suite's autouse
fixture provides, so nothing here touches a real ``~/.astrid``. The Runtime
handshake is a fake transport behind the public SDK accessor; RS1.5's
``OperationHome`` is the real one. Permission-bit tests are on the declared
Linux lane (owner decision B: the owner-only boundary is qualified there).
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import requirements_enrollment as enrollment
from astrid.core.generation.requirements_admission import (
    AuthenticatedContext,
    IssuerIdentity,
    current_issuer,
)
from astrid.core.generation.requirements_custody import OperationHome, _atomic_write
from astrid.core.generation.requirements_record import canonical
from astrid.core.generation.requirements_resume import ApplyRefused

CONTEXT = AuthenticatedContext("realm-ws3d", "actor-ws3d", "session-1")
OLD_ISSUER = IssuerIdentity("astrid-agent.requirements-admission", "rs1.5-draft1", "sha256:" + "0" * 64)


def _refused(code, call, *args, **kwargs):
    with pytest.raises(ApplyRefused) as exc:
        call(*args, **kwargs)
    assert exc.value.code == code, exc.value.code
    return exc.value


def _tree(root: Path) -> dict:
    if not root.exists():
        return {}
    return {path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(root.rglob("*"))}


def _handshake(**overrides):
    value = {"protocol": "workspace.v1", "schema_digest": "a" * 64, "session_id": "session-7",
             "actor_id": "actor-ws3d", "realm_id": "realm-ws3d", "scopes": ["projects:read"],
             "capabilities": ["x"]}
    value.update(overrides)
    return value


def test_sdk_session_identity_exposes_only_the_verified_handshake_identity():
    from astrid.sdk.client import AstridClient

    transport = SimpleNamespace(_last_handshake=_handshake(), token="never-exposed")
    client = AstridClient(remote=SimpleNamespace(_transport=transport))
    identity = client.session_identity()
    assert identity == {"realm_id": "realm-ws3d", "actor_id": "actor-ws3d", "session_id": "session-7"}
    assert "never-exposed" not in json.dumps(identity)
    for broken in (None, [], _handshake(session_id=" "), _handshake(realm_id=None), _handshake(actor_id=7)):
        transport._last_handshake = broken
        with pytest.raises(ValueError):
            client.session_identity()


def test_live_context_comes_from_the_verified_session(monkeypatch):
    from astrid.sdk import client as sdk_client

    opened = []

    class Fake:
        def __init__(self, handshake):
            self.handshake = handshake

        def __enter__(self):
            return sdk_client.AstridClient(remote=SimpleNamespace(
                _transport=SimpleNamespace(_last_handshake=self.handshake)))

        def __exit__(self, *exc):
            return None

    def open_from_launcher(**kwargs):
        opened.append(kwargs)
        return Fake(_handshake())

    monkeypatch.setattr(sdk_client.AstridClient, "open_from_launcher", staticmethod(open_from_launcher))
    assert enrollment.live_context() == AuthenticatedContext("realm-ws3d", "actor-ws3d", "session-7")
    assert opened == [{"start_pack_host": False}]
    for failure in (lambda **kw: (_ for _ in ()).throw(RuntimeError("down")),
                    lambda **kw: Fake(_handshake(session_id=""))):
        monkeypatch.setattr(sdk_client.AstridClient, "open_from_launcher", staticmethod(failure))
        _refused("runtime_session_unavailable", enrollment.live_context)


def test_apply_custody_refuses_until_enrollment_and_never_enrolls():
    assert enrollment.state_home() == Path(os.environ["ASTRID_HOME"]).resolve()
    assert enrollment.load_binding() is None
    refusal = _refused("custody_unavailable", enrollment.open_home, CONTEXT)
    assert refusal.code == "custody_unavailable"
    assert not enrollment.custody_root().exists()
    assert "requirements-enroll" in enrollment.REFUSAL_STEPS["custody_unavailable"]


def test_enroll_creates_the_home_and_an_owner_only_binding():
    from runtime_protocol import platform as native

    binding = enrollment.enroll(CONTEXT)
    root = enrollment.custody_root()
    path = enrollment.binding_path()
    assert path.parent == root and json.loads(path.read_bytes()) == binding
    assert path.read_bytes() == canonical(binding)
    assert binding == {"schema": enrollment.BINDING_SCHEMA, "home_root": str(root / "home-1"),
                       "witness_root": str(root / "witness-1"), "home_id": binding["home_id"],
                       "home_epoch": 1, "realm_id": "realm-ws3d", "actor_id": "actor-ws3d",
                       "issuer": current_issuer().as_dict()}
    assert native.is_owner_only(os.fspath(path), directory=False)
    assert native.is_owner_only(os.fspath(root), directory=True)
    assert enrollment.load_binding() == binding
    home = enrollment.open_home(CONTEXT)
    assert (home.home_id, home.home_epoch) == (binding["home_id"], 1)
    assert home.custody_view(None)["issuance_state"] == "never_issued"
    # The session id is part of the context but custody never compares it.
    other_session = AuthenticatedContext("realm-ws3d", "actor-ws3d", "session-2")
    assert enrollment.open_home(other_session).home_id == binding["home_id"]


def test_enrollment_is_one_time_and_never_adopts_an_existing_home():
    enrollment.enroll(CONTEXT)
    root = enrollment.custody_root()
    before = _tree(root)
    _refused("custody_already_enrolled", enrollment.enroll, CONTEXT)
    assert _tree(root) == before
    # Without a binding, an existing home is neither adopted nor replaced.
    enrollment.binding_path().unlink()
    before = _tree(root)
    _refused("home_already_provisioned", enrollment.enroll, CONTEXT)
    assert _tree(root) == before
    _refused("custody_unavailable", enrollment.open_home, CONTEXT)


def test_loader_requires_the_live_realm_and_actor():
    enrollment.enroll(CONTEXT)
    for other in (AuthenticatedContext("realm-other", "actor-ws3d", "session-1"),
                  AuthenticatedContext("realm-ws3d", "actor-other", "session-1")):
        _refused("custody_context_mismatch", enrollment.open_home, other)
        _refused("custody_already_enrolled", enrollment.enroll, other)


def test_upgrade_refuses_untrusted_issuer_and_reenrollment_starts_fresh():
    first = enrollment.enroll(CONTEXT, issuer=OLD_ISSUER)
    old_home = Path(first["home_root"])
    _refused("untrusted_issuer", enrollment.open_home, CONTEXT)
    step = enrollment.REFUSAL_STEPS["untrusted_issuer"]
    assert enrollment.REENROLL_COMMAND in step and "does not carry operations" in step
    # RS1.5's own open refuses the same way if the binding were bypassed.
    with pytest.raises(Exception) as direct:
        OperationHome.open(first["home_root"], first["witness_root"], home_id=first["home_id"],
                           home_epoch=1, context=CONTEXT, issuer=current_issuer())
    assert getattr(direct.value, "code", None) == "untrusted_issuer"
    before = _tree(old_home)
    _refused("custody_already_enrolled", enrollment.enroll, CONTEXT)
    _refused("reenroll_not_needed", enrollment.enroll, CONTEXT, issuer=OLD_ISSUER, reenroll=True)
    _refused("custody_context_mismatch", enrollment.enroll,
             AuthenticatedContext("realm-other", "actor-ws3d", "s"), reenroll=True)
    second = enrollment.enroll(CONTEXT, reenroll=True)
    assert second["home_epoch"] == 2 and second["home_id"] != first["home_id"]
    assert Path(second["home_root"]).name == "home-2" and second["issuer"] == current_issuer().as_dict()
    assert _tree(old_home) == before  # never migrated, edited or deleted
    home = enrollment.open_home(CONTEXT)
    assert (home.home_id, home.home_epoch) == (second["home_id"], 2)
    assert home.operations_for_digest("a" * 64) == []


def test_reenroll_without_an_enrollment_refuses():
    _refused("custody_unavailable", enrollment.enroll, CONTEXT, reenroll=True)
    assert not enrollment.custody_root().exists()


@pytest.mark.linux_native
@pytest.mark.parametrize("damage", ["group_readable", "symlink", "malformed", "not_canonical", "root_open"])
def test_loader_refuses_an_untrusted_or_invalid_binding(damage, tmp_path):
    binding = enrollment.enroll(CONTEXT)
    path = enrollment.binding_path()
    code = "custody_binding_untrusted"
    if damage == "group_readable":
        path.chmod(0o640)
    elif damage == "symlink":
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(elsewhere)
    elif damage == "malformed":
        path.unlink()
        _atomic_write(path, canonical({**binding, "extra": 1}))
        code = "custody_binding_invalid"
    elif damage == "not_canonical":
        path.unlink()
        _atomic_write(path, json.dumps(binding, indent=2).encode())
        code = "custody_binding_invalid"
    else:
        enrollment.custody_root().chmod(0o755)
    _refused(code, enrollment.load_binding)
    _refused(code, enrollment.open_home, CONTEXT)
    _refused(code, enrollment.enroll, CONTEXT)


def test_enroll_command_states_what_it_created_and_refuses_a_second_time():
    out, err = io.StringIO(), io.StringIO()
    contexts = []

    def context():
        contexts.append(1)
        return CONTEXT

    rc = enrollment.main(SimpleNamespace(reenroll=False), output=out, errors=err, context=context,
                         platform="linux")
    envelope = json.loads(out.getvalue())
    assert (rc, envelope["status"], envelope["reason"]) == (0, "enrolled", None)
    assert envelope["binding"] == enrollment.load_binding()
    statement = envelope["next_step"]
    assert envelope["binding"]["home_root"] in statement and "realm-ws3d" in statement
    assert "not other programs running as you" in statement and statement in err.getvalue()
    assert envelope["notice"] is None and envelope["platform"]["beta"] is False
    out, err = io.StringIO(), io.StringIO()
    rc = enrollment.main(SimpleNamespace(reenroll=False), output=out, errors=err, context=context,
                         platform="darwin")
    refused = json.loads(out.getvalue())
    assert (rc, refused["status"], refused["reason"]) == (2, "refused", "custody_already_enrolled")
    assert contexts == [1]  # a plain second enrollment never opens the Runtime
    assert refused["notice"] and refused["notice"] in err.getvalue() and "issues/4680" in refused["notice"]


def test_enroll_command_without_a_runtime_session_creates_nothing():
    out = io.StringIO()

    def unavailable():
        raise ApplyRefused("runtime_session_unavailable")

    rc = enrollment.main(SimpleNamespace(reenroll=False), output=out, errors=io.StringIO(),
                         context=unavailable)
    envelope = json.loads(out.getvalue())
    assert (rc, envelope["reason"]) == (2, "runtime_session_unavailable")
    assert not enrollment.custody_root().exists()


@pytest.mark.parametrize("reenroll", [False, True])
def test_a_failed_binding_write_refuses_and_names_the_unbound_home(reenroll):
    # Lead ruling #2449 7687896902 (3): OperationHome.enroll has created the
    # home, then the binding write fails. A named refusal with the paths and
    # the next step; Astrid never adopts or deletes that home.
    if reenroll:
        first = enrollment.enroll(CONTEXT, issuer=OLD_ISSUER)
    real_write, real_atomic = enrollment._write_new, enrollment._atomic_write

    def failing(real):
        def write(path, data):
            if Path(path).name == enrollment.BINDING_NAME:
                raise OSError("disk full")
            return real(path, data)
        return write

    root = enrollment.custody_root()
    epoch = 2 if reenroll else 1
    home, witness = root / f"home-{epoch}", root / f"witness-{epoch}"
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(enrollment, "_write_new", failing(real_write))
        patch.setattr(enrollment, "_atomic_write", failing(real_atomic))
        rc = enrollment.main(SimpleNamespace(reenroll=reenroll), output=out, errors=io.StringIO(),
                             context=lambda: CONTEXT)
    envelope = json.loads(out.getvalue())
    assert (rc, envelope["status"], envelope["reason"]) == (2, "refused", "custody_enrollment_incomplete")
    assert envelope["unbound_home"] == {"home_root": str(home), "witness_root": str(witness)}
    step = envelope["next_step"]
    assert str(home) in step and str(witness) in step
    assert "remove both directories by hand" in step and "adopt them by hand" in step
    assert "never adopts or deletes" in step
    # The created home stays exactly where it is; nothing points at it.
    assert home.is_dir() and witness.is_dir() and (home / "home.json").is_file()
    if reenroll:
        assert enrollment.load_binding() == first  # the old binding is unchanged
    else:
        assert not enrollment.binding_path().exists()
        _refused("custody_unavailable", enrollment.open_home, CONTEXT)
    # A later enrollment neither adopts nor deletes it.
    created = _tree(root)
    _refused("home_already_provisioned", enrollment.enroll, CONTEXT, reenroll=reenroll)
    assert "remove it by hand" in enrollment.REFUSAL_STEPS["home_already_provisioned"]
    assert _tree(root) == created
