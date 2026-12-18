# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""A small Vault client: AppRole login and KV version 2.

It uses the Python standard library only, because the storage unlock service
runs it at boot with the host's python3, outside the charm's virtualenv.

Keys are stored base64-encoded in the field "key". ``decode_key`` checks the
length of what comes back, because the tools that take a key on stdin
(``zfs load-key``, ``cryptsetup --key-file -``) treat every byte as part of it.
"""

import base64
import json
import secrets
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

KEY_FIELD = "key"
TIMEOUT = 10


class VaultError(Exception):
    """Raised when Vault cannot be reached or refuses a request."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def encode_key(key: bytes) -> dict[str, str]:
    """Return the KV data that stores ``key``."""
    return {KEY_FIELD: base64.b64encode(key).decode()}


def decode_key(data: dict[str, Any], size: int) -> bytes:
    """Return the key in KV ``data``, which must be ``size`` bytes long."""
    try:
        key = base64.b64decode(str(data[KEY_FIELD]), validate=True)
    except (KeyError, ValueError) as exc:
        raise VaultError(f"Stored key is not base64 in the {KEY_FIELD!r} field") from exc
    if len(key) != size:
        raise VaultError(f"Stored key is {len(key)} bytes, not {size}")
    return key


def new_key(size: int) -> bytes:
    """Return ``size`` random bytes for a new key."""
    return secrets.token_bytes(size)


class VaultClient:
    """Talks to one Vault server, logged in with an AppRole."""

    def __init__(
        self,
        url: str,
        ca_pem: str,
        *,
        opener: Callable[..., Any] | None = None,
        timeout: float = TIMEOUT,
    ):
        self._url = url.rstrip("/")
        self._timeout = timeout
        self._token = ""
        if opener is None:
            context = ssl.create_default_context(cadata=ca_pem or None)
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)).open
        self._open = opener

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        """Send a request to ``/v1/<path>`` and return the decoded reply."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(f"{self._url}/v1/{path}", data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if self._token:
            request.add_header("X-Vault-Token", self._token)
        try:
            with self._open(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                errors = json.loads(exc.read() or b"{}").get("errors") or []
            except (ValueError, AttributeError):
                errors = []
            detail = "; ".join(str(error) for error in errors) or exc.reason
            raise VaultError(f"{method} {path}: {exc.code} {detail}", exc.code) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise VaultError(f"{method} {path}: {exc}") from exc
        try:
            return json.loads(raw) if raw else {}
        except ValueError as exc:
            raise VaultError(f"{method} {path}: reply is not JSON") from exc

    def login(self, role_id: str, secret_id: str) -> None:
        """Log in with an AppRole. Later requests use the token it returns."""
        self._token = ""
        reply = self._request(
            "POST", "auth/approle/login", {"role_id": role_id, "secret_id": secret_id}
        )
        token = (reply.get("auth") or {}).get("client_token")
        if not token:
            raise VaultError("AppRole login returned no token")
        self._token = token

    @staticmethod
    def _data_path(mount: str, path: str) -> str:
        return f"{mount}/data/{urllib.parse.quote(path.strip('/'))}"

    def kv_read(self, mount: str, path: str) -> dict[str, Any] | None:
        """Return the latest data at ``path``, or None if there is none."""
        try:
            reply = self._request("GET", self._data_path(mount, path))
        except VaultError as exc:
            if exc.status == 404:
                return None
            raise
        return (reply.get("data") or {}).get("data")

    def kv_create(self, mount: str, path: str, data: dict[str, Any]) -> bool:
        """Write ``data`` at ``path`` only if nothing is there yet.

        Returns False if something already was, and leaves it.
        """
        body = {"options": {"cas": 0}, "data": data}
        try:
            self._request("POST", self._data_path(mount, path), body)
        except VaultError as exc:
            # A check-and-set mismatch is a 400. A policy that allows "create"
            # but not "update" turns it into a 403 instead.
            if exc.status in (400, 403) and self.kv_read(mount, path) is not None:
                return False
            raise
        return True

    def get_or_create_key(self, mount: str, path: str, size: int) -> bytes:
        """Return the key at ``path``, storing a new random one if there is none.

        The key is in Vault before this returns, so a caller that crashes
        after using it never leaves data that no stored key opens.
        """
        data = self.kv_read(mount, path)
        if data is None:
            key = new_key(size)
            if self.kv_create(mount, path, encode_key(key)):
                return key
            data = self.kv_read(mount, path)
            if data is None:
                raise VaultError(f"{mount}/{path} vanished while it was created")
        return decode_key(data, size)

    def read_key(self, mount: str, path: str, size: int) -> bytes:
        """Return the key at ``path``. Never creates one."""
        data = self.kv_read(mount, path)
        if data is None:
            raise VaultError(f"No key at {mount}/{path}", 404)
        return decode_key(data, size)
