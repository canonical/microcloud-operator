# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for resolving this unit's network settings."""

import ipaddress
import json
from unittest.mock import MagicMock, patch

import ops
import pytest

from network import UnitNetwork, format_listen_address, parse_listen_ip


def _network(*, config=None, binding=None):
    model = MagicMock(spec=ops.Model)
    model.get_binding.return_value = binding
    return UnitNetwork(model, config or {})


# ---------------------------------------------------------------------------
# binding_network (lazy .network property guard)
# ---------------------------------------------------------------------------


def test_binding_network_returns_none_when_network_access_raises():
    """Regression test: juju raises "no network config found for binding"
    lazily, when accessing binding.network -- not when calling
    get_binding() itself -- so both must be guarded by the same
    try/except or an unbound extra-binding crashes the install hook."""
    binding = MagicMock()
    type(binding).network = property(
        lambda self: (_ for _ in ()).throw(
            ops.ModelError('no network config found for binding "ovn-uplink"')
        )
    )

    assert _network(binding=binding).binding_network("ovn-uplink") is None


# ---------------------------------------------------------------------------
# ovn_uplink_interface (config-derived, per-unit OVN uplink interface name)
# ---------------------------------------------------------------------------


@pytest.fixture
def netdir(tmp_path):
    """Stand in for /sys/class/net, so tests decide which interfaces exist."""
    (tmp_path / "lo").mkdir()
    with patch("network.Path", lambda *parts: tmp_path.joinpath(*[str(p) for p in parts[1:]])):
        yield tmp_path


class TestOvnUplinkInterface:
    def test_plain_string_applies_to_every_unit(self):
        interface, problem = _network(
            config={"ovn-uplink-interface": "eth1"}
        ).ovn_uplink_interface()
        assert interface == "eth1"
        assert problem is None

    def test_an_interface_that_does_not_exist_is_reported(self, netdir):
        """MicroCloud drops an unknown uplink and forms a cluster with no UPLINK at all."""
        (netdir / "enp5s0").mkdir()

        with patch("network.microcloud.hostname", return_value="node1"):
            problem = _network().missing_uplink_interface("eth99")

        assert problem == (
            "ovn-uplink-interface 'eth99' does not exist on node1; interfaces: ['enp5s0']"
        )

    def test_mapping_resolves_own_hostname(self):
        unit_network = _network(config={"ovn-uplink-interface": "node1: eth1\nnode2: enp5s0\n"})

        with patch("network.microcloud.hostname", return_value="node2"):
            interface, problem = unit_network.ovn_uplink_interface()
        assert interface == "enp5s0"
        assert problem is None

    def test_mapping_missing_hostname_blocks(self):
        unit_network = _network(
            config={"ovn-uplink-interface": '{"node1": "eth1", "node2": "enp5s0"}'}
        )

        with patch("network.microcloud.hostname", return_value="node3"):
            interface, problem = unit_network.ovn_uplink_interface()
        assert interface == ""
        assert problem is not None
        assert "node3" in problem
        assert "node1" in problem
        assert "node2" in problem

    def test_invalid_yaml_blocks(self):
        interface, problem = _network(
            config={"ovn-uplink-interface": "{unbalanced: ["}
        ).ovn_uplink_interface()
        assert interface == ""
        assert problem is not None


# ---------------------------------------------------------------------------
# Network options (spaces with no interface: addresses provisioned on "lo")
# ---------------------------------------------------------------------------

CEPH_PUBLIC = "fd2b:5d1a:7c93:3::/64"
OVN_UNDERLAY = "fd2b:5d1a:7c93:1::/64"
OAM_ADDRESS = "fd2b:5d1a:7c93:2:0:1:0:5"


def _bound(address, subnet="fd2b:5d1a:7c93:2::/64"):
    """Return a binding whose network reports ``address`` in ``subnet``."""
    binding = MagicMock()
    binding.network.bind_address = ipaddress.ip_address(address) if address else None
    interface = MagicMock()
    interface.subnet = ipaddress.ip_network(subnet)
    binding.network.interfaces = [interface]
    return binding


def _lo(*addresses):
    """Patch the machine's addresses: each of ``addresses`` is a global /128 on "lo"."""
    entries = [
        {"family": "inet6", "scope": "global", "local": address, "prefixlen": 128}
        for address in addresses
    ]
    return patch(
        "loopback._run", return_value=json.dumps([{"ifname": "lo", "addr_info": entries}])
    )


class TestCephPool:
    def test_a_56_pool_uses_its_slot_0_64(self):
        network = _network(config={"ceph-internal-network": "fd2b:5d1a:7c93:300::/56"})
        assert network.configured_network("ceph-internal") == ipaddress.IPv6Network(
            "fd2b:5d1a:7c93:300::/64"
        )

    def test_the_address_is_looked_for_in_the_slot_0_64(self):
        network = _network(
            config={"ceph-public-network": "fd2b:5d1a:7c93:400::/56"},
            binding=_bound("fd2b:5d1a:7c93:1:0:1:0:5"),
        )
        # The second address is in the pool, outside its slot 0.
        with _lo("fd2b:5d1a:7c93:400::7", "fd2b:5d1a:7c93:401::7"):
            assert network.resolve_service_networks() is None
        assert network.space_address("ceph-public") == "fd2b:5d1a:7c93:400::7"
        assert network.space_cidr("ceph-public") == "fd2b:5d1a:7c93:400::/64"

    def test_ovn_underlay_does_not_take_a_pool(self):
        network = _network(config={"ovn-underlay-network": "fd2b:5d1a:7c93:200::/56"})
        assert network.configured_network("ovn-underlay") is None
        assert network.resolve_service_networks() == (
            "ovn-underlay-network: 'fd2b:5d1a:7c93:200::/56' is not an IPv6 /64"
        )

    def test_other_prefix_lengths_are_rejected(self):
        network = _network(config={"ceph-public-network": "fd2b:5d1a:7c93:400::/60"})
        assert network.resolve_service_networks() == (
            "ceph-public-network: 'fd2b:5d1a:7c93:400::/60' is not an IPv6 /64 or /56"
        )


class TestConfiguredNetwork:
    @pytest.mark.parametrize(
        "value",
        [
            "10.0.0.0/24",
            "fd2b:5d1a:7c93::/48",
            "fd2b:5d1a:7c93:3::1/64",
            "fd2b:5d1a:7c93:3::",
            "not a network",
        ],
    )
    def test_none_when_not_an_ipv6_64(self, value):
        network = _network(config={"ceph-public-network": value})
        assert network.configured_network("ceph-public") is None


class TestNetworkOptionsProblem:
    def test_none_when_no_option_is_set(self):
        assert _network(binding=_bound("10.0.0.1")).resolve_service_networks() is None

    def test_none_when_each_option_has_its_address_on_lo(self):
        network = _network(
            config={"ceph-public-network": CEPH_PUBLIC, "ovn-underlay-network": OVN_UNDERLAY},
            binding=_bound(OAM_ADDRESS),
        )
        with _lo("fd2b:5d1a:7c93:3::5", "fd2b:5d1a:7c93:1::5"):
            assert network.resolve_service_networks() is None

    def test_an_option_that_is_not_an_ipv6_64_is_named(self):
        network = _network(
            config={"ceph-internal-network": "10.0.0.0/24"}, binding=_bound(OAM_ADDRESS)
        )
        assert network.resolve_service_networks() == (
            "ceph-internal-network: '10.0.0.0/24' is not an IPv6 /64 or /56"
        )

    def test_an_option_without_its_address_on_lo_is_a_problem(self):
        network = _network(
            config={"ceph-public-network": CEPH_PUBLIC}, binding=_bound(OAM_ADDRESS)
        )
        with _lo():
            assert network.resolve_service_networks() == (
                f"Expected one provisioned /128 on lo in {CEPH_PUBLIC}, found 0"
            )

    def test_the_address_is_never_derived_from_the_cluster_address(self):
        network = _network(
            config={"ceph-public-network": CEPH_PUBLIC}, binding=_bound(OAM_ADDRESS)
        )
        with _lo():
            network.resolve_service_networks()
        assert network.space_address("ceph-public") == ""
        assert network.service_addresses() == {}


class TestSpaceAddress:
    def test_the_provisioned_address_when_the_option_is_set(self):
        network = _network(
            config={"ovn-underlay-network": OVN_UNDERLAY}, binding=_bound(OAM_ADDRESS)
        )
        with _lo("fd2b:5d1a:7c93:1::cafe"):
            assert network.resolve_service_networks() is None
        assert network.space_address("ovn-underlay") == "fd2b:5d1a:7c93:1::cafe"

    def test_binding_address_when_the_option_is_unset(self):
        network = _network(binding=_bound("10.0.0.7"))
        assert network.space_address("ovn-underlay") == "10.0.0.7"

    def test_empty_until_the_address_is_found(self):
        network = _network(
            config={"ovn-underlay-network": OVN_UNDERLAY}, binding=_bound(OAM_ADDRESS)
        )
        assert network.space_address("ovn-underlay") == ""


class TestSpaceCidr:
    def test_the_option_when_set(self):
        network = _network(
            config={"ceph-public-network": CEPH_PUBLIC}, binding=_bound(OAM_ADDRESS)
        )
        assert network.space_cidr("ceph-public") == CEPH_PUBLIC

    def test_the_binding_subnet_when_the_option_is_unset(self):
        network = _network(binding=_bound("10.42.0.7", subnet="10.42.0.0/24"))
        assert network.space_cidr("ceph-public") == "10.42.0.0/24"


class TestServiceAddresses:
    def test_one_address_per_configured_network(self):
        network = _network(
            config={"ceph-public-network": CEPH_PUBLIC, "ovn-underlay-network": OVN_UNDERLAY},
            binding=_bound(OAM_ADDRESS),
        )
        with _lo("fd2b:5d1a:7c93:3::5", "fd2b:5d1a:7c93:1::6"):
            assert network.resolve_service_networks() is None
        assert network.service_addresses() == {
            ipaddress.IPv6Network(CEPH_PUBLIC): ipaddress.IPv6Address("fd2b:5d1a:7c93:3::5"),
            ipaddress.IPv6Network(OVN_UNDERLAY): ipaddress.IPv6Address("fd2b:5d1a:7c93:1::6"),
        }

    def test_empty_when_no_option_is_set(self):
        network = _network(binding=_bound(OAM_ADDRESS))
        assert network.resolve_service_networks() is None
        assert network.service_addresses() == {}


class TestProvisionedAddresses:
    @pytest.mark.parametrize("oam", ["10.22.2.61", OAM_ADDRESS])
    def test_selects_existing_addresses_independently_of_oam(self, oam):
        config = {
            "microcloud-internal-network": "fd00:101::/64",
            "ceph-public-network": "fd00:400::/56",
            "ceph-internal-network": "fd00:300::/64",
            "ovn-underlay-network": "fd00:200::/64",
        }
        network = _network(config=config, binding=_bound(oam))
        # Each subnet uses a different suffix, independent of either OAM address.
        installed = [("101", "dead"), ("400", "7"), ("300", "cafe"), ("200", "5")]
        entries = [
            {
                "family": "inet6",
                "scope": "global",
                "local": f"fd00:{group}::{suffix}",
                "prefixlen": 128,
            }
            for group, suffix in installed + [("401", "77")]
        ]
        with patch(
            "loopback._run", return_value=json.dumps([{"ifname": "lo", "addr_info": entries}])
        ) as ip:
            assert network.resolve_service_networks() is None
            assert network.bind_address() == "fd00:101::dead"
            assert network.space_address("ovn-underlay") == "fd00:200::5"
            assert network.space_address("ceph-public") == "fd00:400::7"
            assert network.space_cidr("ceph-internal") == "fd00:300::/64"
            assert set(map(str, network.service_addresses().values())) == {
                f"fd00:{group}::{suffix}" for group, suffix in installed
            }
            ip.assert_called_once_with("ip", "-json", "-6", "address", "show", "scope", "global")
        with patch("loopback._run", return_value="[]"):
            assert "found 0" in network.resolve_service_networks()
            assert network.service_addresses() == {}

    def test_preserves_cluster_binding_without_an_internal_subnet(self):
        network = _network(binding=_bound("10.22.2.61"))
        assert network.resolve_service_networks() is None
        assert network.bind_address() == "10.22.2.61"

    @pytest.mark.parametrize("value", [True, False])
    def test_the_deprecated_option_changes_nothing(self, value):
        network = _network(
            config={
                "preconfigured-service-addresses": value,
                "ceph-public-network": CEPH_PUBLIC,
            },
            binding=_bound(OAM_ADDRESS),
        )
        with _lo("fd2b:5d1a:7c93:3::5"):
            assert network.resolve_service_networks() is None
        assert network.space_address("ceph-public") == "fd2b:5d1a:7c93:3::5"


class TestDPUAgentNetwork:
    def test_unset_leaves_dpu_agent_address_empty(self):
        network = _network(binding=_bound("10.22.2.10"))
        with patch("network._interface_links") as links:
            assert network.resolve_service_networks() is None
        assert network.dpu_agent_address() == ""
        links.assert_not_called()

    def test_selects_single_ipv4_address_on_host_interface(self):
        network = _network(config={"dpu-agent-network": "10.22.2.0/24"})
        links = [
            {
                "ifname": "lo",
                "addr_info": [
                    {"family": "inet", "scope": "host", "local": "127.0.0.1", "prefixlen": 8}
                ],
            },
            {
                "ifname": "eno1",
                "addr_info": [
                    {"family": "inet", "scope": "global", "local": "10.22.2.10", "prefixlen": 24},
                    {"family": "inet", "scope": "global", "local": "192.0.2.1", "prefixlen": 24},
                ],
            },
        ]
        with patch("network._interface_links", return_value=links) as mock_links:
            assert network.resolve_service_networks() is None
        mock_links.assert_called_once_with(4)
        assert network.dpu_agent_address() == "10.22.2.10"

    def test_selects_single_ipv6_address_on_host_interface(self):
        network = _network(config={"dpu-agent-network": "fd2b:5d1a:7c93::/64"})
        links = [
            {
                "ifname": "lo",
                "addr_info": [
                    {
                        "family": "inet6",
                        "scope": "host",
                        "local": "::1",
                        "prefixlen": 128,
                    }
                ],
            },
            {
                "ifname": "bond0",
                "addr_info": [
                    {
                        "family": "inet6",
                        "scope": "global",
                        "local": "fd2b:5d1a:7c93::10",
                        "prefixlen": 64,
                    },
                    {
                        "family": "inet6",
                        "scope": "link",
                        "local": "fe80::1",
                        "prefixlen": 64,
                    },
                ],
            },
        ]
        with patch("network._interface_links", return_value=links) as mock_links:
            assert network.resolve_service_networks() is None
        mock_links.assert_called_once_with(6)
        assert network.dpu_agent_address() == "fd2b:5d1a:7c93::10"

    def test_accepts_global_address_on_loopback(self):
        network = _network(config={"dpu-agent-network": "fd2b:5d1a:7c93::/64"})
        links = [
            {
                "ifname": "lo",
                "addr_info": [
                    {"family": "inet6", "scope": "host", "local": "::1", "prefixlen": 128},
                    {
                        "family": "inet6",
                        "scope": "global",
                        "local": "fd2b:5d1a:7c93::10",
                        "prefixlen": 128,
                    },
                ],
            }
        ]
        with patch("network._interface_links", return_value=links) as mock_links:
            assert network.resolve_service_networks() is None
        mock_links.assert_called_once_with(6)
        assert network.dpu_agent_address() == "fd2b:5d1a:7c93::10"

    @pytest.mark.parametrize(
        "value",
        ["10.22.2.10", "10.22.2.10/24", "fd2b:5d1a:7c93::1/64", "not-a-cidr"],
    )
    def test_rejects_invalid_cidr(self, value):
        network = _network(config={"dpu-agent-network": value})
        problem = network.resolve_service_networks()
        assert problem == f"dpu-agent-network: {value!r} is not a valid IPv4 or IPv6 CIDR"
        assert network.dpu_agent_address() == ""

    def test_blocks_when_zero_or_multiple_addresses_match(self):
        network = _network(config={"dpu-agent-network": "10.22.2.0/24"})
        with patch("network._interface_links", return_value=[]):
            assert "found 0" in network.resolve_service_networks()
        assert network.dpu_agent_address() == ""

        links = [
            {
                "ifname": "eno1",
                "addr_info": [
                    {"family": "inet", "scope": "global", "local": "10.22.2.10", "prefixlen": 24},
                    {"family": "inet", "scope": "global", "local": "10.22.2.11", "prefixlen": 24},
                ],
            }
        ]
        with patch("network._interface_links", return_value=links):
            assert "found 2" in network.resolve_service_networks()
        assert network.dpu_agent_address() == ""

    def test_blocks_when_address_is_tentative(self):
        network = _network(config={"dpu-agent-network": "fd2b:5d1a:7c93::/64"})
        links = [
            {
                "ifname": "bond0",
                "addr_info": [
                    {
                        "family": "inet6",
                        "scope": "global",
                        "local": "fd2b:5d1a:7c93::10",
                        "prefixlen": 64,
                        "tentative": True,
                    }
                ],
            }
        ]
        with patch("network._interface_links", return_value=links):
            assert "not ready" in network.resolve_service_networks()

    def test_format_listen_address(self):
        assert format_listen_address("10.22.2.10", 8443) == "10.22.2.10:8443"
        assert format_listen_address("fd2b:5d1a:7c93::10", 8443) == "[fd2b:5d1a:7c93::10]:8443"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("10.22.2.10:8443", "10.22.2.10"),
            ("10.22.2.10", "10.22.2.10"),
            ("[fd2b:5d1a:7c93::10]:8443", "fd2b:5d1a:7c93::10"),
            ("[fd2b:0000::0010]", "fd2b::10"),
            ("fd2b:5d1a:7c93::10", "fd2b:5d1a:7c93::10"),
            ("", ""),
            ("host.example.com:8443", ""),
        ],
    )
    def test_parse_listen_ip(self, raw, expected):
        assert parse_listen_ip(raw) == expected
