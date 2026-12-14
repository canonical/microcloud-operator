# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for reading this unit's provisioned addresses on "lo"."""

import ipaddress
import json
import subprocess
from unittest.mock import patch

import pytest

import loopback

CEPH_PUBLIC = ipaddress.IPv6Network("fd2b:5d1a:7c93:3::/64")
PUBLIC_ADDRESS = ipaddress.IPv6Address("fd2b:5d1a:7c93:3:0:1:0:5")
OAM_ADDRESS = "fd2b:5d1a:7c93:2:0:1:0:5"


def _links(**interfaces):
    """Return ``ip -json address show`` output for the given interface addresses."""
    return json.dumps(
        [
            {
                "ifname": name,
                # As "ip" prints it: one object per address, and an empty one
                # for each address that "scope global" hides.
                "addr_info": [
                    {"family": "inet6", "local": address, "prefixlen": 128, "scope": "global"}
                    for address in addresses
                ]
                + [{}],
            }
            for name, addresses in interfaces.items()
        ]
    )


@pytest.fixture
def ip():
    """Fake ``ip``: answers the listing from ``ip.links`` and records every call."""
    calls = []

    def run(command, **kwargs):
        calls.append(list(command))
        output = run.links if "show" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    run.links = _links(eth0=[OAM_ADDRESS])
    run.calls = calls
    with patch("loopback.subprocess.run", side_effect=run):
        yield run


class TestReachable:
    def test_true_when_the_target_answers(self, ip):
        assert loopback.reachable("fd2b:5d1a:7c93:3:0:1:0:5", "fd2b:5d1a:7c93:3:0:1:0:6")
        assert ip.calls == [
            [
                "ping",
                "-6",
                "-c",
                "1",
                "-W",
                "2",
                "-I",
                "fd2b:5d1a:7c93:3:0:1:0:5",
                "fd2b:5d1a:7c93:3:0:1:0:6",
            ]
        ]

    def test_false_when_the_target_does_not_answer(self):
        error = subprocess.CalledProcessError(1, ["ping"], stderr="")
        with patch("loopback.subprocess.run", side_effect=error):
            assert not loopback.reachable("fd2b:5d1a:7c93:3:0:1:0:5", "fd2b:5d1a:7c93:3:0:1:0:6")


@pytest.mark.parametrize(
    ("interfaces", "error"),
    [
        ({"lo": []}, "found 0"),
        ({"lo": [str(PUBLIC_ADDRESS), "fd2b:5d1a:7c93:3::8"]}, "found 2"),
        ({"eth0": [str(PUBLIC_ADDRESS)]}, "must be a /128 on lo"),
    ],
)
def test_provisioned_address_must_be_unique_on_loopback(interfaces, error, ip):
    ip.links = _links(**interfaces)
    with pytest.raises(loopback.LoopbackError, match=error):
        loopback.select_provisioned([CEPH_PUBLIC])
    assert len(ip.calls) == 1
