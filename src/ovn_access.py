# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Configure LXD's access to OVN when a DPU application provides it."""

import logging

import ops

import cluster_relation
import lxd_cluster
import snap
from cluster import MODE_MEMBER, ClusterCoordinator
from dpu_relation import DPURelation, active_dpu_names, ovn_sources
from problems import Transient

logger = logging.getLogger(__name__)

CLEAR_CHANNEL = "DPUs run OVN; clear snap-channel-microovn"
STOP_SERVICES = "DPUs run OVN; stop MicroOVN's services other than bird"
HOST_CONFLICT = "OVN from both the hosts and the DPUs"
DPU_CONFLICT = "OVN from more than one DPU application"
MEMBER_SOURCE = "Relate the DPU OVN provider to the MicroCloud orchestrator"
WAITING_CONSTITUENTS = "Waiting for DPU constituents to be removed before clearing OVN access"

_MICROOVN_SNAP = "microovn"
_BIRD_SERVICE = "microovn.bird"
_NORTHBOUND = "network.ovn.northbound_connection"
_SOUTHBOUND = "network.ovn.southbound_connection"
_SOUTHBOUND_EXTENSION = "network_ovn_southbound_connection"
_CERTIFICATE_KEYS = {
    "ca-cert": "network.ovn.ca_cert",
    "client-cert": "network.ovn.client_cert",
    "client-key": "network.ovn.client_key",
}
_LXD_KEYS = (_NORTHBOUND, *_CERTIFICATE_KEYS.values())
_HOST_OVN = "ovn-host-services"
_APPLIED_SOURCE = "ovn-access-relation"


class OVNAccess:
    """Check that the hosts leave OVN to the DPUs and converge LXD's client config."""

    def __init__(
        self, charm: ops.CharmBase, dpus: DPURelation, coordinator: ClusterCoordinator
    ) -> None:
        self._charm = charm
        self._dpus = dpus
        self._coordinator = coordinator

    def before_formation(self) -> str | None:
        """Block this unit from starting or joining a cloud with another OVN source."""
        if not self._dpus.relations():
            return None
        if snap.channel(self._charm.config, "microovn"):
            return CLEAR_CHANNEL
        try:
            if self._host_ovn():
                return STOP_SERVICES
        except snap.SnapError:
            return Transient("Cannot read the host's MicroOVN services")
        return None

    @staticmethod
    def _host_ovn() -> bool:
        return snap.is_installed(_MICROOVN_SNAP) and any(
            active
            for service, (_, active) in snap.services(_MICROOVN_SNAP).items()
            if service != _BIRD_SERVICE
        )

    def reconcile(self) -> str | None:
        """Set or unset DPU-supplied OVN access after this unit's LXD has joined."""
        relations = self._dpus.relations()
        sources = ovn_sources(relations)
        peer = self._coordinator.relation
        leader = self._charm.unit.is_leader()
        if peer is None:
            return Transient("Waiting for the cluster peer relation") if sources else None
        app_data = peer.data[self._charm.app]
        applied = app_data.get(_APPLIED_SOURCE, "")
        applied_removed = bool(applied) and all(
            str(relation.id) != applied for relation in relations
        )

        try:
            if applied_removed:
                # Clearing this unit's peer key once its own DPUs are gone wakes
                # the leader so it does not wait for update-status to finish.
                if not self._dpus.pending_cleanup():
                    peer.data[self._charm.unit].pop(_HOST_OVN, None)
                if not leader:
                    return Transient(WAITING_CONSTITUENTS)
                keep = active_dpu_names(relations)
                if any(
                    c.type in ("", "dpu") and c.name not in keep
                    for c in lxd_cluster.constituents()
                ):
                    return Transient(WAITING_CONSTITUENTS)
                self._apply(dict.fromkeys(_LXD_KEYS, ""), "")
                app_data.pop(_APPLIED_SOURCE, None)
                applied = ""

            if len(sources) > 1:
                return DPU_CONFLICT
            if not sources:
                if applied:
                    return Transient("Waiting for DPU OVN access data")
                return None
            if self._coordinator.cluster_mode() == MODE_MEMBER:
                # The LXD settings are shared even when the Juju applications
                # have different leaders. Only the orchestrator owns them.
                return MEMBER_SOURCE

            source = sources[0]
            problem = self._check_hosts(
                peer, source.relation_id, wait_for_peers=applied != str(source.relation_id)
            )
            if problem or not leader:
                return problem

            if not source.southbound or not source.client_secret_id:
                return Transient("Waiting for DPU OVN access data")
            try:
                credentials = self._charm.model.get_secret(id=source.client_secret_id).get_content(
                    refresh=True
                )
            except ops.ModelError:
                return Transient("Waiting for the DPU OVN client secret")

            if not all(credentials.get(key) for key in _CERTIFICATE_KEYS):
                return Transient("Waiting for complete DPU OVN client credentials")

            config = {_NORTHBOUND: source.northbound}
            config.update(
                {lxd_key: credentials[key] for key, lxd_key in _CERTIFICATE_KEYS.items()}
            )
            self._apply(config, source.southbound)
            if applied != str(source.relation_id):
                app_data[_APPLIED_SOURCE] = str(source.relation_id)
            return None
        except lxd_cluster.LXDClusterUnavailableError as exc:
            logger.warning("Cannot configure LXD OVN access: %s", exc)
            return Transient("Cannot configure LXD OVN access; see juju debug-log")
        except lxd_cluster.LXDClusterError as exc:
            logger.error("Cannot configure LXD OVN access: %s", exc)
            return "Cannot configure LXD OVN access; see juju debug-log"

    def _check_hosts(
        self, peer: ops.Relation, source_id: int, *, wait_for_peers: bool
    ) -> str | None:
        local = self._charm.unit
        local_data = peer.data[local]
        try:
            host_ovn = self._host_ovn()
        except snap.SnapError:
            local_data.pop(_HOST_OVN, None)
            return Transient("Cannot read the host's MicroOVN services")
        # A newly related source needs a fresh check from each host.
        conflict, clear = f"{source_id}:conflict", f"{source_id}:clear"
        current = conflict if host_ovn else clear
        if local_data.get(_HOST_OVN) != current:
            local_data[_HOST_OVN] = current
        if host_ovn:
            return HOST_CONFLICT

        present = cluster_relation.goal_state_units() if peer.units else None
        states = {
            peer.data[unit].get(_HOST_OVN)
            for unit in peer.units
            if present is None or unit.name in present
        }
        if conflict in states:
            return HOST_CONFLICT
        if wait_for_peers and states - {clear}:
            return Transient("Waiting for peer MicroOVN service status")
        return None

    @staticmethod
    def _apply(config: dict[str, str], southbound: str) -> None:
        # Set Southbound only when LXD advertises the API extension.
        _, extensions = lxd_cluster.server_version()
        if _SOUTHBOUND_EXTENSION in extensions:
            config = config | {_SOUTHBOUND: southbound}
        current = lxd_cluster.server_config()
        if any(current.get(key, "") != value for key, value in config.items()):
            # Submit certificate and key together, including during rotation.
            lxd_cluster.update_server_config_via_socket(config)
