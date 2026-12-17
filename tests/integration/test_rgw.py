"""Integration tests for Ceph RADOS Gateway (RGW), TLS rotation and remote-objects.

Skipped unless pytest runs with --prodstack ("tox -e integration-rgw"), because
RGW creates RADOS pools and stores S3 objects, which needs machines with disks
(e.g. MAAS nodes via lxd-dev "just prodstack").

Tests share one module-scoped model and run in order:
1. Enable ceph-rgw without rgw-certificates: S3 on ceph-public only, pool + bucket I/O.
2. Integrate self-signed-certificates: HTTPS switch, CA bundle, port 80 closed.
3. Rotate CA via self-signed-certificates rotate-private-key with continuous I/O.
4. Remove the pinned endpoint unit (empty ceph-rgw-endpoint): pool moves to a survivor.
5. Disable ceph-rgw with a bucket present (blocks), then delete bucket (pool + RGW removed).
"""

from __future__ import annotations

import ipaddress
import json
import shlex
import textwrap
import time
from pathlib import Path

import jubilant
import pytest

from tests.integration.helpers import (
    DEPLOY_TIMEOUT_IN_SECONDS,
    MICROCLOUD_CHARM,
    agent_lost,
    cluster_app_data,
    deploy_microcloud,
    leader_unit,
    machine_error,
    run_action,
    ssh,
    unit_names,
    wait_active,
)

pytestmark = pytest.mark.prodstack

UNITS = 3
CA_APP = "self-signed-certificates"
POOL = "remote-objects"
BUCKET = "b1"
KEY_NAME = "test-rw"
CA_BUNDLE_PATH = "/var/snap/lxd/common/microcloud/rgw-ca.crt"
RGW_TIMEOUT_IN_SECONDS = 15 * 60

# Small stdlib-only AWS SigV4 PUT + GET script executed on a MicroCloud unit so
# the test machines need no extra S3 client packages.
_S3_ROUNDTRIP_SCRIPT = textwrap.dedent(
    """\
    import datetime, hashlib, hmac, ssl, sys, urllib.parse, urllib.request

    endpoint, bucket, obj_key, access_key, secret_key, payload, ca_file = sys.argv[1:8]
    body = payload.encode()
    body_hash = hashlib.sha256(body).hexdigest()
    empty_hash = hashlib.sha256(b"").hexdigest()

    ctx = None
    if endpoint.startswith("https://"):
        ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()

    def sign_and_send(method, path, data, payload_hash):
        parsed = urllib.parse.urlparse(endpoint)
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        host = parsed.netloc
        canonical_headers = f"host:{host}\\nx-amz-content-sha256:{payload_hash}\\nx-amz-date:{amz_date}\\n"
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\\n".join([method, path, "", canonical_headers, signed_headers, payload_hash])
        scope = f"{date_stamp}/us-east-1/s3/aws4_request"
        string_to_sign = "\\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()
        ])
        def _hmac(key, msg):
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()
        k_date = _hmac(("AWS4" + secret_key).encode(), date_stamp)
        k_region = _hmac(k_date, "us-east-1")
        k_service = _hmac(k_region, "s3")
        k_signing = _hmac(k_service, "aws4_request")
        sig = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
        auth = f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={sig}"
        req = urllib.request.Request(
            f"{endpoint.rstrip('/')}{path}",
            data=data,
            method=method,
            headers={
                "Host": host,
                "x-amz-date": amz_date,
                "x-amz-content-sha256": payload_hash,
                "Authorization": auth,
            },
        )
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            return resp.status, resp.read()

    path = f"/{bucket}/{obj_key}"
    status, _ = sign_and_send("PUT", path, body, body_hash)
    assert status in (200, 201), f"PUT failed: {status}"
    status, got = sign_and_send("GET", path, None, empty_hash)
    assert status == 200 and got == body, f"GET mismatch: {status} {got!r}"
    """
)


def _format_host(address: str) -> str:
    bare = address.strip("[]")
    try:
        is_v6 = ipaddress.ip_address(bare).version == 6
    except ValueError:
        is_v6 = ":" in bare
    return f"[{bare}]" if is_v6 else bare


def _pool_info(juju: jubilant.Juju) -> dict | None:
    output = ssh(
        juju,
        leader_unit(juju),
        f"sudo lxc query /1.0/storage-pools/{POOL} 2>/dev/null || true",
    ).strip()
    return json.loads(output) if output else None


def _unit_bind_addresses(juju: jubilant.Juju) -> dict[str, str]:
    addresses: dict[str, str] = {}
    for unit in unit_names(juju):
        results = run_action(juju, "status", unit)
        assert "rgw-bind-address" in results, results
        addresses[unit] = str(results["rgw-bind-address"]).strip()
    return addresses


def _cert_fingerprint(juju: jubilant.Juju, unit: str, bind_addr: str) -> str:
    target = f"{_format_host(bind_addr)}:443"
    return ssh(
        juju,
        unit,
        f"echo | openssl s_client -connect {shlex.quote(target)} 2>/dev/null "
        "| openssl x509 -noout -fingerprint -sha256",
    ).strip()


def _s3_roundtrip(
    juju: jubilant.Juju,
    unit: str,
    endpoint: str,
    access_key: str,
    secret_key: str,
    payload: str,
    *,
    ca_file: str = "",
) -> None:
    args = " ".join(
        shlex.quote(item)
        for item in (endpoint, BUCKET, "probe.txt", access_key, secret_key, payload, ca_file)
    )
    ssh(juju, unit, f"python3 -c {shlex.quote(_S3_ROUNDTRIP_SCRIPT)} {args}")


def _bucket_keys(juju: jubilant.Juju) -> tuple[str, str]:
    raw = ssh(
        juju,
        leader_unit(juju),
        f"sudo lxc storage bucket key show {POOL} {BUCKET} {KEY_NAME}",
    )
    access_key = secret_key = ""
    for line in raw.splitlines():
        if line.startswith("access-key:"):
            access_key = line.split(":", 1)[1].strip()
        elif line.startswith("secret-key:"):
            secret_key = line.split(":", 1)[1].strip()
    assert access_key and secret_key, raw
    return access_key, secret_key


@pytest.mark.juju_setup
def test_plaintext_rgw_and_bucket_io(
    juju: jubilant.Juju, charm_path: Path, request: pytest.FixtureRequest
) -> None:
    pool = request.config.getoption("--ceph-storage-pool")
    deploy_microcloud(
        juju,
        charm_path,
        num_units=UNITS,
        config={
            "snap-channel-microceph": "tentacle/candidate",
            "ceph-cephfs": "false",
            "ceph-rgw": "true",
        },
        storage={"ceph": f"{pool},1,4G"},
    )
    wait_active(juju)

    addresses = _unit_bind_addresses(juju)
    for unit, addr in addresses.items():
        host = _format_host(addr)
        code = ssh(juju, unit, f"curl -s -o /dev/null -w '%{{http_code}}' http://{host}/").strip()
        assert code == "200", (unit, addr, code)
        loopback_ok = ssh(
            juju,
            unit,
            "curl -s --connect-timeout 2 http://127.0.0.1/ >/dev/null && echo ok || echo no",
        ).strip()
        assert loopback_ok == "no", (unit, "RGW answered on loopback")

    pool_data = _pool_info(juju)
    assert pool_data is not None and pool_data["driver"] == "cephobject", pool_data
    endpoint = pool_data["config"]["cephobject.radosgw.endpoint"]
    assert endpoint.startswith("http://"), pool_data

    leader = leader_unit(juju)
    ssh(juju, leader, f"sudo lxc storage bucket create {POOL} {BUCKET}")
    ssh(
        juju,
        leader,
        f"sudo lxc storage bucket key create {POOL} {BUCKET} {KEY_NAME} --role read-write",
    )
    access_key, secret_key = _bucket_keys(juju)
    _s3_roundtrip(juju, leader, endpoint, access_key, secret_key, "plaintext-ok")


def test_integrate_tls_and_close_port_80(juju: jubilant.Juju) -> None:
    juju.deploy(CA_APP, channel="1/stable")
    juju.integrate(f"{MICROCLOUD_CHARM}:rgw-certificates", CA_APP)
    juju.wait(
        lambda status: (
            jubilant.all_active(status, MICROCLOUD_CHARM, CA_APP)
            and all(
                "plain HTTP" not in unit.workload_status.message
                for unit in status.apps[MICROCLOUD_CHARM].units.values()
            )
        ),
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM, CA_APP)
            or machine_error(status)
            or agent_lost(status, MICROCLOUD_CHARM, CA_APP)
        ),
        timeout=RGW_TIMEOUT_IN_SECONDS,
        delay=5,
    )

    pool_data = _pool_info(juju)
    assert pool_data is not None
    endpoint = pool_data["config"]["cephobject.radosgw.endpoint"]
    assert endpoint.startswith("https://"), pool_data
    assert pool_data["config"].get("cephobject.radosgw.endpoint_cert_file") == CA_BUNDLE_PATH

    addresses = _unit_bind_addresses(juju)
    for unit, addr in addresses.items():
        fp = _cert_fingerprint(juju, unit, addr)
        assert fp.startswith("sha256 Fingerprint="), (unit, fp)
        host = _format_host(addr)
        http_open = ssh(
            juju,
            unit,
            f"curl -s --connect-timeout 2 http://{host}/ >/dev/null && echo open || echo closed",
        ).strip()
        assert http_open == "closed", (unit, "port 80 still open after TLS switch")

    access_key, secret_key = _bucket_keys(juju)
    _s3_roundtrip(
        juju,
        leader_unit(juju),
        endpoint,
        access_key,
        secret_key,
        "tls-ok",
        ca_file=CA_BUNDLE_PATH,
    )


def test_ca_rotation_keeps_bucket_io_working(juju: jubilant.Juju) -> None:
    addresses = _unit_bind_addresses(juju)
    before = {unit: _cert_fingerprint(juju, unit, addr) for unit, addr in addresses.items()}
    pool_data = _pool_info(juju)
    assert pool_data is not None
    endpoint = pool_data["config"]["cephobject.radosgw.endpoint"]
    access_key, secret_key = _bucket_keys(juju)

    ca_leader = leader_unit(juju, CA_APP)
    task = juju.run(ca_leader, "rotate-private-key")
    assert task.success, task.message

    deadline = time.monotonic() + RGW_TIMEOUT_IN_SECONDS
    while True:
        _s3_roundtrip(
            juju,
            leader_unit(juju),
            endpoint,
            access_key,
            secret_key,
            "rotating",
            ca_file=CA_BUNDLE_PATH,
        )
        current = {unit: _cert_fingerprint(juju, unit, addr) for unit, addr in addresses.items()}
        if all(current[unit] != before[unit] for unit in addresses):
            break
        assert time.monotonic() < deadline, f"timed out waiting for RGW cert rotation: {current}"
        time.sleep(10)

    wait_active(juju)


def test_endpoint_unit_removal_fails_over_pool(juju: jubilant.Juju) -> None:
    app_data = cluster_app_data(juju)
    pinned = app_data["rgw-pinned-unit"]
    old_endpoint = app_data["rgw-endpoint"]
    juju.remove_unit(pinned)

    juju.wait(
        lambda status: (
            len(status.apps[MICROCLOUD_CHARM].units) == UNITS - 1
            and jubilant.all_active(status, MICROCLOUD_CHARM)
        ),
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM) or agent_lost(status, MICROCLOUD_CHARM)
        ),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=5,
    )

    pool_data = _pool_info(juju)
    assert pool_data is not None
    new_endpoint = pool_data["config"]["cephobject.radosgw.endpoint"]
    assert new_endpoint != old_endpoint, (old_endpoint, new_endpoint)
    access_key, secret_key = _bucket_keys(juju)
    _s3_roundtrip(
        juju,
        leader_unit(juju),
        new_endpoint,
        access_key,
        secret_key,
        "failover-ok",
        ca_file=CA_BUNDLE_PATH,
    )


def test_disable_blocked_with_bucket_then_succeeds_after_delete(juju: jubilant.Juju) -> None:
    juju.config(MICROCLOUD_CHARM, {"ceph-rgw": "false"})
    juju.wait(
        lambda status: any(
            unit.workload_status.current == "blocked"
            and "remote-objects has buckets; delete them before disabling RGW"
            in unit.workload_status.message
            for unit in status.apps[MICROCLOUD_CHARM].units.values()
        ),
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM) or agent_lost(status, MICROCLOUD_CHARM)
        ),
        timeout=RGW_TIMEOUT_IN_SECONDS,
        delay=5,
    )

    leader = leader_unit(juju)
    ssh(juju, leader, f"sudo lxc storage bucket delete {POOL} {BUCKET}")
    wait_active(juju, recovering=True)

    assert _pool_info(juju) is None
    for unit in unit_names(juju):
        services = ssh(juju, unit, "sudo microceph status")
        assert "rgw" not in services.lower(), (unit, services)
