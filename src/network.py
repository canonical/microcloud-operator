# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""This unit's network: addresses and subnets from Juju space bindings or config, and its OVN uplink."""

import ipaddress
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import ops
import yaml

import loopback
import microcloud

# The option that gives each space's /64 where its addresses sit on "lo".
NETWORK_OPTIONS = {
    "microcloud-internal": "microcloud-internal-network",
    "ceph-public": "ceph-public-network",
    "ceph-internal": "ceph-internal-network",
    "ovn-underlay": "ovn-underlay-network",
}

DPU_AGENT_NETWORK_OPTION = "dpu-agent-network"

# Spaces whose option may also be a /56 pool. The host's own addresses use
# the pool's first /64, its slot 0; the other 255 /64s are left for per-OSD
# addresses.
POOL_BINDINGS = frozenset({"ceph-public", "ceph-internal"})
POOL_PREFIXLEN = 56


class NetworkError(Exception):
    """Raised when the machine's interface addresses cannot be read or used."""


def _interface_links(version: int) -> list[dict]:
    """Read global IPv4 or IPv6 addresses from iproute2."""
    flag = "-4" if version == 4 else "-6"
    command = ("ip", "-json", flag, "address", "show", "scope", "global")
    try:
        stdout = subprocess.run(
            command, capture_output=True, check=True, text=True, timeout=30
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise NetworkError(f"{' '.join(command)}: {exc.stderr.strip()}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise NetworkError(f"{' '.join(command)}: {exc}") from exc
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise NetworkError(f"ip address show: {exc}") from exc


def select_interface_address(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Select exactly one global address in ``network`` on a non-loopback host interface."""
    family = "inet" if network.version == 4 else "inet6"
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for link in _interface_links(network.version):
        ifname = link.get("ifname", "")
        if ifname == "lo":
            continue
        for info in link.get("addr_info", []):
            if info.get("family") != family or info.get("scope") != "global":
                continue
            address = ipaddress.ip_address(info["local"])
            if address in network:
                if info.get("tentative") or info.get("dadfailed"):
                    raise NetworkError(f"{address} on {ifname} is not ready")
                found.append(address)
    if len(found) != 1:
        raise NetworkError(
            f"Expected one global address in {network} on a host interface, found {len(found)}"
        )
    return found[0]


def format_listen_address(address: str, port: int) -> str:
    """Format an IP address and port as a canonical LXD listen address."""
    parsed = ipaddress.ip_address(address)
    host = f"[{parsed}]" if parsed.version == 6 else str(parsed)
    return f"{host}:{port}"


def parse_listen_ip(address: str) -> str:
    """Return the canonical bare IP from a LXD listen address, or "" if empty or not an IP."""
    raw = address.strip()
    if not raw:
        return ""
    host = raw
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return ""
        host = raw[1:end]
    elif raw.count(":") == 1:
        host, _ = raw.split(":", 1)
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return ""


def per_host_value(raw: str, option: str) -> tuple[str, str | None]:
    """Resolve a config option that is one value, or a mapping per hostname.

    Several options name something that differs per machine (an interface, a
    device path). Each accepts either a single value applied everywhere, or a
    YAML/JSON mapping of hostname to value; a unit missing from a mapping
    cannot guess, so it blocks.

    Returns (value, problem). "problem" is a human-readable status string if
    reconciliation should block; "value" is only meaningful when it is None.
    """
    raw = raw.strip()
    if not raw:
        return "", None

    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        return "", f"Cannot parse {option}: {exc}"

    if not isinstance(parsed, dict):
        return raw, None

    hostname = microcloud.hostname()
    value = parsed.get(hostname)
    if not value:
        known = sorted(str(key) for key in parsed)
        return "", (
            f"{option} is missing an entry for hostname {hostname!r}; known entries: {known}"
        )
    return str(value), None


class UnitNetwork:
    """Helper that resolves this unit's network settings from bindings and config."""

    def __init__(self, model: ops.Model, config: Mapping[str, Any]) -> None:
        self._model = model
        self._config = config
        self._selected: dict[ipaddress.IPv6Network, ipaddress.IPv6Address] = {}
        self._dpu_agent_address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None

    def bind_address(self) -> str:
        """Return the MicroCloud session address for this unit."""
        internal = self.configured_network("microcloud-internal")
        if internal is not None:
            return str(self._selected.get(internal, ""))
        return self.space_bind_address("cluster")

    def binding_network(self, binding_name: str) -> ops.Network | None:
        """Return the Network for the given endpoint, or None if unavailable.

        Both ``get_binding()`` and accessing its ``.network`` property can
        raise "ModelError: no network config found for binding ..." when the
        endpoint has no usable network info at all (e.g. an extra-binding
        left unbound with no default space fallback), so both must be
        guarded by the same try/except.
        """
        try:
            binding = self._model.get_binding(binding_name)
            if not binding:
                return None
            return binding.network
        except ops.ModelError:
            return None

    def space_bind_address(self, binding_name: str) -> str:
        """Return this unit's bind address for the given endpoint, if any.

        Since "network-get" is evaluated per-unit, binding an endpoint (e.g.
        the "ovn-underlay" extra-binding) to a Juju space naturally yields a
        different address per machine, unlike a single shared config value.
        Returns "" if the endpoint has no usable address (e.g. left unbound).
        """
        network = self.binding_network(binding_name)
        if not network or not network.bind_address:
            return ""
        return str(network.bind_address)

    def configured_network(self, binding_name: str) -> ipaddress.IPv6Network | None:
        """Return the /64 configured for the given space, or None.

        A Ceph space's option may instead be a /56 pool; its slot-0 /64 is
        returned. None also covers a value that is neither, which
        ``resolve_service_networks`` reports.
        """
        raw = str(self._config.get(NETWORK_OPTIONS.get(binding_name, ""), "")).strip()
        if not raw:
            return None
        try:
            network = ipaddress.ip_network(raw)
        except ValueError:
            return None
        if network.version != 6:
            return None
        if network.prefixlen == POOL_PREFIXLEN and binding_name in POOL_BINDINGS:
            return next(network.subnets(new_prefix=64))
        if network.prefixlen != 64:
            return None
        return network

    def configured_dpu_agent_network(
        self,
    ) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
        """Return the IPv4 or IPv6 subnet configured for DPU agent communication, or None."""
        raw = str(self._config.get(DPU_AGENT_NETWORK_OPTION, "")).strip()
        if not raw or "/" not in raw:
            return None
        try:
            return ipaddress.ip_network(raw, strict=True)
        except ValueError:
            return None

    def resolve_service_networks(self) -> str | None:
        """Return a problem if a space's network option cannot be used.

        Reads the provisioned addresses once per reconcile. The management
        address does not participate in their selection.
        """
        self._selected = {}
        self._dpu_agent_address = None
        networks = []
        for binding_name, option in NETWORK_OPTIONS.items():
            raw = str(self._config.get(option, "")).strip()
            if not raw:
                continue
            network = self.configured_network(binding_name)
            if network is None:
                accepted = "/64 or /56" if binding_name in POOL_BINDINGS else "/64"
                return f"{option}: {raw!r} is not an IPv6 {accepted}"
            networks.append(network)

        try:
            self._selected = loopback.select_provisioned(networks)
        except loopback.LoopbackError as exc:
            return str(exc)

        raw_dpu = str(self._config.get(DPU_AGENT_NETWORK_OPTION, "")).strip()
        if raw_dpu:
            dpu_network = self.configured_dpu_agent_network()
            if dpu_network is None:
                return f"{DPU_AGENT_NETWORK_OPTION}: {raw_dpu!r} is not a valid IPv4 or IPv6 CIDR"
            try:
                self._dpu_agent_address = select_interface_address(dpu_network)
            except NetworkError as exc:
                return str(exc)
        return None

    def dpu_agent_address(self) -> str:
        """Return this unit's resolved host IP for DPU agent communication, or "" if unset."""
        return str(self._dpu_agent_address) if self._dpu_agent_address is not None else ""

    def space_address(self, binding_name: str) -> str:
        """Return this unit's address in the given space, if any.

        A configured prefix selects a service /128 on loopback. Otherwise use
        the address from the Juju binding.
        """
        network = self.configured_network(binding_name)
        if network is None:
            return self.space_bind_address(binding_name)
        return str(self._selected.get(network, ""))

    def service_addresses(self) -> dict[ipaddress.IPv6Network, ipaddress.IPv6Address]:
        """Return this unit's provisioned address in each configured network."""
        return self._selected

    def space_cidr(self, binding_name: str) -> str:
        """Return the CIDR of the given space: its network option, or its binding's subnet."""
        network = self.configured_network(binding_name)
        if network is None:
            return self.space_network_cidr(binding_name)
        return str(network)

    def space_network_cidr(self, binding_name: str) -> str:
        """Return the CIDR of the subnet bound to the given extra-binding, if any.

        Lets operators point Ceph's public/internal network at a Juju space
        (via "juju deploy --bind") instead of hard-coding a CIDR. Returns ""
        if the endpoint has no usable subnet (e.g. left unbound).
        """
        network = self.binding_network(binding_name)
        if not network or not network.interfaces:
            return ""
        subnet = network.interfaces[0].subnet
        return str(subnet) if subnet else ""

    def ovn_uplink_interface(self) -> tuple[str, str | None]:
        """Resolve this unit's OVN uplink interface name.

        "ovn-uplink-interface" config is either a single interface name
        applied to every unit, or a YAML/JSON mapping of hostname to
        interface name (for hardware where the NIC name differs per
        machine). When it is a mapping, every unit must have an entry: a
        unit missing from the mapping cannot safely guess an interface
        name, so it must block rather than bootstrap without one (or
        silently omit the OVN uplink and produce a broken cluster).

        There is deliberately no extra-binding fallback here: Juju spaces
        only track addressed interfaces, but the OVN uplink NIC is
        normally a bare, L2-only interface with no IP, so "network-get"
        can never resolve it.

        Returns (interface, problem). "problem" is a human-readable status
        string if reconciliation should block; "interface" is only
        meaningful when "problem" is None.
        """
        raw = str(self._config.get("ovn-uplink-interface", ""))
        return per_host_value(raw, "ovn-uplink-interface")

    def missing_uplink_interface(self, interface: str) -> str | None:
        """Return a problem if ``interface`` is not a NIC on this machine.

        MicroCloud accepts an interface that does not exist and simply leaves
        the uplink out: the cluster then forms and reports ready while having
        no UPLINK network and no default OVN network at all, so nothing it
        hosts can reach the outside. A name that is not there is a typo, not
        a configuration.

        Only worth checking where the name is actually used, which is why the
        caller decides: with MicroOVN disabled the value is never read, and
        blocking on it would refuse a deployment that is perfectly valid.
        """
        if not interface or Path("/sys/class/net", interface).exists():
            return None

        present = sorted(
            path.name for path in Path("/sys/class/net").iterdir() if path.name != "lo"
        )
        return (
            f"ovn-uplink-interface {interface!r} does not exist on "
            f"{microcloud.hostname()}; interfaces: {present}"
        )
