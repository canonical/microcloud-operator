# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import base64
import io
import json
import urllib.error

import pytest

import vault_client
from vault_client import VaultClient, VaultError


class FakeVault:
    """Answers AppRole login and KV v2 requests from a dict."""

    def __init__(self, *, cas_status=400):
        self.store: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict | None, str | None]] = []
        self.cas_status = cas_status
        self.fail: OSError | None = None

    def _reply(self, body):
        return io.BytesIO(json.dumps(body).encode())

    def _error(self, url, code, errors):
        return urllib.error.HTTPError(
            url, code, "error", {}, io.BytesIO(json.dumps({"errors": errors}).encode())
        )

    def __call__(self, request, timeout):
        if self.fail:
            raise self.fail
        url = request.full_url
        body = json.loads(request.data) if request.data else None
        token = request.get_header("X-vault-token")
        self.requests.append((request.get_method(), url, body, token))
        path = url.split("/v1/", 1)[1]

        if path == "auth/approle/login":
            if body != {"role_id": "role", "secret_id": "secret"}:
                raise self._error(url, 400, ["invalid role or secret ID"])
            return self._reply({"auth": {"client_token": "token"}})

        if token != "token":
            raise self._error(url, 403, ["permission denied"])
        if request.get_method() == "GET":
            if path not in self.store:
                raise self._error(url, 404, [])
            return self._reply({"data": {"data": self.store[path]}})
        if path in self.store and body["options"]["cas"] == 0:
            raise self._error(url, self.cas_status, ["check-and-set parameter did not match"])
        self.store[path] = body["data"]
        return self._reply({"data": {"version": 1}})


@pytest.fixture
def vault():
    return FakeVault()


def _client(vault):
    client = VaultClient("https://vault:8200/", "", opener=vault)
    client.login("role", "secret")
    return client


def test_login_sends_the_token_on_later_requests(vault):
    client = _client(vault)
    client.kv_read("charm-microcloud-storage", "microcloud-0/zfs/local")
    assert vault.requests[-1][1] == (
        "https://vault:8200/v1/charm-microcloud-storage/data/microcloud-0/zfs/local"
    )
    assert vault.requests[-1][3] == "token"


def test_failed_login_reports_vaults_error(vault):
    client = VaultClient("https://vault:8200", "", opener=vault)
    with pytest.raises(VaultError, match="400 invalid role or secret ID"):
        client.login("role", "wrong")


def test_unreachable_vault(vault):
    vault.fail = ConnectionRefusedError("refused")
    with pytest.raises(VaultError, match="refused"):
        VaultClient("https://vault:8200", "", opener=vault).login("role", "secret")


def test_missing_key_reads_as_none(vault):
    assert _client(vault).kv_read("mount", "unit/luks/uuid") is None


def test_get_or_create_stores_the_key_before_returning_it(vault):
    key = _client(vault).get_or_create_key("mount", "unit/zfs/local", 32)
    assert len(key) == 32
    assert vault.store["mount/data/unit/zfs/local"] == {"key": base64.b64encode(key).decode()}
    # Written with check-and-set, so an existing key is never replaced.
    method, _, body, _ = vault.requests[-1]
    assert method == "POST"
    assert body["options"] == {"cas": 0}


def test_get_or_create_returns_an_existing_key(vault):
    existing = bytes(range(128))
    vault.store["mount/data/unit/luks/uuid"] = {"key": base64.b64encode(existing).decode()}
    client = _client(vault)
    assert client.get_or_create_key("mount", "unit/luks/uuid", 128) == existing
    assert [r[0] for r in vault.requests] == ["POST", "GET"]


@pytest.mark.parametrize("status", [400, 403])
def test_a_key_created_concurrently_wins(vault, status):
    vault.cas_status = status
    client = _client(vault)
    theirs = bytes(32)
    real_read = client.kv_read
    calls = []

    def read(mount, path):
        # Nothing there on the first read; another writer gets in before ours.
        calls.append(path)
        if len(calls) == 1:
            vault.store[f"{mount}/data/{path}"] = vault_client.encode_key(theirs)
            return None
        return real_read(mount, path)

    client.kv_read = read
    assert client.get_or_create_key("mount", "unit/zfs/local", 32) == theirs


def test_read_key_never_creates_one(vault):
    client = _client(vault)
    with pytest.raises(VaultError, match="No key at mount/unit/zfs/local") as exc:
        client.read_key("mount", "unit/zfs/local", 32)
    assert exc.value.status == 404
    assert vault.store == {}


@pytest.mark.parametrize(
    ("stored", "message"),
    [
        ({"key": base64.b64encode(bytes(33)).decode()}, "33 bytes, not 32"),
        ({"key": base64.b64encode(bytes(32)).decode() + "\n"}, "not base64"),
        ({"key": "not base64!"}, "not base64"),
        ({"other": "x"}, "not base64"),
    ],
)
def test_a_stored_key_of_the_wrong_shape_is_refused(stored, message):
    with pytest.raises(VaultError, match=message):
        vault_client.decode_key(stored, 32)


def test_module_uses_the_standard_library_only():
    # The unlock service imports it with the host's python3.
    import ast
    import sys
    from pathlib import Path

    tree = ast.parse(Path(vault_client.__file__).read_text())
    modules = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert modules <= sys.stdlib_module_names
