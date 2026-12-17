# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read MicroCeph's client configuration on the orchestrator for non-MicroCeph members."""

import configparser
from dataclasses import dataclass
from pathlib import Path

MICROCEPH_CONF_DIR = Path("/var/snap/microceph/current/conf")
CEPH_CONF_FILE = "ceph.conf"
ADMIN_KEYRING_FILE = "ceph.client.admin.keyring"
DEFAULT_CLIENT_USER = "admin"


class CephClientError(Exception):
    """Raised when Ceph client configuration or credentials cannot be read."""


@dataclass(frozen=True)
class CephClientConfig:
    """Non-secret Ceph client settings published by the orchestrator leader."""

    fsid: str
    monitors: str
    ipv4: bool
    ipv6: bool
    user: str = DEFAULT_CLIENT_USER

    def to_dict(self) -> dict[str, object]:
        """Serialize this config into a JSON-compatible mapping."""
        return {
            "fsid": self.fsid,
            "monitors": self.monitors,
            "ipv4": self.ipv4,
            "ipv6": self.ipv6,
            "user": self.user,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "CephClientConfig | None":
        """Parse a serialized mapping, returning None when absent or malformed."""
        if not isinstance(raw, dict):
            return None
        fsid = raw.get("fsid")
        monitors = raw.get("monitors")
        ipv4 = raw.get("ipv4")
        ipv6 = raw.get("ipv6")
        user = raw.get("user", DEFAULT_CLIENT_USER)
        if (
            not isinstance(fsid, str)
            or not fsid.strip()
            or not isinstance(monitors, str)
            or not monitors.strip()
            or not isinstance(ipv4, bool)
            or not isinstance(ipv6, bool)
            or not isinstance(user, str)
            or not user.strip()
        ):
            return None
        return cls(
            fsid=fsid.strip(),
            monitors=monitors.strip(),
            ipv4=ipv4,
            ipv6=ipv6,
            user=user.strip(),
        )


def _read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CephClientError(f"Cannot read {path}: {exc}") from exc
    try:
        parser.read_string(content)
    except configparser.Error as exc:
        raise CephClientError(f"Cannot parse {path}: {exc}") from exc
    return parser


def _lookup(section: configparser.SectionProxy, *keys: str) -> str:
    """Return the first matching option value, accepting space or underscore variants."""
    normalized = {name.replace("_", " "): value.strip() for name, value in section.items()}
    for key in keys:
        value = normalized.get(key.replace("_", " "), "")
        if value:
            return value
    return ""


def _parse_bool(value: str, *, default: bool) -> bool:
    lowered = value.strip().lower()
    if not lowered:
        return default
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return default


def read_microceph_client(
    conf_dir: Path = MICROCEPH_CONF_DIR,
) -> tuple[CephClientConfig, str]:
    """Read MicroCeph's generated ceph.conf and client.admin key.

    Returns ``(config, key)`` with daemon-only settings stripped. Raises
    :class:`CephClientError` if either file is missing or incomplete.
    """
    conf_path = conf_dir / CEPH_CONF_FILE
    conf = _read_ini(conf_path)
    if not conf.has_section("global"):
        raise CephClientError(f"{conf_path} is missing a [global] section")

    global_section = conf["global"]
    fsid = _lookup(global_section, "fsid")
    monitors = _lookup(global_section, "mon host")
    if not fsid:
        raise CephClientError(f"{conf_path} is missing fsid")
    if not monitors:
        raise CephClientError(f"{conf_path} is missing mon host")

    ipv4 = _parse_bool(_lookup(global_section, "ms bind ipv4"), default=True)
    ipv6 = _parse_bool(_lookup(global_section, "ms bind ipv6"), default=False)

    keyring_path = conf_dir / ADMIN_KEYRING_FILE
    keyring = _read_ini(keyring_path)
    section_name = f"client.{DEFAULT_CLIENT_USER}"
    if not keyring.has_section(section_name):
        raise CephClientError(f"{keyring_path} is missing a [{section_name}] section")

    key = _lookup(keyring[section_name], "key")
    if not key:
        raise CephClientError(f"{keyring_path} is missing a key for {section_name}")

    return (
        CephClientConfig(
            fsid=fsid,
            monitors=monitors,
            ipv4=ipv4,
            ipv6=ipv6,
            user=DEFAULT_CLIENT_USER,
        ),
        key,
    )
