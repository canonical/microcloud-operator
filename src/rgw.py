# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Ceph RADOS Gateway (RGW) management for the MicroCloud charm.

Each unit manages only its own gateway through MicroCeph's local control socket
so TLS private keys never leave the host or appear on a command line. The
orchestrator leader (pool owner) pins a single-unit endpoint when
``ceph-rgw-endpoint`` is empty and manages the cluster-wide LXD
``remote-objects`` ``cephobject`` storage pool.
"""

import http.client
import ipaddress
import json
import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

import ops

import cluster_relation
import lxd_cluster
import microcloud
import snap
from cluster import ClusterCoordinator
from cluster_relation import ClusterRelation
from microceph_api import (
    MicroCephAPIError,
    MicroCephAPIUnavailableError,
    MicroCephClient,
)
from network import UnitNetwork
from problems import Transient

logger = logging.getLogger(__name__)

REQUIRED_CAPABILITIES = frozenset({"placement-rgw", "rgw-bind-address"})

POOL_NAME = "remote-objects"
_POOL_KEY_ENDPOINT = "cephobject.radosgw.endpoint"
_POOL_KEY_CERT_FILE = "cephobject.radosgw.endpoint_cert_file"

# Peer unit databag keys.
_UNIT_KEY_STATE = "rgw-state"

# Peer application databag keys (orchestrator leader owned).
_APP_KEY_PINNED_UNIT = "rgw-pinned-unit"
_APP_KEY_ENDPOINT = "rgw-endpoint"
_APP_KEY_POOL_PRESENT = "rgw-pool-present"

_PROBE_TIMEOUT = 5.0


@dataclass
class UnitRgwState:
    """What this unit last applied to its local MicroCeph RGW service."""

    bind_address: str = ""
    ports: list[int] = field(default_factory=list)
    chain_sha256: str = ""
    expiry: str = ""
    validity_start: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "bind_address": self.bind_address,
                "ports": sorted(self.ports),
                "chain_sha256": self.chain_sha256,
                "expiry": self.expiry,
                "validity_start": self.validity_start,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | None) -> "UnitRgwState | None":
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Ignoring malformed RGW unit state: %r", raw)
            return None
        if not isinstance(data, dict):
            return None
        ports = data.get("ports")
        return cls(
            bind_address=str(data.get("bind_address", "")),
            ports=sorted(int(p) for p in ports) if isinstance(ports, list) else [],
            chain_sha256=str(data.get("chain_sha256", "")),
            expiry=str(data.get("expiry", "")),
            validity_start=str(data.get("validity_start", "")),
        )


def _set(data: ops.RelationDataContent, key: str, value: str | None) -> None:
    """Write ``key`` when changed, or remove it when empty."""
    if not value:
        data.pop(key, None)
    elif data.get(key) != value:
        data[key] = value


def validate_endpoint(raw: str) -> tuple[str, str | None]:
    """Validate ``ceph-rgw-endpoint`` and return ``(normalized_url, problem)``."""
    value = raw.strip()
    if not value:
        return "", None
    if any(ch.isspace() for ch in value):
        return "", "ceph-rgw-endpoint must be an http or https URL"
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "", "ceph-rgw-endpoint must be an http or https URL"
    if parsed.username is not None or parsed.password is not None:
        return "", "ceph-rgw-endpoint must be an http or https URL"
    try:
        _ = parsed.port
    except ValueError:
        return "", "ceph-rgw-endpoint must be an http or https URL"
    return value, None


def format_unit_endpoint(address: str, *, tls: bool) -> str:
    """Return ``http(s)://<address>`` with IPv6 addresses bracketed."""
    scheme = "https" if tls else "http"
    bare = address.strip("[]")
    try:
        is_v6 = ipaddress.ip_address(bare).version == 6
    except ValueError:
        is_v6 = ":" in bare
    host = f"[{bare}]" if is_v6 else bare
    return f"{scheme}://{host}"


def probe_rgw(bind_address: str, *, tls: bool, port: int, timeout: float = _PROBE_TIMEOUT) -> bool:
    """Return True if RGW answers an HTTP(S) GET / on ``bind_address``:``port``."""
    host = bind_address.strip("[]")
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=context
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/", headers={"Connection": "close"})
        response = conn.getresponse()
        response.read(256)
        return True
    except (OSError, http.client.HTTPException, ssl.SSLError):
        return False
    finally:
        conn.close()


class Rgw:
    """Manages local RGW gateways and the LXD ``remote-objects`` storage pool."""

    def __init__(
        self,
        charm: ops.CharmBase,
        coordinator: ClusterCoordinator,
        relations: ClusterRelation,
        network: UnitNetwork,
        client: MicroCephClient | None = None,
        probe: Callable[..., bool] = probe_rgw,
    ) -> None:
        self._charm = charm
        self._coordinator = coordinator
        self._relations = relations
        self._network = network
        self._client = client or MicroCephClient()
        self._probe = probe

    def enabled(self) -> bool:
        """Return True if ``ceph-rgw`` is enabled in charm config."""
        return bool(self._charm.config.get("ceph-rgw", False))

    def config_problem(self, *, is_orchestrator: bool) -> str | None:
        """Validate RGW config and application role before reconciliation."""
        if not self.enabled():
            return None
        if not is_orchestrator:
            return "ceph-rgw is only supported on the orchestrator application"
        if not snap.channel(self._charm.config, "microceph"):
            return "ceph-rgw needs MicroCeph"
        _, endpoint_problem = validate_endpoint(
            str(self._charm.config.get("ceph-rgw-endpoint", ""))
        )
        if endpoint_problem:
            return endpoint_problem
        return None

    def reconcile(self, *, is_orchestrator: bool) -> str | None:
        """Reconcile this unit's RGW service and, on the pool owner, ``remote-objects``.

        Returns a problem string (possibly ``Transient``) or None.
        """
        if not is_orchestrator:
            return None

        problem = self.config_problem(is_orchestrator=is_orchestrator)
        if problem:
            return problem

        want = self.enabled()
        recorded = self._own_state()

        if not want:
            return self._reconcile_disabled(recorded)

        try:
            caps = self._client.capabilities()
        except MicroCephAPIUnavailableError as exc:
            return Transient(f"Cannot query MicroCeph capabilities: {exc}")
        except MicroCephAPIError as exc:
            return f"Cannot query MicroCeph capabilities: {exc}"

        if not REQUIRED_CAPABILITIES.issubset(caps):
            return (
                "ceph-rgw needs MicroCeph with placement-rgw and rgw-bind-address "
                "(tentacle/candidate or later)"
            )

        bind_addr = self._network.space_address("ceph-public")
        if not bind_addr:
            return "ceph-rgw needs a ceph-public address"

        try:
            have = self._client.has_rgw(microcloud.hostname())
        except MicroCephAPIUnavailableError as exc:
            return Transient(f"Cannot query MicroCeph services: {exc}")
        except MicroCephAPIError as exc:
            return f"Cannot query MicroCeph services: {exc}"

        desired = UnitRgwState(bind_address=bind_addr, ports=[80])
        needs_apply = not have or recorded != desired
        if not needs_apply and not self._probe_serving(desired):
            # Gateway is in MicroCeph's service records but not answering; re-applying
            # restarts it.
            needs_apply = True

        if needs_apply:
            try:
                self._client.enable_rgw(bind_address=bind_addr, port=80)
            except MicroCephAPIUnavailableError as exc:
                return Transient(f"Cannot enable RGW: {exc}")
            except MicroCephAPIError as exc:
                return f"Cannot enable RGW: {exc}"
            self._record_own_state(desired)

        if self._charm.unit.is_leader():
            return self._reconcile_pool()
        return None

    def _reconcile_pool(self) -> str | None:
        """Pool owner picks the endpoint and creates or updates ``remote-objects``."""
        relation = self._coordinator.relation
        if relation is None:
            return None
        app_data = relation.data[self._charm.app]

        live_units = self._live_peer_units(relation)
        states = {
            unit.name: state
            for unit in live_units
            if (state := UnitRgwState.from_json(relation.data.get(unit, {}).get(_UNIT_KEY_STATE)))
            is not None
            and state.bind_address
            and state.ports
        }

        configured, _ = validate_endpoint(str(self._charm.config.get("ceph-rgw-endpoint", "")))
        if configured:
            endpoint = configured
            _set(app_data, _APP_KEY_PINNED_UNIT, None)
            _set(app_data, _APP_KEY_ENDPOINT, endpoint)
        else:
            pinned = app_data.get(_APP_KEY_PINNED_UNIT, "")
            if pinned not in states:
                pinned = next(iter(sorted(states)), "")
            if not pinned:
                return None
            endpoint = format_unit_endpoint(states[pinned].bind_address, tls=False)
            _set(app_data, _APP_KEY_PINNED_UNIT, pinned)
            _set(app_data, _APP_KEY_ENDPOINT, endpoint)

        expected = max(len(live_units), self._coordinator.expected_unit_count())
        if len(states) < expected:
            return None

        try:
            pool = lxd_cluster.storage_pool(POOL_NAME)
            if pool is None or pool.get("status") != "Created":
                members = [member.name for member in lxd_cluster.members()]
                lxd_cluster.create_cephobject_pool(POOL_NAME, members, endpoint)
            else:
                current_config = pool.get("config") or {}
                changes: dict[str, str] = {}
                if current_config.get(_POOL_KEY_ENDPOINT) != endpoint:
                    changes[_POOL_KEY_ENDPOINT] = endpoint
                if current_config.get(_POOL_KEY_CERT_FILE):
                    changes[_POOL_KEY_CERT_FILE] = ""
                if changes:
                    lxd_cluster.update_storage_pool_config(POOL_NAME, changes)
        except lxd_cluster.LXDClusterUnavailableError as exc:
            return Transient(f"Cannot reconcile {POOL_NAME}: {exc}")
        except lxd_cluster.LXDClusterError as exc:
            return f"Cannot reconcile {POOL_NAME}: {exc}"

        _set(app_data, _APP_KEY_POOL_PRESENT, "true")
        return None

    def _reconcile_disabled(self, recorded: UnitRgwState | None) -> str | None:
        relation = self._coordinator.relation
        app_data = relation.data[self._charm.app] if relation is not None else None
        pool_present = app_data is not None and app_data.get(_APP_KEY_POOL_PRESENT) == "true"

        if not snap.is_installed("microceph"):
            if self._charm.unit.is_leader() and pool_present:
                problem = self._remove_pool(app_data)
                if problem:
                    return problem
            if recorded is not None:
                self._record_own_state(None)
            return None

        try:
            have = self._client.has_rgw(microcloud.hostname())
        except MicroCephAPIUnavailableError as exc:
            if recorded is None and not pool_present:
                return None
            return Transient(f"Cannot query MicroCeph services: {exc}")
        except MicroCephAPIError as exc:
            if recorded is None and not pool_present:
                return None
            return f"Cannot query MicroCeph services: {exc}"

        if self._charm.unit.is_leader() and (pool_present or have or recorded is not None):
            problem = self._remove_pool(app_data)
            if problem:
                return problem
            pool_present = False

        if pool_present:
            # Wait until the pool owner has removed remote-objects before
            # stopping this unit's gateway.
            return None

        if have:
            try:
                self._client.disable_rgw()
            except MicroCephAPIUnavailableError as exc:
                return Transient(f"Cannot disable RGW: {exc}")
            except MicroCephAPIError as exc:
                return f"Cannot disable RGW: {exc}"

        if recorded is not None:
            self._record_own_state(None)
        return None

    def _remove_pool(self, app_data: ops.RelationDataContent | None) -> str | None:
        """Delete ``remote-objects`` if it exists and has no buckets."""
        try:
            pool = lxd_cluster.storage_pool(POOL_NAME)
            if pool is not None:
                if app_data is not None:
                    _set(app_data, _APP_KEY_POOL_PRESENT, "true")
                if lxd_cluster.storage_pool_buckets(POOL_NAME):
                    return f"{POOL_NAME} has buckets; delete them before disabling RGW"
                lxd_cluster.delete_storage_pool(POOL_NAME)
        except lxd_cluster.StoragePoolInUseError:
            return f"{POOL_NAME} has buckets; delete them before disabling RGW"
        except lxd_cluster.LXDClusterUnavailableError as exc:
            return Transient(f"Cannot remove {POOL_NAME}: {exc}")
        except lxd_cluster.LXDClusterError as exc:
            return f"Cannot remove {POOL_NAME}: {exc}"

        if app_data is not None:
            _set(app_data, _APP_KEY_POOL_PRESENT, None)
            _set(app_data, _APP_KEY_PINNED_UNIT, None)
            _set(app_data, _APP_KEY_ENDPOINT, None)
        return None

    def health_problem(self, *, is_orchestrator: bool) -> str | None:
        """Return ``RGW is not serving`` if RGW is enabled on this unit but unreachable."""
        if not is_orchestrator or not self.enabled():
            return None
        state = self._own_state()
        if state is None or not state.bind_address or not state.ports:
            return None
        try:
            have = self._client.has_rgw(microcloud.hostname())
        except MicroCephAPIError:
            return "RGW is not serving"
        if have and not self._probe_serving(state):
            return "RGW is not serving"
        return None

    def status_notes(self, *, is_orchestrator: bool) -> list[str]:
        """Return non-blocking RGW status warnings for this unit."""
        if not is_orchestrator or not self.enabled():
            return []
        state = self._own_state()
        if state is None:
            return []
        notes: list[str] = []
        if not state.chain_sha256:
            notes.append("RGW serves plain HTTP; integrate rgw-certificates")
        if self._charm.unit.is_leader():
            configured, _ = validate_endpoint(str(self._charm.config.get("ceph-rgw-endpoint", "")))
            relation = self._coordinator.relation
            pinned = (
                relation.data[self._charm.app].get(_APP_KEY_PINNED_UNIT, "")
                if relation is not None
                else ""
            )
            if not configured and pinned:
                notes.append("RGW endpoint is one unit; set ceph-rgw-endpoint for HA")
        return notes

    def status_details(self, *, is_orchestrator: bool) -> dict[str, str]:
        """Return RGW fields for the ``status`` action."""
        if not is_orchestrator or not self.enabled():
            return {}
        state = self._own_state()
        if state is None:
            return {}
        details: dict[str, str] = {}
        if state.bind_address:
            details["rgw-bind-address"] = state.bind_address
        if state.ports:
            details["rgw-ports"] = ",".join(str(p) for p in state.ports)
        relation = self._coordinator.relation
        if relation is not None:
            endpoint = relation.data[self._charm.app].get(_APP_KEY_ENDPOINT, "")
            if endpoint:
                details["rgw-endpoint"] = endpoint
        return details

    def _probe_serving(self, state: UnitRgwState) -> bool:
        if 443 in state.ports:
            return self._probe(state.bind_address, tls=True, port=443)
        if 80 in state.ports:
            return self._probe(state.bind_address, tls=False, port=80)
        return False

    def _live_peer_units(self, relation: ops.Relation) -> list[ops.Unit]:
        present = cluster_relation.goal_state_units()
        units = list(relation.units) + [self._charm.unit]
        if present is not None:
            units = [u for u in units if u.name in present or u == self._charm.unit]
        return sorted(units, key=lambda u: u.name)

    def _own_state(self) -> UnitRgwState | None:
        relation = self._coordinator.relation
        if relation is None:
            return None
        return UnitRgwState.from_json(relation.data[self._charm.unit].get(_UNIT_KEY_STATE))

    def _record_own_state(self, state: UnitRgwState | None) -> None:
        relation = self._coordinator.relation
        if relation is None:
            return
        _set(
            relation.data[self._charm.unit],
            _UNIT_KEY_STATE,
            None if state is None else state.to_json(),
        )
