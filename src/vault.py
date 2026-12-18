# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The requirer side of the "vault-kv" relation.

The vault charm gives each unit an AppRole that can use one KV version 2
mount, "charm-<app>-storage". The unit asks for it with a nonce and the
subnets its requests to Vault come from, and gets back a Juju secret that
holds the role ID and secret ID.

The charm reads and writes the relation data itself rather than through the
"vault_kv" charm library, which loads pytest-interface-tester at import.

The credentials and Vault's CA go to root-only files for the storage unlock
service, which needs them at boot. They stay when the relation is removed,
so that disks enrolled before can still be unlocked.
"""

import json
import logging
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path

import ops

logger = logging.getLogger(__name__)

RELATION = "vault-kv"
MOUNT_SUFFIX = "storage"
NONCE_LABEL = "vault-kv-nonce"

CONFIG_DIR = Path("/var/lib/microcloud/storage-unlock")
CONFIG_FILE = CONFIG_DIR / "config.json"
CA_FILE = CONFIG_DIR / "vault-ca.pem"


class VaultConfigError(Exception):
    """Raised when the unlock service's files cannot be written."""


@dataclass(frozen=True)
class Credentials:
    """What this unit needs to use its Vault mount."""

    url: str
    ca_certificate: str
    mount: str
    role_id: str
    secret_id: str


def key_prefix(unit_name: str) -> str:
    """Return where a unit's keys live in the mount: its name with a dash."""
    return unit_name.replace("/", "-")


def write_private(path: Path, content: str) -> bool:
    """Replace ``path`` with ``content``, readable by root only. True if it changed."""
    try:
        if path.read_text() == content:
            return False
    except OSError:
        pass
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(content)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise VaultConfigError(f"Cannot write {path}: {exc}") from exc
    return True


def write_config(credentials: Credentials, unit_name: str) -> bool:
    """Write the unlock service's Vault settings. True if anything changed."""
    config = {
        "vault_url": credentials.url,
        "mount": credentials.mount,
        "role_id": credentials.role_id,
        "secret_id": credentials.secret_id,
        "unit": key_prefix(unit_name),
    }
    # The CA first: the config names a server the CA must already verify.
    changed = write_private(CA_FILE, credentials.ca_certificate)
    return (
        write_private(CONFIG_FILE, json.dumps(config, indent=2, sort_keys=True) + "\n") or changed
    )


class VaultKv:
    """This unit's side of the "vault-kv" relation."""

    def __init__(self, charm: ops.CharmBase):
        self._charm = charm

    def relation(self) -> ops.Relation | None:
        """Return the relation to Vault, or None."""
        return self._charm.model.get_relation(RELATION)

    def vault_url(self) -> str:
        """Return the URL Vault gave, or "" before it has."""
        relation = self.relation()
        if relation is None or relation.app is None:
            return ""
        return relation.data[relation.app].get("vault_url", "")

    def _nonce(self) -> str:
        """Return this unit's nonce, which names it to Vault, creating it once."""
        try:
            secret = self._charm.model.get_secret(label=NONCE_LABEL)
            return secret.get_content(refresh=True)["nonce"]
        except ops.SecretNotFoundError:
            nonce = secrets.token_hex(16)
            self._charm.unit.add_secret(
                {"nonce": nonce}, label=NONCE_LABEL, description="Nonce for vault-kv"
            )
            return nonce

    def request(self, egress_subnets: list[str]) -> None:
        """Ask for credentials for requests from ``egress_subnets``.

        Vault binds the AppRole to those subnets, and issues a new secret ID
        when they change. Writing the same values again changes nothing.
        """
        relation = self.relation()
        if relation is None:
            return
        if self._charm.unit.is_leader():
            relation.data[self._charm.app]["mount_suffix"] = MOUNT_SUFFIX
        data = relation.data[self._charm.unit]
        data["egress_subnet"] = ",".join(egress_subnets)
        data["nonce"] = self._nonce()

    def credentials(self) -> Credentials | None:
        """Return this unit's credentials, or None until Vault has sent them all."""
        relation = self.relation()
        if relation is None or relation.app is None:
            return None
        remote = relation.data[relation.app]
        nonce = relation.data[self._charm.unit].get("nonce")
        try:
            secret_id = json.loads(remote.get("credentials") or "{}").get(nonce or "")
        except ValueError:
            logger.warning("Vault sent credentials that are not JSON")
            return None
        url, ca, mount = (remote.get(key) for key in ("vault_url", "ca_certificate", "mount"))
        if not (secret_id and url and ca and mount):
            return None
        try:
            content = self._charm.model.get_secret(id=secret_id).get_content(refresh=True)
        except (ops.SecretNotFoundError, ops.ModelError) as exc:
            logger.warning("Cannot read the Vault credentials secret: %s", exc)
            return None
        role_id, role_secret_id = content.get("role-id"), content.get("role-secret-id")
        if not (role_id and role_secret_id):
            return None
        return Credentials(url, ca, mount, role_id, role_secret_id)
