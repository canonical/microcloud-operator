# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The "lxd_dpu" relation between this charm and the DPUs in its hosts.

Each DPU in a host runs the microcloud-dpu charm, whose "host" endpoint
relates to this charm's "dpus" endpoint. Every pairing is between one DPU unit
and the MicroCloud unit of the LXD member it sits in, and uses unit databags.

Relation data
-------------
Each DPU unit publishes ``name`` (its constituent name), ``host`` (the LXD
member it belongs to), ``address`` (its agent's address) and, once it has
joined, ``joined``.

Each MicroCloud unit publishes ``member`` (its LXD member name),
``cluster-address`` (the host IP that LXD advertises in join tokens and that
the DPU agents accept LXD from — the host's IP in ``dpu-agent-network`` when
configured, or its selected cluster address otherwise) and ``tokens``: a JSON
object that maps each DPU unit waiting to join to the ID of a secret holding
its join token.

The DPU application publishes ``ovn-northbound``, ``ovn-southbound`` and
``ovn-client``, the ID of a secret with the CA and client credentials.

Join tokens
-----------
A MicroCloud unit issues a token only to a DPU whose ``host`` is its own
member, because LXD accepts a join only on the member that issued the token.
The token is a credential until used, so it goes in a secret owned by this
unit and granted to that DPU unit only, which expires with the token. Once the
DPU has joined and LXD trusts it, the unit removes the secret.
"""

import contextlib
import json
import logging
from dataclasses import dataclass

import ops

import lxd_cluster
from cluster import readable
from network import parse_listen_ip

logger = logging.getLogger(__name__)

DPUS = "dpus"

_KEY_MEMBER = "member"
_KEY_CLUSTER_ADDRESS = "cluster-address"
_KEY_TOKENS = "tokens"

_TOKEN_LABEL_PREFIX = "lxd-dpu-token-"
_TOKEN_FIELD = "token"


@dataclass(frozen=True)
class DPU:
    """A DPU unit, as its databag describes it."""

    unit: ops.Unit
    name: str
    host: str
    address: str
    joined: bool


@dataclass(frozen=True)
class OVNSource:
    """The DPU application's OVN connection data and client secret ID."""

    relation_id: int
    northbound: str
    southbound: str
    client_secret_id: str


def ovn_sources(relations: list[ops.Relation]) -> list[OVNSource]:
    """Read each OVN source, including ones whose credentials are still pending."""
    sources = []
    for relation in relations:
        if relation.app is None:
            continue
        data = relation.data[relation.app]
        northbound = data.get("ovn-northbound", "")
        if northbound:
            sources.append(
                OVNSource(
                    relation.id,
                    northbound,
                    data.get("ovn-southbound", ""),
                    data.get("ovn-client", ""),
                )
            )
    return sources


def active_dpu_names(relations: list[ops.Relation]) -> set[str]:
    """Return the constituent names of all DPU units across ``relations``."""
    names = set()
    for relation in relations:
        for unit in relation.units:
            dpu = _dpu(unit, relation.data[unit])
            if dpu is not None:
                names.add(dpu.name)
    return names


def _dpu(unit: ops.Unit, data: ops.RelationDataContent) -> DPU | None:
    name, host = data.get("name", ""), data.get("host", "")
    if not name or not host:
        return None
    return DPU(
        unit=unit,
        name=name,
        host=host,
        address=data.get("address", ""),
        joined=data.get("joined") == "true",
    )


def _set(data: ops.RelationDataContent, key: str, value: str) -> None:
    """Write ``value`` under ``key`` if it changed; an empty value removes the key."""
    if data.get(key, "") == value:
        return
    if value:
        data[key] = value
    else:
        data.pop(key, None)


class DPURelation(ops.Object):
    """This unit's side of the "dpus" relation."""

    _stored = ops.StoredState()

    def __init__(self, charm: ops.CharmBase) -> None:
        super().__init__(charm, DPUS)
        self._charm = charm
        # DPU unit -> constituent name, for every DPU this unit has paired or
        # issued a token to. A departed unit's databag cannot be read, so this
        # is how the unit finds what to remove.
        self._stored.set_default(owned={})
        # Problems found by the last reconcile, for the unit's status.
        self._notes: list[str] = []

    def relations(self) -> list[ops.Relation]:
        """Return the active "dpus" relations."""
        return [
            relation
            for relation in self._charm.model.relations[DPUS]
            if relation.active and readable(relation, self._charm.unit)
        ]

    def pending_cleanup(self) -> bool:
        """Return True while DPUs of a removed unit or relation still need removing."""
        active_units = {unit.name for relation in self.relations() for unit in relation.units}
        return bool(self._stored.owned.keys() - active_units)

    def reconcile(self, member: str, cluster_address: str) -> list[str]:
        """Publish this unit's member and cluster address, and pair the DPUs it owns.

        Removes the constituent of each DPU that has left, or of every DPU once
        the relation is removed. Returns the problems to report in the unit's
        status; none of them blocks the unit.
        """
        self._notes = []
        relations = self.relations()
        owned = dict(self._stored.owned)
        if not relations:
            for unit_name, name in sorted(owned.items()):
                try:
                    self._unpair(name)
                except lxd_cluster.LXDClusterError as exc:
                    logger.error("Cannot remove %s: %s", name, exc)
                    self._notes.append(f"cannot remove DPU {name}")
                    continue
                del owned[unit_name]
            self._stored.owned = owned
            return list(self._notes)

        existing = {
            constituent.name: constituent
            for constituent in lxd_cluster.constituents()
            if constituent.member == member
        }
        tokens: dict[int, dict[str, str]] = {}
        dpus: dict[str, tuple[ops.Relation, DPU]] = {}
        names: dict[str, str] = {}
        for relation in relations:
            data = relation.data[self._charm.unit]
            _set(data, _KEY_MEMBER, member)
            _set(data, _KEY_CLUSTER_ADDRESS, cluster_address)
            tokens[relation.id] = self._tokens(data)
            for unit in sorted(relation.units, key=lambda unit: unit.name):
                dpu = _dpu(unit, relation.data[unit])
                if dpu is None or dpu.host != member:
                    continue
                if dpu.name in names:
                    logger.warning(
                        "DPUs %s and %s are both named %s", names[dpu.name], unit.name, dpu.name
                    )
                    self._notes.append(f"DPUs {names[dpu.name]} and {unit.name} share a name")
                    continue
                names[dpu.name] = unit.name
                dpus[unit.name] = (relation, dpu)

        stale = set()
        for unit_name in sorted(owned.keys() - dpus.keys()):
            logger.info("DPU %s left", unit_name)
            name = owned[unit_name]
            try:
                self._unpair(name)
            except lxd_cluster.LXDClusterError as exc:
                logger.error("Cannot remove %s: %s", name, exc)
                self._notes.append(f"cannot remove DPU {name}")
                stale.add(name)
                continue
            del owned[unit_name]
            existing.pop(name, None)
            for relation_tokens in tokens.values():
                relation_tokens.pop(unit_name, None)

        for relation, dpu in dpus.values():
            if dpu.name in stale:
                continue
            try:
                self._pair(
                    relation,
                    dpu,
                    owned,
                    tokens[relation.id],
                    existing.get(dpu.name),
                    cluster_address,
                )
            except lxd_cluster.LXDClusterError as exc:
                logger.error("Cannot pair %s: %s", dpu.name, exc)
                self._notes.append(f"cannot pair DPU {dpu.name}")

        self._stored.owned = owned
        for relation in relations:
            relation_tokens = tokens[relation.id]
            _set(
                relation.data[self._charm.unit],
                _KEY_TOKENS,
                json.dumps(relation_tokens, sort_keys=True) if relation_tokens else "",
            )
        return list(self._notes)

    def _pair(
        self,
        relation: ops.Relation,
        dpu: DPU,
        owned: dict[str, str],
        tokens: dict[str, str],
        constituent: lxd_cluster.Constituent | None,
        cluster_address: str,
    ) -> None:
        """Move one DPU on towards trusted, updating ``owned`` and ``tokens`` in place."""
        unit = dpu.unit.name
        previous = owned.get(unit)
        if previous and previous != dpu.name:
            # The DPU was renamed: its old constituent is stale.
            self._unpair(previous)
            tokens.pop(unit, None)
        owned[unit] = dpu.name

        pending = tokens.get(unit)
        if pending:
            if constituent is not None and constituent.trusted and dpu.joined:
                self._remove_secret(pending)
                del tokens[unit]
                return
            if constituent is None and not self._token_matches_address(pending, cluster_address):
                logger.info(
                    "Revoking stale join token for %s; pairing address is now %s",
                    dpu.name,
                    cluster_address,
                )
                self._remove_constituent(dpu.name)
                self._remove_secret(pending)
                del tokens[unit]
            else:
                return

        if constituent is not None:
            if dpu.joined:
                # LXD probes each agent; this unit reports, and does not act.
                if constituent.trusted and not constituent.reachable:
                    self._notes.append(f"DPU {dpu.name} unreachable")
                return
            # The DPU forgot its pairing (refresh-pairing, or a new address),
            # so LXD's record of it is stale.
            logger.info("Re-pairing %s", dpu.name)
            self._remove_constituent(dpu.name)
        elif dpu.joined:
            # Removed in LXD on purpose; the DPU re-pairs with refresh-pairing.
            self._notes.append(f"DPU {dpu.name} not in LXD; run refresh-pairing on {unit}")
            return

        secret_id = self._issue(relation, dpu)
        if secret_id:
            tokens[unit] = secret_id

    def expired(self, secret: ops.Secret) -> bool:
        """Drop a join token that expired unused. Returns False if it is not one.

        LXD releases the name of an expired token, so the next reconcile issues
        a new one.
        """
        secret_id = secret.id or ""
        for relation in self.relations():
            data = relation.data[self._charm.unit]
            tokens = self._tokens(data)
            if secret_id in tokens.values():
                secret.remove_all_revisions()
                tokens = {unit: token for unit, token in tokens.items() if token != secret_id}
                _set(data, _KEY_TOKENS, json.dumps(tokens, sort_keys=True) if tokens else "")
                return True
        if not (secret.label or "").startswith(_TOKEN_LABEL_PREFIX):
            return False

        secret.remove_all_revisions()
        return True

    @staticmethod
    def _tokens(data: ops.RelationDataContent) -> dict[str, str]:
        try:
            tokens = json.loads(data.get(_KEY_TOKENS) or "{}")
        except json.JSONDecodeError:
            return {}
        return {str(unit): str(token) for unit, token in tokens.items()}

    def _issue(self, relation: ops.Relation, dpu: DPU) -> str | None:
        """Issue a join token for ``dpu`` and share it in a secret; return the secret ID."""
        try:
            token = lxd_cluster.add_constituent(dpu.name)
        except lxd_cluster.ConstituentConflictError as exc:
            # A token this unit issued in a hook that then lost track of it.
            try:
                secret = self._charm.model.get_secret(label=_TOKEN_LABEL_PREFIX + dpu.name)
                secret.grant(relation, unit=dpu.unit)
                return secret.get_info().id
            except ops.SecretNotFoundError:
                pass
            # Another DPU holds the name, or a token issued outside the charm is
            # pending: LXD keeps it until it expires.
            logger.warning("Cannot issue a join token for %s: %s", dpu.name, exc)
            self._notes.append(f"DPU name {dpu.name} is taken")
            return None
        except lxd_cluster.LXDClusterError as exc:
            logger.error("Cannot issue a join token for %s: %s", dpu.name, exc)
            self._notes.append(f"cannot pair DPU {dpu.name}")
            return None

        content = {_TOKEN_FIELD: token}
        label = _TOKEN_LABEL_PREFIX + dpu.name
        try:
            expire = lxd_cluster.token_expiry(token)
            try:
                # Left from a hook that failed after creating it.
                secret = self._charm.model.get_secret(label=label)
                secret.set_content(content)
                secret.set_info(expire=expire)
            except ops.SecretNotFoundError:
                secret = self._charm.unit.add_secret(content, label=label, expire=expire)
            secret.grant(relation, unit=dpu.unit)
        except (lxd_cluster.LXDClusterError, ops.ModelError) as exc:
            logger.error("Cannot share the join token for %s: %s", dpu.name, exc)
            self._notes.append(f"cannot pair DPU {dpu.name}")
            return None

        logger.info("Issued a join token for %s to %s", dpu.name, dpu.unit.name)
        return secret.id

    def _unpair(self, name: str) -> None:
        """Remove DPU ``name``'s constituent and any join token it holds."""
        self._remove_constituent(name)
        with contextlib.suppress(ops.SecretNotFoundError):
            self._charm.model.get_secret(label=_TOKEN_LABEL_PREFIX + name).remove_all_revisions()

    @staticmethod
    def _remove_constituent(name: str) -> None:
        logger.info("Removing constituent %s", name)
        lxd_cluster.remove_constituent(name)

    def _token_matches_address(self, secret_id: str, address: str) -> bool:
        """Return True if the pending token in ``secret_id`` advertises ``address``."""
        target = parse_listen_ip(address)
        if not target:
            return True
        try:
            secret = self._charm.model.get_secret(id=secret_id)
            token = secret.get_content(refresh=True).get(_TOKEN_FIELD, "")
        except ops.SecretNotFoundError:
            return False
        except ops.ModelError:
            return True
        if not token:
            return False
        try:
            token_ips = {parse_listen_ip(addr) for addr in lxd_cluster.token_addresses(token)}
        except lxd_cluster.LXDClusterError:
            return False
        return target in token_ips

    def _remove_secret(self, secret_id: str) -> None:
        with contextlib.suppress(ops.SecretNotFoundError):
            self._charm.model.get_secret(id=secret_id).remove_all_revisions()
