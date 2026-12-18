# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for this unit's side of the "vault-kv" relation."""

import json
import stat

import ops.testing
import pytest

import vault

_META = """
name: microcloud
requires:
  vault-kv:
    interface: vault-kv
"""

_CA = "-----BEGIN CERTIFICATE-----\nca\n-----END CERTIFICATE-----\n"


@pytest.fixture
def harness():
    harness = ops.testing.Harness(ops.CharmBase, meta=_META)
    harness.set_leader(True)
    harness.begin()
    yield harness
    harness.cleanup()


@pytest.fixture
def files(tmp_path, monkeypatch):
    directory = tmp_path / "storage-unlock"
    monkeypatch.setattr(vault, "CONFIG_FILE", directory / "config.json")
    monkeypatch.setattr(vault, "CA_FILE", directory / "vault-ca.pem")
    return directory


def _relate(harness):
    rel_id = harness.add_relation("vault-kv", "vault")
    harness.add_relation_unit(rel_id, "vault/0")
    return rel_id


def _provide(harness, rel_id, nonce, **override):
    secret_id = harness.add_model_secret("vault", {"role-id": "role", "role-secret-id": "secret"})
    harness.grant_secret(secret_id, "microcloud/0")
    data = {
        "vault_url": "https://vault.example:8200",
        "ca_certificate": _CA,
        "mount": "charm-microcloud-storage",
        "credentials": json.dumps({nonce: secret_id}),
        **override,
    }
    harness.update_relation_data(rel_id, "vault", data)
    return secret_id


def test_nothing_to_do_without_the_relation(harness):
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32"])
    assert kv.relation() is None
    assert kv.credentials() is None
    assert kv.vault_url() == ""


def test_request_publishes_the_mount_suffix_egress_and_nonce(harness):
    rel_id = _relate(harness)
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32", "fd00::5/128"])

    unit = harness.get_relation_data(rel_id, "microcloud/0")
    assert unit["egress_subnet"] == "10.0.0.5/32,fd00::5/128"
    assert len(unit["nonce"]) == 32
    assert harness.get_relation_data(rel_id, "microcloud")["mount_suffix"] == "storage"


def test_the_nonce_stays_the_same(harness):
    rel_id = _relate(harness)
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32"])
    first = harness.get_relation_data(rel_id, "microcloud/0")["nonce"]
    kv.request(["10.0.0.6/32"])
    assert harness.get_relation_data(rel_id, "microcloud/0")["nonce"] == first


def test_a_non_leader_leaves_the_application_data(harness):
    harness.set_leader(False)
    rel_id = _relate(harness)
    vault.VaultKv(harness.charm).request(["10.0.0.5/32"])
    assert "mount_suffix" not in harness.get_relation_data(rel_id, "microcloud")


def test_credentials_once_vault_has_sent_them(harness):
    rel_id = _relate(harness)
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32"])
    assert kv.credentials() is None

    nonce = harness.get_relation_data(rel_id, "microcloud/0")["nonce"]
    _provide(harness, rel_id, nonce)
    assert kv.credentials() == vault.Credentials(
        "https://vault.example:8200", _CA, "charm-microcloud-storage", "role", "secret"
    )
    assert kv.vault_url() == "https://vault.example:8200"


@pytest.mark.parametrize(
    "override",
    [
        {"credentials": json.dumps({"other-unit-nonce": "secret:x"})},
        {"credentials": "not json"},
        {"ca_certificate": ""},
    ],
)
def test_incomplete_credentials_are_none(harness, override):
    rel_id = _relate(harness)
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32"])
    nonce = harness.get_relation_data(rel_id, "microcloud/0")["nonce"]
    _provide(harness, rel_id, nonce, **override)
    assert kv.credentials() is None


def test_a_new_secret_id_is_picked_up(harness):
    rel_id = _relate(harness)
    kv = vault.VaultKv(harness.charm)
    kv.request(["10.0.0.5/32"])
    nonce = harness.get_relation_data(rel_id, "microcloud/0")["nonce"]
    secret_id = _provide(harness, rel_id, nonce)

    harness.set_secret_content(secret_id, {"role-id": "role", "role-secret-id": "new"})
    assert kv.credentials().secret_id == "new"


def _credentials(secret_id="secret"):
    return vault.Credentials(
        "https://vault.example:8200", _CA, "charm-microcloud-storage", "role", secret_id
    )


def test_write_config_is_root_only(files):
    assert vault.write_config(_credentials(), "microcloud/0") is True

    assert stat.S_IMODE(files.stat().st_mode) == 0o700
    for name in ("config.json", "vault-ca.pem"):
        assert stat.S_IMODE((files / name).stat().st_mode) == 0o600
    assert (files / "vault-ca.pem").read_text() == _CA
    assert json.loads((files / "config.json").read_text()) == {
        "vault_url": "https://vault.example:8200",
        "mount": "charm-microcloud-storage",
        "role_id": "role",
        "secret_id": "secret",
        "unit": "microcloud-0",
    }


def test_write_config_reports_changes_only(files):
    assert vault.write_config(_credentials(), "microcloud/0") is True
    assert vault.write_config(_credentials(), "microcloud/0") is False
    assert vault.write_config(_credentials("new"), "microcloud/0") is True
    assert json.loads((files / "config.json").read_text())["secret_id"] == "new"
    assert not [p for p in files.iterdir() if p.name.startswith(".")]


def test_write_config_reports_a_failure(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(vault, "CONFIG_FILE", blocker / "config.json")
    monkeypatch.setattr(vault, "CA_FILE", blocker / "vault-ca.pem")
    with pytest.raises(vault.VaultConfigError, match="Cannot write"):
        vault.write_config(_credentials(), "microcloud/0")


def test_key_prefix():
    assert vault.key_prefix("microcloud/12") == "microcloud-12"
