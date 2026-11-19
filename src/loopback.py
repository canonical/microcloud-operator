# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""This unit's addresses on "lo", for networks with no interface on the machine.

Whatever provisions the machine puts one global /128 on "lo" in each such
network and advertises it. The charm reads these addresses; it adds none and
writes no netplan.
"""

import ipaddress
import json
import subprocess
from collections.abc import Iterable


class LoopbackError(Exception):
    """Raised when the machine's addresses cannot be read or used."""


def _run(*command: str) -> str:
    try:
        return subprocess.run(
            command, capture_output=True, check=True, text=True, timeout=30
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise LoopbackError(f"{' '.join(command)}: {exc.stderr.strip()}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LoopbackError(f"{' '.join(command)}: {exc}") from exc


def _links() -> list[dict]:
    """Read global IPv6 addresses, including their interfaces and prefix lengths."""
    try:
        return json.loads(_run("ip", "-json", "-6", "address", "show", "scope", "global"))
    except json.JSONDecodeError as exc:
        raise LoopbackError(f"ip address show: {exc}") from exc


def select_provisioned(
    networks: Iterable[ipaddress.IPv6Network],
) -> dict[ipaddress.IPv6Network, ipaddress.IPv6Address]:
    """Select exactly one installed loopback /128 per service subnet."""
    matches = {network: [] for network in networks}
    if not matches:
        return {}
    for link in _links():
        for info in link.get("addr_info", []):
            if info.get("family") != "inet6" or info.get("scope") != "global":
                continue
            address = ipaddress.IPv6Address(info["local"])
            for network, found in matches.items():
                if address in network:
                    if link["ifname"] != "lo" or info.get("prefixlen") != 128:
                        raise LoopbackError(
                            f"{address} in {network} must be a /128 on lo (found on {link['ifname']})"
                        )
                    if info.get("tentative") or info.get("dadfailed"):
                        raise LoopbackError(f"{address} on lo is not ready")
                    found.append(address)
    for network, found in matches.items():
        if len(found) != 1:
            raise LoopbackError(
                f"Expected one provisioned /128 on lo in {network}, found {len(found)}"
            )
    return {network: found[0] for network, found in matches.items()}


def host_addresses() -> dict[str, set[ipaddress.IPv6Address]]:
    """Return this machine's global IPv6 addresses, by interface."""
    addresses: dict[str, set[ipaddress.IPv6Address]] = {}
    for link in _links():
        for addr in link.get("addr_info", []):
            # "ip" leaves an empty object for each address the scope filter hides.
            if addr.get("family") != "inet6" or addr.get("scope") != "global":
                continue
            try:
                address = ipaddress.IPv6Address(addr.get("local", ""))
            except ValueError:
                continue
            addresses.setdefault(link.get("ifname", ""), set()).add(address)
    return addresses


def reachable(source: str, target: str) -> bool:
    """Return True if ``target`` answers a ping sent from ``source``.

    An answer needs a route in both directions, so it shows that both
    addresses are advertised.
    """
    try:
        _run("ping", "-6", "-c", "1", "-W", "2", "-I", source, target)
    except LoopbackError:
        return False
    return True
