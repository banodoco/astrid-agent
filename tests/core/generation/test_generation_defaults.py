"""Plan 32 T6d: default entries are data; the user's pins and placement live in the Runtime document."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from astrid.core.contracts.errors import AstridError
from astrid.core.generation import defaults, placement as placements, settings
from astrid.core.generation.defaults import Candidate


def test_no_hard_coded_table_remains():
    from astrid.sdk import generation
    assert not any(name.endswith("_DEFAULT_ENTRIES") for name in vars(generation))


def test_builtin_slots_resolve_as_before_and_video_is_h3():
    listing = defaults.listing()
    by_slot = {row["slot"]: row for row in listing["slots"]}
    assert by_slot["image.t2i"]["entry"] == "qwen-image-2.1-turbo"
    assert [o["entry"] for o in by_slot["image.t2i"]["others"]] == ["z-image", "qwen-image-2512"]
    assert by_slot["image.edit"]["entry"] == "qwen-image-2.1-turbo-edit"
    assert by_slot["audio.tts"]["entry"] == "audio/qwen3_tts_custom_voice"
    assert by_slot["audio.music"]["entry"] == "audio/ace_step_1_5_t2a_song"
    assert by_slot["audio.sfx"]["entry"] == "audio/hunyuan_video_foley"
    assert by_slot["video.i2v"]["entry"] == "h3" and by_slot["video.i2v"]["pack"] == "h3_av"
    assert by_slot["video.i2v"]["source"] == "pack default"


def test_third_party_contribution_becomes_default_and_a_pin_overrides_it(monkeypatch):
    third = Candidate("acme", "acme-t2i", "image", "t2i", 99)
    offered = [Candidate("generation", "qwen-image-2.1-turbo", "image", "t2i", 30), third]
    entries = [{"pack": c.pack, "entry": c.entry, "kind": c.kind, "modes": {c.mode}} for c in offered]
    assert defaults.resolve("image", "t2i", pins={}, candidates=offered, entries=entries).entry == "acme-t2i"
    pinned = defaults.resolve("image", "t2i", pins={"image.t2i": {"pack": "generation", "entry": "qwen-image-2.1-turbo"}},
                              candidates=offered, entries=entries)
    assert (pinned.entry, pinned.source) == ("qwen-image-2.1-turbo", "user pin")

    # Two enabled packs offer one short id: the pin names its owner, and that owner survives to dispatch.
    twin = [Candidate("acme", "shared-t2i", "image", "t2i", 99), Candidate("bolt", "shared-t2i", "image", "t2i", 10)]
    twin_entries = [{"pack": c.pack, "entry": c.entry, "kind": c.kind, "modes": {c.mode}} for c in twin]
    assert defaults.resolve("image", "t2i", pins={}, candidates=twin, entries=twin_entries).pack == "acme"
    bolt = {"image.t2i": {"pack": "bolt", "entry": "shared-t2i"}}
    owned = defaults.resolve("image", "t2i", pins=bolt, candidates=twin, entries=twin_entries)
    assert (owned.pack, owned.entry, owned.source) == ("bolt", "shared-t2i", "user pin")
    monkeypatch.setattr(defaults, "pack_candidates", lambda registry=None: twin)
    monkeypatch.setattr(defaults, "known_entries", lambda registry=None, *, discovery=None, candidates=None: twin_entries)
    snapshot = settings.Snapshot({"defaults": bolt}, 1, "runtime")
    pinned_owner, order = defaults.dispatch_ids("image", "t2i", snapshot, discovery=None, automatic=True)
    assert pinned_owner == ("bolt", "shared-t2i")
    assert order == (("bolt", "shared-t2i"), ("acme", "shared-t2i"))
    assert defaults.dispatch_ids("image", "t2i", snapshot, discovery=None, automatic=False)[0] is None
    # Remove the pin's owner: the other pack's entry has the same id, and is never substituted for it.
    monkeypatch.setattr(defaults, "known_entries",
                        lambda registry=None, *, discovery=None, candidates=None: twin_entries[:1])
    for resolve in (lambda: defaults.dispatch_ids("image", "t2i", snapshot, discovery=None, automatic=True),
                    lambda: defaults.resolve("image", "t2i", pins=bolt, candidates=twin[:1], entries=twin_entries[:1])):
        with pytest.raises(AstridError) as gone:
            resolve()
        assert gone.value.code == "generation_settings_invalid" and gone.value.field == "defaults.image.t2i"


@pytest.mark.parametrize("pin, key", [
    ({"pack": "generation", "entry": "nope"}, "defaults.image.t2i"),
    ({"pack": "generation", "entry": "audio/minimax_music_3"}, "defaults.image.t2i"),
    ({"pack": "generation"}, "defaults.image.t2i"),
])
def test_bad_pin_is_refused_naming_the_key(pin, key):
    with pytest.raises(AstridError) as caught:
        defaults.check_pin("image.t2i", pin, defaults.known_entries())
    assert caught.value.field == key and caught.value.code == "generation_settings_invalid"


def test_set_then_unset_round_trips(generation_settings_store):
    snapshot = defaults.set_default("image", "t2i", "z-image")
    assert snapshot.content["defaults"] == {"image.t2i": {"pack": "generation", "entry": "z-image"}}
    row = {r["slot"]: r for r in defaults.listing()["slots"]}["image.t2i"]
    assert (row["entry"], row["source"], row["origin"]) == ("z-image", "user pin", "Runtime user settings, version 1")
    defaults.unset_default("image", "t2i")
    assert generation_settings_store.documents["generation"][0]["defaults"] == {}
    assert {r["slot"]: r for r in defaults.listing()["slots"]}["image.t2i"]["entry"] == "qwen-image-2.1-turbo"


def test_set_default_refuses_unknown_entry_and_wrong_slot():
    with pytest.raises(AstridError) as caught:
        defaults.set_default("image", "t2i", "no-such-entry")
    assert caught.value.field == "defaults.image.t2i"
    with pytest.raises(AstridError):
        defaults.set_default("image", "t2i", "audio/minimax_music_3")


def test_pinned_entry_is_first_in_order():
    defaults.set_default("image", "t2i", "qwen-image-2512")
    assert defaults.ordered_ids("image", "t2i")[0] == "qwen-image-2512"


def test_cli_defaults_json_names_entry_and_source(monkeypatch, capsys, generation_settings_store):
    from astrid.core.generation import cli

    class Client:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
    monkeypatch.setattr(cli, "_open_client", lambda: Client())
    monkeypatch.setattr(settings, "transport_of", lambda client: generation_settings_store)
    assert cli.main(["defaults", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    rows = {row["slot"]: row for row in payload["slots"]}
    assert all(row["entry"] and row["source"] and row["origin"] for row in rows.values())
    assert cli.main(["defaults", "set", "image", "t2i", "z-image", "--json"]) == 0
    assert {r["slot"]: r for r in json.loads(capsys.readouterr().out)["slots"]}["image.t2i"]["source"] == "user pin"
    assert cli.main(["defaults", "unset", "image", "t2i", "--json"]) == 0
    assert {r["slot"]: r for r in json.loads(capsys.readouterr().out)["slots"]}["image.t2i"]["source"] == "pack default"


def test_document_round_trips_through_checkout_and_checkin(tmp_path, generation_settings_store):
    defaults.set_default("image", "t2i", "z-image")
    path = tmp_path / "settings.json"
    assert settings.checkout(path)["version"] == 1
    document = json.loads(path.read_text())
    document["placement"] = {"kind": "local", "device": 1}
    path.write_text(json.dumps(document))
    assert settings.checkin(path)["version"] == 2
    assert generation_settings_store.documents["generation"][0]["placement"] == {"kind": "local", "device": 1}


def test_stale_checkin_is_refused_with_both_versions(tmp_path):
    path = tmp_path / "settings.json"
    settings.checkout(path)
    defaults.set_default("image", "t2i", "z-image")  # someone else writes first
    with pytest.raises(AstridError) as caught:
        settings.checkin(path)
    assert caught.value.code == "generation_settings_version_conflict"
    assert set(caught.value.state_snapshot) >= {"yours", "current"} or "yours" in json.dumps(caught.value.state_snapshot)


def test_checkin_refuses_unknown_key_and_unknown_pin(tmp_path):
    path = tmp_path / "settings.json"
    settings.checkout(path)
    path.write_text(json.dumps({"bogus": 1}))
    with pytest.raises(AstridError) as caught:
        settings.checkin(path)
    assert caught.value.field == "bogus"
    path.write_text(json.dumps({"defaults": {"image.t2i": {"pack": "generation", "entry": "ghost"}}}))
    with pytest.raises(AstridError) as caught:
        settings.checkin(path)
    assert caught.value.field == "defaults.image.t2i"


def test_secrets_are_never_stored():
    with pytest.raises(AstridError) as caught:
        settings.validate_document({"machines": {"runpod": {"api_token": "abc"}}})
    assert caught.value.field == "machines.runpod.api_token"


def test_old_toml_default_is_imported_once(tmp_path, generation_settings_store):
    legacy = tmp_path / "config.toml"
    legacy.write_text('[placement]\nkind = "attached"\nendpoint = "http://127.0.0.1:8199"\n'
                      '[runpod]\nprovider_account_ref = "acct"\ngpu_types = ["A40"]\n')
    first = settings.read(legacy_path=legacy)
    assert first.imported and first.content["placement"]["endpoint"] == "http://127.0.0.1:8199"
    assert first.content["machines"]["runpod"]["gpu_types"] == ["A40"]
    legacy.write_text('[placement]\nkind = "local"\n')  # no longer read for Astrid
    second = settings.read(legacy_path=legacy)
    assert not second.imported and second.content["placement"]["kind"] == "attached"
    assert generation_settings_store.documents["generation"][1] == 1


def test_placement_default_in_the_document_is_what_generate_uses():
    settings.update(lambda d: d["placement"].update({"kind": "attached", "endpoint": "http://127.0.0.1:9000"}))
    resolved = placements.resolve_placement(None)
    assert (resolved.kind, resolved.endpoint) == ("attached", "http://127.0.0.1:9000")
    assert placements.resolve_placement({"kind": "local"}).endpoint is None


def test_runpod_preferences_live_under_machines_runpod(generation_settings_store):
    from astrid.packs.runpod import target_selection
    raw = {"provider_account_ref": "acct", "gpu_types": ["A40"], "image": "w@sha256:" + "a" * 64,
           "volume": None, "budget_cap_usd": 10.0}
    target_selection.save_runpod_preferences(raw)
    stored = generation_settings_store.documents["generation"][0]["machines"]["runpod"]
    assert stored["provider_account_ref"] == "acct" and "credential" not in json.dumps(stored).replace("credential_ref", "")
    assert target_selection.read_runpod_preferences().gpu_types == ("A40",)


def test_unavailable_store_uses_builtin_settings_and_logs_debug(monkeypatch, caplog, capsys):
    import logging

    failure = RuntimeError("launcher transport unavailable")

    def fail_to_open():
        raise failure

    monkeypatch.setattr(settings, "_store_factory", None)
    monkeypatch.setattr(settings, "_launcher_store", fail_to_open)
    with caplog.at_level(logging.DEBUG, logger=settings.__name__):
        snapshot = settings.read()

    assert snapshot.source == "unavailable"
    assert snapshot.version == 0
    assert snapshot.content == settings.empty_document()
    records = [record for record in caplog.records if record.name == settings.__name__]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    # b60438061: settings discovery logs only the exception type, never its message.
    assert records[0].getMessage() == "Could not reach the settings store; using built-in generation settings (RuntimeError)"
    assert not records[0].exc_info
    assert "launcher transport unavailable" not in caplog.text
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize('enabled', [True, False])
def test_model_verification_choice_round_trips_through_settings_checkout(tmp_path, generation_settings_store, enabled):
    path = tmp_path / 'settings.json'
    settings.checkout(path)
    content = json.loads(path.read_text())
    content['models'] = {'trust_unchanged': enabled}
    path.write_text(json.dumps(content))
    settings.checkin(path)
    assert generation_settings_store.documents['generation'][0]['models'] == {'trust_unchanged': enabled}
    assert settings.model_trust_unchanged() is enabled


@pytest.mark.parametrize('value', [None, 'true', 1, [], {'unexpected': True}])
def test_model_verification_rejects_non_boolean_or_unknown_settings(value):
    models = value if isinstance(value, (dict, list)) or value is None else {'trust_unchanged': value}
    with pytest.raises(AstridError) as caught:
        settings.validate_document({'models': models})
    if isinstance(models, dict) and 'unexpected' in models:
        assert str(caught.value) == 'models only supports trust_unchanged'
        assert caught.value.field == 'models'
    elif not isinstance(models, dict):
        assert str(caught.value) == 'models must be an object'
        assert caught.value.field == 'models'
    else:
        assert str(caught.value) == 'models.trust_unchanged must be a boolean'
        assert caught.value.field == 'models.trust_unchanged'


@pytest.mark.parametrize('content, expected', [
    (None, True), ({}, True), ({'models': {}}, True),
    ({'models': {'trust_unchanged': True}}, True),
    ({'models': {'trust_unchanged': False}}, False),
    ({'models': {'trust_unchanged': 'true'}}, False),
    ({'models': {'trust_unchanged': 1}}, False),
    ({'models': None}, False), ({'unknown': True}, False),
])
def test_model_verification_defaults_and_explicit_modes(generation_settings_store, content, expected):
    generation_settings_store.documents['generation'] = (content, 1 if content is not None else 0)
    assert settings.model_trust_unchanged() is expected


@pytest.mark.parametrize('failure', [OSError('unreadable'), RuntimeError('unavailable')])
def test_unreadable_model_verification_settings_force_full_hashing(monkeypatch, generation_settings_store, failure):
    def unreadable(key):
        raise failure

    monkeypatch.setattr(generation_settings_store, 'get_user_app_state', unreadable)
    assert settings.model_trust_unchanged() is False


def test_unavailable_model_verification_store_forces_full_hashing(monkeypatch):
    monkeypatch.setattr(settings, '_store_factory', lambda: None)
    assert settings.model_trust_unchanged() is False


def test_model_verification_counter_defaults_to_trusting_unchanged_files():
    from astrid.core.generation.model_verification import ModelVerification

    assert ModelVerification().report() == {'trust_unchanged': True, 'hashed': 0, 'skipped': 0}
    for enabled in (True, False):
        assert ModelVerification(enabled).report() == {'trust_unchanged': enabled, 'hashed': 0, 'skipped': 0}


def test_snapshot_projects_legacy_until_explicit_import(tmp_path, generation_settings_store):
    legacy = tmp_path / "config.toml"
    data = (b'[placement]\nkind = "attached"\nendpoint = "http://127.0.0.1:8199"\n'
            b'[runpod]\nprovider_account_ref = "acct"\ngpu_types = ["A40"]\n')
    legacy.write_bytes(data)
    projected = settings.read_snapshot(legacy_path=legacy)
    assert projected.source == "runtime" and projected.version == 0 and not projected.imported
    assert projected.content["placement"] == {"kind": "attached", "endpoint": "http://127.0.0.1:8199"}
    assert projected.content["machines"] == {"runpod": {"provider_account_ref": "acct", "gpu_types": ["A40"]}}
    assert settings.placement_default(legacy_path=legacy) == projected.content["placement"]
    assert settings.machine_policy("runpod", legacy_path=legacy) == projected.content["machines"]["runpod"]
    assert settings.read_snapshot(legacy_path=legacy) == projected
    assert generation_settings_store.documents == generation_settings_store.receipts == {}
    assert legacy.read_bytes() == data

    imported = settings.read(legacy_path=legacy)
    assert imported.imported and imported.version == 1 and imported.content == projected.content
    assert len(generation_settings_store.receipts) == 1
    assert legacy.read_bytes() == data
    legacy.write_bytes(b'[placement]\nkind = "local"\n')
    before = generation_settings_store.get_user_app_state("generation")
    existing = settings.read_snapshot(legacy_path=legacy)
    assert existing.content == imported.content and existing.version == 1 and not existing.imported
    assert not settings.read(legacy_path=legacy).imported
    assert generation_settings_store.get_user_app_state("generation") == before
    assert len(generation_settings_store.receipts) == 1


def test_explicit_writer_imports_once_then_keeps_versioned_update(tmp_path, generation_settings_store):
    legacy = tmp_path / "config.toml"
    data = b'[placement]\nkind = "local"\n[runpod]\ngpu_types = ["A40"]\n'
    legacy.write_bytes(data)
    assert settings.read_snapshot(legacy_path=legacy).version == 0
    assert generation_settings_store.documents == {}
    changed = settings.update(lambda d: d["placement"].update(device=1), legacy_path=legacy)
    assert changed.version == 2
    assert changed.content["placement"] == {"kind": "local", "device": 1}
    assert changed.content["machines"] == {"runpod": {"gpu_types": ["A40"]}}
    assert settings.update(lambda d: None, legacy_path=legacy).version == 2
    assert len(generation_settings_store.receipts) == 2
    assert legacy.read_bytes() == data


@pytest.mark.parametrize("failure", ["no-store", "open-error", "read-error"])
def test_snapshot_preserves_runtime_unavailability_and_read_errors(
        tmp_path, monkeypatch, generation_settings_store, failure):
    legacy = tmp_path / "config.toml"
    data = b'[placement]\nkind = "attached"\nendpoint = "http://127.0.0.1:8199"\n'
    legacy.write_bytes(data)

    def unavailable(*args):
        raise OSError("fixture unavailable")

    if failure == "no-store":
        monkeypatch.setattr(settings, "_store_factory", lambda: None)
    elif failure == "open-error":
        monkeypatch.setattr(settings, "_store_factory", unavailable)
    else:
        monkeypatch.setattr(generation_settings_store, "get_user_app_state", unavailable)
    if failure == "read-error":
        with pytest.raises(OSError, match="fixture unavailable"):
            settings.read_snapshot(legacy_path=legacy)
    else:
        snapshot = settings.read_snapshot(legacy_path=legacy)
        assert snapshot.source == "unavailable" and snapshot.version == 0
        assert snapshot.content == settings.empty_document()
        with pytest.raises(AstridError) as caught:
            settings.update(lambda d: None, legacy_path=legacy)
        assert caught.value.code == "generation_settings_unavailable"
    assert generation_settings_store.documents == generation_settings_store.receipts == {}
    assert legacy.read_bytes() == data


def test_snapshot_validates_legacy_and_existing_document(tmp_path, generation_settings_store):
    legacy = tmp_path / "config.toml"
    legacy.write_text('[runpod]\napi_token = "synthetic"\n')
    with pytest.raises(AstridError) as caught:
        settings.read_snapshot(legacy_path=legacy)
    assert caught.value.field == "machines.runpod.api_token"
    assert generation_settings_store.documents == generation_settings_store.receipts == {}
    generation_settings_store.documents["generation"] = ({"unknown": True}, 7)
    with pytest.raises(AstridError) as caught:
        settings.read_snapshot(legacy_path=legacy)
    assert caught.value.field == "unknown"
    assert generation_settings_store.documents["generation"] == ({"unknown": True}, 7)
    assert generation_settings_store.receipts == {}
