# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Ceph RADOS Gateway (RGW) management for the MicroCloud charm.

Each orchestrator unit manages only its own gateway through MicroCeph's local
control socket so TLS private keys never leave the host or appear on a command
line. The orchestrator leader (pool owner) manages the cluster-wide LXD
``remote-objects`` ``cephobject`` storage pool, distributes the RGW CA bundle
to every orchestrator and member unit, and arbitrates the one-unit-at-a-time
certificate rotation lock.
"""

import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import ssl
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import ops
from charms.tls_certificates_interface.v4.tls_certificates import (
    CertificateRequestAttributes,
    Mode,
    PrivateKey,
    ProviderCertificate,
    TLSCertificatesRequiresV4,
)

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

RGW_CERTIFICATES = "rgw-certificates"
REQUIRED_CAPABILITIES = frozenset({"placement-rgw", "rgw-bind-address"})

POOL_NAME = "remote-objects"
_POOL_KEY_ENDPOINT = "cephobject.radosgw.endpoint"
_POOL_KEY_CERT_FILE = "cephobject.radosgw.endpoint_cert_file"
CA_BUNDLE_PATH = Path("/var/snap/lxd/common/microcloud/rgw-ca.crt")

# Peer unit databag keys.
_UNIT_KEY_STATE = "rgw-state"
_UNIT_KEY_CAS = "rgw-cas"
_UNIT_KEY_CA_BUNDLE_SHA256 = "rgw-ca-bundle-sha256"
_UNIT_KEY_LOCK_REQUEST = "rgw-lock-request"

# Peer application databag keys (orchestrator leader owned).
_APP_KEY_PINNED_UNIT = "rgw-pinned-unit"
_APP_KEY_ENDPOINT = "rgw-endpoint"
_APP_KEY_POOL_PRESENT = "rgw-pool-present"
_APP_KEY_POOL_HTTPS = "rgw-pool-https"
_APP_KEY_TLS_EVER_ENABLED = "rgw-tls-ever-enabled"
_APP_KEY_CA_BUNDLE = "rgw-ca-bundle"
_APP_KEY_ROTATION_LOCK = "rgw-rotation-lock"

_PROBE_TIMEOUT = 5.0
_EXPIRY_WARNING_FRACTION = 0.1


@dataclass
class UnitRgwState:
    """What this unit last applied to its local MicroCeph RGW service."""

    bind_address: str = ""
    ports: list[int] = field(default_factory=list)
    chain_sha256: str = ""
    expiry: str = ""
    validity_start: str = ""
    served_cas: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(
            {
                "bind_address": self.bind_address,
                "ports": sorted(self.ports),
                "chain_sha256": self.chain_sha256,
                "expiry": self.expiry,
                "validity_start": self.validity_start,
                "served_cas": sorted(set(self.served_cas)),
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
        cas = data.get("served_cas")
        return cls(
            bind_address=str(data.get("bind_address", "")),
            ports=sorted(int(p) for p in ports) if isinstance(ports, list) else [],
            chain_sha256=str(data.get("chain_sha256", "")),
            expiry=str(data.get("expiry", "")),
            validity_start=str(data.get("validity_start", "")),
            served_cas=sorted({str(c).strip() for c in cas if str(c).strip()})
            if isinstance(cas, list)
            else [],
        )


def _set(data: ops.RelationDataContent, key: str, value: str | None) -> None:
    """Write ``key`` when changed, or remove it when empty."""
    if not value:
        data.pop(key, None)
    elif data.get(key) != value:
        data[key] = value


def _loads_json(raw: str | None, default: object) -> object:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Ignoring malformed RGW relation data: %r", raw)
        return default


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _lock_target(state: UnitRgwState) -> str:
    ports = ",".join(str(port) for port in sorted(state.ports))
    return f"{state.chain_sha256}:{ports}"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode("ascii")


def _format_iso(value: object) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value) if value else ""


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_date(raw: str) -> str:
    parsed = _parse_iso(raw)
    return parsed.strftime("%Y-%m-%d") if parsed is not None else raw


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _chain_pem(cert: ProviderCertificate) -> str:
    """Render the certificate chain in PEM format, leaf certificate first."""
    leaf = str(cert.certificate).strip()
    parts = [leaf]
    for item in cert.chain or []:
        pem = str(item).strip()
        if pem and pem not in parts:
            parts.append(pem)
    return "\n".join(parts) + "\n"


def _ca_pems(cert: ProviderCertificate) -> list[str]:
    """Return every CA certificate PEM that ``cert`` chains to, deduplicated."""
    cas: set[str] = set()
    ca_pem = str(cert.ca).strip()
    if ca_pem:
        cas.add(ca_pem)
    leaf = str(cert.certificate).strip()
    for item in cert.chain or []:
        pem = str(item).strip()
        if pem and pem != leaf and getattr(item, "is_ca", False):
            cas.add(pem)
    return sorted(cas)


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


def write_ca_bundle(path: Path, bundle: str) -> str:
    """Atomically write ``bundle`` to ``path`` (or remove it when empty) and return its SHA-256."""
    if not bundle:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return ""

    content = bundle.rstrip("\n") + "\n"
    digest = _sha256(content)
    with contextlib.suppress(OSError):
        if path.is_file() and _sha256(path.read_text()) == digest:
            return digest

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rgw-ca-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return digest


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
    """Manages local RGW gateways, TLS rotation, CA bundles, and ``remote-objects``."""

    def __init__(
        self,
        charm: ops.CharmBase,
        coordinator: ClusterCoordinator,
        relations: ClusterRelation,
        network: UnitNetwork,
        client: MicroCephClient | None = None,
        probe: Callable[..., bool] = probe_rgw,
        ca_bundle_path: Path = CA_BUNDLE_PATH,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._charm = charm
        self._coordinator = coordinator
        self._relations = relations
        self._network = network
        self._client = client or MicroCephClient()
        self._probe = probe
        self._ca_bundle_path = ca_bundle_path
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.certs = TLSCertificatesRequiresV4(
            charm,
            RGW_CERTIFICATES,
            certificate_requests=[],
            mode=Mode.UNIT,
            refresh_events=[charm.on.config_changed, charm.on.update_status],
        )

    def enabled(self) -> bool:
        """Return True if ``ceph-rgw`` is enabled in charm config."""
        return bool(self._charm.config.get("ceph-rgw", False))

    def _has_tls_relation(self) -> bool:
        return bool(self._charm.model.relations.get(RGW_CERTIFICATES))

    def config_problem(self, *, is_orchestrator: bool) -> str | None:
        """Validate RGW config and application role before reconciliation."""
        if not self.enabled():
            return None
        if not is_orchestrator:
            return "ceph-rgw is only supported on the orchestrator application"
        if not snap.channel(self._charm.config, "microceph"):
            return "ceph-rgw needs MicroCeph"
        endpoint, endpoint_problem = validate_endpoint(
            str(self._charm.config.get("ceph-rgw-endpoint", ""))
        )
        if endpoint_problem:
            return endpoint_problem
        if self._has_tls_relation() and endpoint and urlparse(endpoint).scheme == "http":
            return "ceph-rgw-endpoint must be https when rgw-certificates is integrated"
        return None

    def reconcile(self, *, is_orchestrator: bool) -> str | None:
        """Reconcile RGW, TLS certificates, CA bundle, and ``remote-objects``.

        On member applications this only syncs the RGW CA bundle published by
        the orchestrator. Returns a problem string (possibly ``Transient``) or
        None.
        """
        if not is_orchestrator:
            return self._reconcile_member_ca_bundle()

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

        relation = self._coordinator.relation
        app_data = relation.data[self._charm.app] if relation is not None else None
        tls_related = self._has_tls_relation()
        tls_ever = app_data is not None and app_data.get(_APP_KEY_TLS_EVER_ENABLED) == "true"

        cert: ProviderCertificate | None = None
        private_key: PrivateKey | None = None
        if tls_related:
            request = self._certificate_request(bind_addr)
            self._sync_certificate_request(request)
            cert, private_key = self._assigned_certificate(request)
        else:
            self.certs.certificate_requests = []
            if tls_ever or (recorded is not None and bool(recorded.chain_sha256)):
                if recorded is None or not recorded.chain_sha256:
                    return "rgw-certificates removed; integrate it to enable RGW"
                # Keep serving the last installed certificate; never fall back to plain HTTP.
                self._publish_own_cas(recorded.served_cas)
                self._clear_lock_request()
                if self._charm.unit.is_leader():
                    self._publish_ca_bundle()
                    self._arbitrate_rotation_lock()
                bundle_problem = self._reconcile_orchestrator_ca_bundle()
                if bundle_problem:
                    return bundle_problem
                if self._charm.unit.is_leader():
                    return self._reconcile_pool(tls_for_pool=True)
                return None

        # Publish served + pending CAs so every LXD member trusts a rotated CA
        # before any unit switches to it.
        served_cas = list(recorded.served_cas) if recorded is not None else []
        pending_cas = _ca_pems(cert) if cert is not None else []
        self._publish_own_cas(sorted(set(served_cas + pending_cas)))

        if self._charm.unit.is_leader():
            self._publish_ca_bundle()

        bundle_problem = self._reconcile_orchestrator_ca_bundle()
        if bundle_problem:
            return bundle_problem

        if self._charm.unit.is_leader():
            self._arbitrate_rotation_lock()

        # When rgw-certificates is integrated but no valid (non-revoked)
        # certificate has been issued yet, wait without falling back to HTTP.
        if tls_related and (cert is None or private_key is None):
            if self._charm.unit.is_leader():
                return self._reconcile_pool(tls_for_pool=tls_ever)
            return None

        pool_present = app_data is not None and app_data.get(_APP_KEY_POOL_PRESENT) == "true"
        pool_https = app_data is not None and app_data.get(_APP_KEY_POOL_HTTPS) == "true"

        if cert is not None and private_key is not None:
            chain_pem = _chain_pem(cert)
            chain_sha = _sha256(chain_pem)
            need_http = pool_present and not pool_https
            ports = [80, 443] if need_http else [443]
            desired = UnitRgwState(
                bind_address=bind_addr,
                ports=ports,
                chain_sha256=chain_sha,
                expiry=_format_iso(cert.certificate.expiry_time),
                validity_start=_format_iso(cert.certificate.validity_start_time),
                served_cas=pending_cas,
            )
        else:
            chain_pem = ""
            desired = UnitRgwState(bind_address=bind_addr, ports=[80])

        needs_apply = not have or recorded != desired
        if not needs_apply and not self._probe_serving(desired):
            needs_apply = True

        if needs_apply:
            lock_target = _lock_target(desired)
            need_lock = (
                have
                and cert is not None
                and (recorded is None or _lock_target(recorded) != lock_target)
            )
            if need_lock:
                self._request_rotation_lock(
                    target=lock_target,
                    expiry=recorded.expiry if recorded is not None else "",
                    cas=desired.served_cas,
                )
                if self._charm.unit.is_leader():
                    self._arbitrate_rotation_lock()
                if not self._holds_rotation_lock(lock_target):
                    if self._charm.unit.is_leader():
                        return self._reconcile_pool(tls_for_pool=tls_related or tls_ever)
                    return None

            try:
                if cert is not None and private_key is not None:
                    self._client.enable_rgw(
                        bind_address=bind_addr,
                        port=80 if 80 in desired.ports else 0,
                        ssl_port=443,
                        ssl_certificate=_b64(chain_pem),
                        ssl_private_key=_b64(str(private_key)),
                    )
                else:
                    self._client.enable_rgw(bind_address=bind_addr, port=80)
            except MicroCephAPIUnavailableError as exc:
                self._release_on_error()
                return Transient(f"Cannot enable RGW: {exc}")
            except MicroCephAPIError as exc:
                self._release_on_error()
                return f"Cannot enable RGW: {exc}"

            self._record_own_state(desired)
            self._clear_lock_request()
            self._publish_own_cas(desired.served_cas)
        else:
            self._clear_lock_request()

        if self._charm.unit.is_leader():
            if app_data is not None and self._any_unit_serves_tls():
                _set(app_data, _APP_KEY_TLS_EVER_ENABLED, "true")
                tls_ever = True
            self._publish_ca_bundle()
            bundle_problem = self._reconcile_orchestrator_ca_bundle()
            if bundle_problem:
                return bundle_problem
            self._arbitrate_rotation_lock()
            return self._reconcile_pool(tls_for_pool=tls_related or tls_ever)
        return None

    # ------------------------------------------------------------------
    # TLS certificate request helpers
    # ------------------------------------------------------------------

    def _certificate_request(self, bind_addr: str) -> CertificateRequestAttributes:
        endpoint, _ = validate_endpoint(str(self._charm.config.get("ceph-rgw-endpoint", "")))
        endpoint_host = (urlparse(endpoint).hostname or "") if endpoint else ""
        if not endpoint_host:
            return CertificateRequestAttributes(
                common_name=bind_addr, sans_ip=frozenset({bind_addr})
            )
        if _is_ip(endpoint_host):
            return CertificateRequestAttributes(
                common_name=endpoint_host,
                sans_ip=frozenset({bind_addr, endpoint_host}),
            )
        return CertificateRequestAttributes(
            common_name=endpoint_host,
            sans_dns=frozenset({endpoint_host}),
            sans_ip=frozenset({bind_addr}),
        )

    def _sync_certificate_request(self, request: CertificateRequestAttributes) -> None:
        if self.certs.certificate_requests != [request]:
            self.certs.certificate_requests = [request]
        self.certs.sync()

    def _assigned_certificate(
        self, request: CertificateRequestAttributes
    ) -> tuple[ProviderCertificate | None, PrivateKey | None]:
        cert, key = self.certs.get_assigned_certificate(request)
        if cert is None or key is None:
            return None, None
        # During self-signed-certificates rotate-private-key, old certificates
        # are briefly marked revoked=True before re-issuance. Keep serving the
        # installed certificate until the non-revoked replacement arrives.
        if cert.revoked:
            return None, None
        return cert, key

    # ------------------------------------------------------------------
    # CA bundle distribution
    # ------------------------------------------------------------------

    def _publish_own_cas(self, cas: list[str]) -> None:
        relation = self._coordinator.relation
        if relation is None:
            return
        cleaned = sorted({ca.strip() for ca in cas if ca.strip()})
        _set(
            relation.data[self._charm.unit],
            _UNIT_KEY_CAS,
            json.dumps(cleaned) if cleaned else None,
        )

    def _publish_ca_bundle(self) -> str:
        """Orchestrator leader builds and publishes the union of all units' CAs."""
        relation = self._coordinator.relation
        if relation is None or not self._charm.unit.is_leader():
            return ""
        cas: set[str] = set()
        for unit in self._live_peer_units(relation):
            raw = relation.data.get(unit, {}).get(_UNIT_KEY_CAS)
            parsed = _loads_json(raw, [])
            if isinstance(parsed, list):
                for item in parsed:
                    pem = str(item).strip()
                    if pem:
                        cas.add(pem)
        bundle = ("\n".join(sorted(cas)) + "\n") if cas else ""
        _set(relation.data[self._charm.app], _APP_KEY_CA_BUNDLE, bundle or None)
        self._relations.publish_rgw_ca_bundle(bundle or None)
        return bundle

    def _reconcile_orchestrator_ca_bundle(self) -> str | None:
        relation = self._coordinator.relation
        if relation is None:
            return None
        bundle = relation.data[self._charm.app].get(_APP_KEY_CA_BUNDLE, "")
        try:
            digest = write_ca_bundle(self._ca_bundle_path, bundle)
        except OSError as exc:
            return f"Cannot write RGW CA bundle {self._ca_bundle_path}: {exc}"
        _set(relation.data[self._charm.unit], _UNIT_KEY_CA_BUNDLE_SHA256, digest or None)
        return None

    def _reconcile_member_ca_bundle(self) -> str | None:
        facts = self._relations.facts()
        if facts is None:
            return None
        try:
            digest = write_ca_bundle(self._ca_bundle_path, facts.rgw_ca_bundle)
        except OSError as exc:
            return f"Cannot write RGW CA bundle {self._ca_bundle_path}: {exc}"
        self._relations.publish_rgw_ca_bundle_sha256(digest or None)
        return None

    def _all_members_ack_ca_bundle(self, expected_sha256: str) -> bool:
        """Return True if every clustered LXD member recorded ``expected_sha256``."""
        if not expected_sha256:
            return False
        relation = self._coordinator.relation
        if relation is None:
            return False
        live_units = self._live_peer_units(relation)
        if len(live_units) < self._coordinator.expected_unit_count():
            return False
        for unit in live_units:
            if relation.data.get(unit, {}).get(_UNIT_KEY_CA_BUNDLE_SHA256) != expected_sha256:
                return False
        for members_rel in self._relations.members_relations():
            cluster_fp = self._relations.published_fingerprint(members_rel)
            for member in self._relations.member_systems(members_rel):
                if not member.system.initialized:
                    continue
                if cluster_fp and member.fingerprint and member.fingerprint != cluster_fp:
                    continue
                if member.rgw_ca_bundle_sha256 != expected_sha256:
                    return False
        return True

    # ------------------------------------------------------------------
    # Rotation lock (leader-arbitrated, one unit at a time)
    # ------------------------------------------------------------------

    def _request_rotation_lock(self, *, target: str, expiry: str, cas: list[str]) -> None:
        relation = self._coordinator.relation
        if relation is None:
            return
        payload = json.dumps(
            {"target": target, "expiry": expiry, "cas": sorted(set(cas))},
            sort_keys=True,
        )
        _set(relation.data[self._charm.unit], _UNIT_KEY_LOCK_REQUEST, payload)

    def _clear_lock_request(self) -> None:
        relation = self._coordinator.relation
        if relation is None:
            return
        _set(relation.data[self._charm.unit], _UNIT_KEY_LOCK_REQUEST, None)

    def _release_on_error(self) -> None:
        self._clear_lock_request()
        if self._charm.unit.is_leader():
            self._arbitrate_rotation_lock()

    def _current_lock(self) -> tuple[str, str]:
        relation = self._coordinator.relation
        if relation is None:
            return "", ""
        raw = _loads_json(relation.data[self._charm.app].get(_APP_KEY_ROTATION_LOCK), None)
        if not isinstance(raw, dict):
            return "", ""
        return str(raw.get("unit", "")), str(raw.get("target", ""))

    def _holds_rotation_lock(self, target: str) -> bool:
        holder, lock_target = self._current_lock()
        return holder == self._charm.unit.name and lock_target == target

    def _arbitrate_rotation_lock(self) -> None:
        """Leader releases completed/stale locks and grants to earliest-expiring requester."""
        relation = self._coordinator.relation
        if relation is None or not self._charm.unit.is_leader():
            return
        app_data = relation.data[self._charm.app]
        live_units = self._live_peer_units(relation)
        live_by_name = {unit.name: unit for unit in live_units}

        requests: dict[str, dict] = {}
        states: dict[str, UnitRgwState] = {}
        for unit in live_units:
            data = relation.data.get(unit, {})
            state = UnitRgwState.from_json(data.get(_UNIT_KEY_STATE))
            if state is not None:
                states[unit.name] = state
            req = _loads_json(data.get(_UNIT_KEY_LOCK_REQUEST), None)
            if isinstance(req, dict) and req.get("target"):
                requests[unit.name] = req

        holder, target = self._current_lock()
        if holder:
            holder_state = states.get(holder)
            holder_req = requests.get(holder)
            done = holder_state is not None and _lock_target(holder_state) == target
            withdrawn = holder_req is None or str(holder_req.get("target", "")) != target
            if holder not in live_by_name or done or withdrawn:
                _set(app_data, _APP_KEY_ROTATION_LOCK, None)
                holder = ""

        if holder or not requests:
            return

        bundle = app_data.get(_APP_KEY_CA_BUNDLE, "")
        bundle_sha = _sha256(bundle) if bundle else ""
        bundle_acked = self._all_members_ack_ca_bundle(bundle_sha) if bundle_sha else False

        eligible: list[tuple[str, str, str]] = []
        for unit_name, req in requests.items():
            req_cas = [str(c).strip() for c in (req.get("cas") or []) if str(c).strip()]
            if req_cas and (not bundle_acked or any(ca not in bundle for ca in req_cas)):
                # Wait until every LXD member has written the CA bundle that
                # includes this unit's new CA before letting it rotate.
                continue
            expiry = str(req.get("expiry", ""))
            # Empty expiry (first TLS cert) or earliest ISO-8601 timestamp goes first.
            eligible.append((expiry, unit_name, str(req["target"])))

        if not eligible:
            return

        eligible.sort(key=lambda item: (item[0], item[1]))
        _, winner, winner_target = eligible[0]
        _set(
            app_data,
            _APP_KEY_ROTATION_LOCK,
            json.dumps({"unit": winner, "target": winner_target}, sort_keys=True),
        )

    # ------------------------------------------------------------------
    # LXD remote-objects pool
    # ------------------------------------------------------------------

    def _reconcile_pool(self, *, tls_for_pool: bool) -> str | None:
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

        expected = max(len(live_units), self._coordinator.expected_unit_count())
        if len(states) < expected:
            return None

        if tls_for_pool:
            all_tls = all(
                443 in state.ports and bool(state.chain_sha256) for state in states.values()
            )
            bundle = app_data.get(_APP_KEY_CA_BUNDLE, "")
            bundle_sha = _sha256(bundle) if bundle else ""
            if not all_tls or not self._all_members_ack_ca_bundle(bundle_sha):
                return None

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
            endpoint = format_unit_endpoint(states[pinned].bind_address, tls=tls_for_pool)
            _set(app_data, _APP_KEY_PINNED_UNIT, pinned)
            _set(app_data, _APP_KEY_ENDPOINT, endpoint)

        cert_file = str(self._ca_bundle_path) if tls_for_pool else ""

        try:
            pool = lxd_cluster.storage_pool(POOL_NAME)
            if pool is None or pool.get("status") != "Created":
                members = [member.name for member in lxd_cluster.members()]
                lxd_cluster.create_cephobject_pool(
                    POOL_NAME, members, endpoint, cert_file=cert_file
                )
            else:
                current_config = pool.get("config") or {}
                changes: dict[str, str] = {}
                if current_config.get(_POOL_KEY_ENDPOINT) != endpoint:
                    changes[_POOL_KEY_ENDPOINT] = endpoint
                if current_config.get(_POOL_KEY_CERT_FILE, "") != cert_file:
                    changes[_POOL_KEY_CERT_FILE] = cert_file
                if changes:
                    lxd_cluster.update_storage_pool_config(POOL_NAME, changes)
        except lxd_cluster.LXDClusterUnavailableError as exc:
            return Transient(f"Cannot reconcile {POOL_NAME}: {exc}")
        except lxd_cluster.LXDClusterError as exc:
            return f"Cannot reconcile {POOL_NAME}: {exc}"

        _set(app_data, _APP_KEY_POOL_PRESENT, "true")
        if tls_for_pool:
            _set(app_data, _APP_KEY_POOL_HTTPS, "true")
        return None

    def _reconcile_disabled(self, recorded: UnitRgwState | None) -> str | None:
        self.certs.certificate_requests = []
        relation = self._coordinator.relation
        app_data = relation.data[self._charm.app] if relation is not None else None
        pool_present = app_data is not None and app_data.get(_APP_KEY_POOL_PRESENT) == "true"

        if not snap.is_installed("microceph"):
            if self._charm.unit.is_leader() and pool_present:
                problem = self._remove_pool(app_data)
                if problem:
                    return problem
            self._clear_own_unit_data()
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
            return None

        if have:
            try:
                self._client.disable_rgw()
            except MicroCephAPIUnavailableError as exc:
                return Transient(f"Cannot disable RGW: {exc}")
            except MicroCephAPIError as exc:
                return f"Cannot disable RGW: {exc}"

        self._clear_own_unit_data()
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
            for key in (
                _APP_KEY_POOL_PRESENT,
                _APP_KEY_POOL_HTTPS,
                _APP_KEY_PINNED_UNIT,
                _APP_KEY_ENDPOINT,
                _APP_KEY_TLS_EVER_ENABLED,
                _APP_KEY_CA_BUNDLE,
                _APP_KEY_ROTATION_LOCK,
            ):
                _set(app_data, key, None)
        self._relations.publish_rgw_ca_bundle(None)
        return None

    def _clear_own_unit_data(self) -> None:
        self._record_own_state(None)
        self._publish_own_cas([])
        self._clear_lock_request()
        relation = self._coordinator.relation
        if relation is not None:
            _set(relation.data[self._charm.unit], _UNIT_KEY_CA_BUNDLE_SHA256, None)
        try:
            write_ca_bundle(self._ca_bundle_path, "")
        except OSError as exc:
            logger.warning("Cannot remove RGW CA bundle %s: %s", self._ca_bundle_path, exc)

    # ------------------------------------------------------------------
    # Health, status notes and status action details
    # ------------------------------------------------------------------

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
        elif not self._has_tls_relation():
            notes.append(
                f"rgw-certificates removed; RGW certificate expires {_format_date(state.expiry)}"
            )
        elif self._certificate_expiring_soon(state):
            notes.append(
                f"RGW certificate expires {_format_date(state.expiry)}; renewal not installed"
            )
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
        if state.expiry:
            details["rgw-cert-expiry"] = state.expiry
            holder, _ = self._current_lock()
            details["rgw-rotation-lock"] = "true" if holder == self._charm.unit.name else "false"
        return details

    def _certificate_expiring_soon(self, state: UnitRgwState) -> bool:
        start = _parse_iso(state.validity_start)
        end = _parse_iso(state.expiry)
        if start is None or end is None:
            return False
        total = (end - start).total_seconds()
        if total <= 0:
            return False
        remaining = (end - self._now()).total_seconds()
        return remaining < total * _EXPIRY_WARNING_FRACTION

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

    def _any_unit_serves_tls(self) -> bool:
        relation = self._coordinator.relation
        if relation is None:
            return False
        for unit in self._live_peer_units(relation):
            state = UnitRgwState.from_json(relation.data.get(unit, {}).get(_UNIT_KEY_STATE))
            if state is not None and state.chain_sha256:
                return True
        return False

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
