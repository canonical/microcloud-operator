# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read MicroCeph's client configuration on the orchestrator for non-MicroCeph members."""

import configparser
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

MICROCEPH_CONF_DIR = Path("/var/snap/microceph/current/conf")
HOST_CEPH_DIR = Path("/etc/ceph")
CEPH_CONF_FILE = "ceph.conf"
ADMIN_KEYRING_FILE = "ceph.client.admin.keyring"
DEFAULT_CLIENT_USER = "admin"


class CephClientError(Exception):
    """Raised when Ceph client configuration or credentials cannot be read or written."""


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


def render_ceph_conf(config: CephClientConfig) -> str:
    """Render a client-only ceph.conf for a non-MicroCeph LXD host.

    Omits ``public_network`` and MicroCeph daemon-only keys so clients rely on
    kernel IPv6/IPv4 routing and work across multi-/64 Ceph access networks.
    """
    return (
        "# Generated by the microcloud charm, DO NOT EDIT.\n"
        "[global]\n"
        f"fsid = {config.fsid}\n"
        f"mon host = {config.monitors}\n"
        "auth allow insecure global id reclaim = false\n"
        f"ms bind ipv4 = {str(config.ipv4).lower()}\n"
        f"ms bind ipv6 = {str(config.ipv6).lower()}\n"
    )


def render_keyring(user: str, key: str) -> str:
    """Render a Ceph client keyring file for ``client.<user>``."""
    return f"# Generated by the microcloud charm, DO NOT EDIT.\n[client.{user}]\n\tkey = {key}\n"


def _write_atomic(path: Path, content: str, mode: int) -> bool:
    """Atomically write ``content`` to ``path`` with ``mode`` if content or mode changed."""
    try:
        if path.exists():
            current = path.read_text(encoding="utf-8")
            current_mode = path.stat().st_mode & 0o777
            if current == content and current_mode == mode:
                return False
    except OSError as exc:
        raise CephClientError(f"Cannot read existing {path}: {exc}") from exc

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise CephClientError(f"Cannot write {path}: {exc}") from exc
    return True


def sync_host_files(
    config: CephClientConfig,
    key: str,
    ceph_dir: Path = HOST_CEPH_DIR,
) -> bool:
    """Write ``ceph.conf`` (0644) and the client keyring (0600) under ``ceph_dir``.

    Returns True when either file was created or updated.
    """
    try:
        ceph_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(ceph_dir, 0o755)
    except OSError as exc:
        raise CephClientError(f"Cannot prepare {ceph_dir}: {exc}") from exc

    conf_changed = _write_atomic(
        ceph_dir / CEPH_CONF_FILE,
        render_ceph_conf(config),
        0o644,
    )
    keyring_changed = _write_atomic(
        ceph_dir / f"ceph.client.{config.user}.keyring",
        render_keyring(config.user, key),
        0o600,
    )
    return conf_changed or keyring_changed
