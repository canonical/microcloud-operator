# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Ceph RADOS Gateway (RGW) management for the MicroCloud charm.

Each unit manages only its own gateway through MicroCeph's local control socket
so TLS private keys never leave the host or appear on a command line.
"""

import json
import logging
from dataclasses import dataclass, field

import ops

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

# Peer unit databag keys.
_UNIT_KEY_STATE = "rgw-state"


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


class Rgw:
    """Manages local RGW gateways on every orchestrator unit."""

    def __init__(
        self,
        charm: ops.CharmBase,
        coordinator: ClusterCoordinator,
        relations: ClusterRelation,
        network: UnitNetwork,
        client: MicroCephClient | None = None,
    ) -> None:
        self._charm = charm
        self._coordinator = coordinator
        self._relations = relations
        self._network = network
        self._client = client or MicroCephClient()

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
        return None

    def reconcile(self, *, is_orchestrator: bool) -> str | None:
        """Enable, update, or disable this unit's local RGW service.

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
        if not have or recorded != desired:
            try:
                self._client.enable_rgw(bind_address=bind_addr, port=80)
            except MicroCephAPIUnavailableError as exc:
                return Transient(f"Cannot enable RGW: {exc}")
            except MicroCephAPIError as exc:
                return f"Cannot enable RGW: {exc}"
            self._record_own_state(desired)

        return None

    def _reconcile_disabled(self, recorded: UnitRgwState | None) -> str | None:
        if not snap.is_installed("microceph"):
            if recorded is not None:
                self._record_own_state(None)
            return None

        try:
            have = self._client.has_rgw(microcloud.hostname())
        except MicroCephAPIUnavailableError as exc:
            # A cluster that never enabled RGW should not stall if MicroCeph's
            # socket is momentarily unavailable.
            if recorded is None:
                return None
            return Transient(f"Cannot query MicroCeph services: {exc}")
        except MicroCephAPIError as exc:
            if recorded is None:
                return None
            return f"Cannot query MicroCeph services: {exc}"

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
