# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Storage encryption mode.

"storage-encryption" selects how this application's disks are encrypted:

- "none": not encrypted.
- "microceph": MicroCeph encrypts Ceph disks itself. Local storage is not
  encrypted, because MicroCloud does not encrypt it.
- "vault": the charm encrypts Ceph disks with LUKS2 and keeps their keys in
  Vault, over the "vault-kv" relation. Local storage is not supported yet.

It replaces the boolean "storage-encrypt", which only ever encrypted Ceph
disks. "storage-encrypt=true" still works as "microceph" while
"storage-encryption" is left at "none".

The mode only applies to disks enrolled before the unit joins the cluster.
"""

from collections.abc import Mapping
from typing import Any

MODE_NONE = "none"
MODE_MICROCEPH = "microceph"
MODE_VAULT = "vault"
MODES = (MODE_NONE, MODE_MICROCEPH, MODE_VAULT)

# The release whose kernel has the dm_crypt and ZFS modules vault mode needs.
VAULT_RELEASE = "26.04"


def uses_deprecated_option(config: Mapping[str, Any]) -> bool:
    """Return whether the deprecated "storage-encrypt" is set."""
    return bool(config.get("storage-encrypt", False))


def resolve_mode(config: Mapping[str, Any]) -> tuple[str, str | None]:
    """Return ``(mode, problem)`` for the encryption options in ``config``.

    The problem is the message to block on, or None.
    """
    mode = str(config.get("storage-encryption", MODE_NONE)).strip() or MODE_NONE
    if mode not in MODES:
        return MODE_NONE, f"storage-encryption must be one of {', '.join(MODES)}, not {mode!r}"

    if uses_deprecated_option(config):
        if mode != MODE_NONE:
            return mode, "storage-encrypt is deprecated; unset it"
        return MODE_MICROCEPH, None

    return mode, None


def needs_dm_crypt(config: Mapping[str, Any]) -> bool:
    """Return whether MicroCeph must reach device-mapper crypt devices."""
    mode, problem = resolve_mode(config)
    return problem is None and mode in (MODE_MICROCEPH, MODE_VAULT)


def encrypts_ceph(config: Mapping[str, Any]) -> bool:
    """Return whether MicroCeph should encrypt this application's Ceph disks."""
    mode, problem = resolve_mode(config)
    return problem is None and mode == MODE_MICROCEPH
