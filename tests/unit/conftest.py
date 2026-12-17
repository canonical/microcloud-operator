# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import sys
from dataclasses import dataclass, field
from enum import Enum
from types import ModuleType
from unittest.mock import patch

import ops
import pytest

import cluster_relation


class _StubMode(Enum):
    UNIT = 1
    APP = 2


@dataclass(frozen=True)
class _StubCertificateRequestAttributes:
    common_name: str | None = None
    sans_dns: frozenset[str] | None = None
    sans_ip: frozenset[str] | None = None

    def __init__(
        self,
        common_name: str | None = None,
        sans_dns=None,
        sans_ip=None,
        **_kwargs,
    ) -> None:
        object.__setattr__(self, "common_name", common_name)
        object.__setattr__(self, "sans_dns", frozenset(sans_dns) if sans_dns else None)
        object.__setattr__(self, "sans_ip", frozenset(sans_ip) if sans_ip else None)


class _StubCertificateAvailableEvent(ops.EventBase):
    pass


class _StubCertificatesRequirerEvents(ops.ObjectEvents):
    certificate_available = ops.EventSource(_StubCertificateAvailableEvent)


class _StubTLSCertificatesRequiresV4(ops.Object):
    on = _StubCertificatesRequirerEvents()

    def __init__(
        self,
        charm: ops.CharmBase,
        relationship_name: str,
        certificate_requests: list,
        mode: _StubMode = _StubMode.UNIT,
        refresh_events: list | None = None,
        **_kwargs,
    ) -> None:
        super().__init__(charm, relationship_name)
        self.charm = charm
        self.relationship_name = relationship_name
        self.certificate_requests = list(certificate_requests)
        self.mode = mode
        self.refresh_events = list(refresh_events or [])
        self.sync_calls = 0
        self.assigned: tuple[object, object] = (None, None)

    def sync(self) -> None:
        self.sync_calls += 1

    def get_assigned_certificate(self, certificate_request):
        return self.assigned


@dataclass
class _StubCertificate:
    raw: str
    expiry_time: object = None
    validity_start_time: object = None
    is_ca: bool = False

    def __str__(self) -> str:
        return self.raw


@dataclass
class _StubProviderCertificate:
    certificate: _StubCertificate
    ca: _StubCertificate
    chain: list[_StubCertificate] = field(default_factory=list)
    revoked: bool | None = None


@dataclass
class _StubPrivateKey:
    raw: str

    def __str__(self) -> str:
        return self.raw


def _install_tls_certificates_stub() -> None:
    if "charms.tls_certificates_interface.v4.tls_certificates" in sys.modules:
        return
    stub = ModuleType("charms.tls_certificates_interface.v4.tls_certificates")
    stub.Mode = _StubMode  # type: ignore[attr-defined]
    stub.CertificateRequestAttributes = _StubCertificateRequestAttributes  # type: ignore[attr-defined]
    stub.TLSCertificatesRequiresV4 = _StubTLSCertificatesRequiresV4  # type: ignore[attr-defined]
    stub.Certificate = _StubCertificate  # type: ignore[attr-defined]
    stub.ProviderCertificate = _StubProviderCertificate  # type: ignore[attr-defined]
    stub.PrivateKey = _StubPrivateKey  # type: ignore[attr-defined]
    sys.modules.setdefault("charms", ModuleType("charms"))
    sys.modules.setdefault(
        "charms.tls_certificates_interface", ModuleType("charms.tls_certificates_interface")
    )
    sys.modules.setdefault(
        "charms.tls_certificates_interface.v4", ModuleType("charms.tls_certificates_interface.v4")
    )
    sys.modules["charms.tls_certificates_interface.v4.tls_certificates"] = stub


_install_tls_certificates_stub()


@pytest.fixture(autouse=True)
def _no_goal_state():
    """Keep unit tests from running the goal-state hook tool.

    None publishes every peer unit; a test of the filtering patches it itself.
    """
    with patch.object(cluster_relation, "goal_state_units", return_value=None):
        yield
