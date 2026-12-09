# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import pytest

import encryption


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, ("none", None)),
        ({"storage-encryption": "none"}, ("none", None)),
        ({"storage-encryption": "microceph"}, ("microceph", None)),
        ({"storage-encryption": ""}, ("none", None)),
        # The deprecated option alone maps to the mode it always meant.
        ({"storage-encrypt": True}, ("microceph", None)),
        ({"storage-encryption": "none", "storage-encrypt": True}, ("microceph", None)),
        (
            {"storage-encryption": "microceph", "storage-encrypt": True},
            ("microceph", "storage-encrypt is deprecated; unset it"),
        ),
        ({"storage-encryption": "vault"}, ("vault", None)),
        (
            {"storage-encryption": "luks"},
            ("none", "storage-encryption must be one of none, microceph, vault, not 'luks'"),
        ),
    ],
)
def test_resolve_mode(config, expected):
    assert encryption.resolve_mode(config) == expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({"storage-encryption": "microceph"}, True),
        ({"storage-encrypt": True}, True),
        # A unit blocked on its options enrolls nothing.
        ({"storage-encryption": "microceph", "storage-encrypt": True}, False),
        # The charm encrypts in vault mode, not MicroCeph.
        ({"storage-encryption": "vault"}, False),
    ],
)
def test_encrypts_ceph(config, expected):
    assert encryption.encrypts_ceph(config) is expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({"storage-encryption": "microceph"}, True),
        ({"storage-encryption": "vault"}, True),
        ({"storage-encrypt": True}, True),
        ({"storage-encryption": "luks"}, False),
    ],
)
def test_needs_dm_crypt(config, expected):
    assert encryption.needs_dm_crypt(config) is expected
