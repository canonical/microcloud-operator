"""Storage encryption with keys in Vault KV.

Skipped unless pytest runs with --encryption ("tox -e integration-encryption").
The units need Ubuntu 26.04 virtual machines with block storage: pass
--constraints "virt-type=virtual-machine" on LXD, where the default "loop"
directives give each unit a local and a Ceph disk. On MAAS, create pools for
the tagged partition and disks with --storage-pool, name them in
--local-storage and --ceph-storage, and place Vault with --vault-to.

The tests share one deployment: Vault, initialized, unsealed and authorized,
and MicroCloud in vault mode, which blocks until it is related to Vault and
then encrypts every disk before it joins the cluster.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import jubilant
import pytest
import yaml

from tests.integration.helpers import (
    DEPLOY_TIMEOUT_IN_SECONDS,
    MICROCLOUD_CHARM,
    VAULT,
    deploy_microcloud,
    deploy_vault,
    eventually,
    leader_unit,
    machine_error,
    reboot,
    seal_vault,
    snap_zfs,
    ssh,
    unit_names,
    unseal_vault,
    vault,
)

pytestmark = pytest.mark.encryption

BASE = "ubuntu@26.04"
VAULT_CHANNEL = "1.19/stable"
MOUNT = f"charm-{MICROCLOUD_CHARM}-storage"
UNLOCK_SERVICE = "microcloud-storage-unlock.service"
# The unlock service backs off to 5 minutes between attempts.
UNLOCK_TIMEOUT_IN_SECONDS = 7 * 60
NEEDS_VAULT = "storage-encryption=vault requires the vault-kv relation"


def encrypted_config() -> dict[str, str]:
    options = yaml.safe_load(Path("charmcraft.yaml").read_text())["config"]["options"]
    return {
        "snap-channel-microceph": options["snap-channel-microceph"]["default"],
        "ceph-cephfs": "false",
        "storage-encryption": "vault",
        "storage-wipe": "true",
        # The daily build of lxd-eken's staging branch has storage_zfs_encryption.
        "snap-channel-lxd": "latest/edge/eken",
    }


def key_status(juju: jubilant.Juju, unit: str) -> str:
    return snap_zfs(juju, unit, "zfs get -H -o value keystatus local").strip()


def key_available(juju: jubilant.Juju, unit: str) -> bool:
    # Until LXD imports the pool after a boot, "zfs get" fails.
    try:
        return key_status(juju, unit) == "available"
    except jubilant.TaskError:
        return False


def osds_up(juju: jubilant.Juju) -> bool:
    stat = json.loads(ssh(juju, leader_unit(juju), "microceph.ceph osd stat --format=json"))
    return stat["num_osds"] > 0 and stat["num_up_osds"] == stat["num_osds"]


def mappers(juju: jubilant.Juju, unit: str) -> list[str]:
    output = ssh(juju, unit, "ls /dev/mapper")
    return sorted(name for name in output.split() if name.startswith("crypt-"))


@pytest.mark.juju_setup
def test_deploy(
    juju: jubilant.Juju,
    charm_path: Path,
    constraints: dict[str, str],
    num_units: int,
    request: pytest.FixtureRequest,
) -> None:
    for pool in request.config.getoption("--storage-pool"):
        juju.cli("create-storage-pool", *pool.split())
    deploy_vault(juju, VAULT_CHANNEL, to=request.config.getoption("--vault-to"))
    deploy_microcloud(
        juju,
        charm_path,
        num_units=num_units,
        constraints=constraints,
        config=encrypted_config(),
        storage={
            "local": request.config.getoption("--local-storage"),
            "ceph": request.config.getoption("--ceph-storage"),
        },
        base=BASE,
    )

    # Without Vault, nothing is encrypted and the units wait for it.
    status = juju.wait(
        lambda status: (
            len(status.apps[MICROCLOUD_CHARM].units) == num_units
            and jubilant.all_blocked(status, MICROCLOUD_CHARM)
        ),
        error=lambda status: jubilant.any_error(status, MICROCLOUD_CHARM) or machine_error(status),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=15,
    )
    for unit in status.apps[MICROCLOUD_CHARM].units.values():
        assert unit.workload_status.message == NEEDS_VAULT

    juju.integrate(f"{MICROCLOUD_CHARM}:vault-kv", f"{VAULT}:vault-kv")
    juju.wait(
        lambda status: jubilant.all_active(status, MICROCLOUD_CHARM, VAULT),
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM, VAULT)
            or blocked_by_other_than(status, NEEDS_VAULT)
        ),
        timeout=2 * DEPLOY_TIMEOUT_IN_SECONDS,
        delay=30,
    )


def blocked_by_other_than(status: jubilant.Status, expected: str) -> bool:
    # The units stay blocked on the missing relation until its hooks run.
    return any(
        unit.workload_status.current == "blocked" and unit.workload_status.message != expected
        for unit in status.apps[MICROCLOUD_CHARM].units.values()
    )


def test_local_pool_is_encrypted_with_a_raw_key(juju: jubilant.Juju) -> None:
    for unit in unit_names(juju):
        output = snap_zfs(
            juju,
            unit,
            "zfs get -H -o property,value encryption,keystatus,keyformat,keylocation local",
        )
        values = dict(line.split("\t") for line in output.strip().splitlines())
        assert values == {
            "encryption": "aes-256-gcm",
            "keystatus": "available",
            "keyformat": "raw",
            "keylocation": "prompt",
        }, (unit, values)


def test_lxd_adopted_the_local_pool(juju: jubilant.Juju) -> None:
    for unit in unit_names(juju):
        # The pool's source is a per-member key, so ask about this member.
        pool = json.loads(
            ssh(juju, unit, 'lxc query "/1.0/storage-pools/local?target=$(hostname)"')
        )
        assert pool["driver"] == "zfs", (unit, pool)
        assert pool["status"] == "Created", (unit, pool)
        assert pool["config"]["zfs.pool_name"] == "local", (unit, pool)


def test_ceph_disks_are_luks_mappers(juju: jubilant.Juju) -> None:
    disks = ssh(juju, leader_unit(juju), "microceph disk list")
    for unit in unit_names(juju):
        opened = mappers(juju, unit)
        assert opened, f"{unit} has no LUKS mapper"
        for name in opened:
            assert f"/dev/mapper/{name}" in disks, (unit, name, disks)
            device = re.search(
                r"device:\s+(\S+)", ssh(juju, unit, f"cryptsetup status {name}")
            ).group(1)
            ssh(juju, unit, f"cryptsetup isLuks {device}")


def test_keys_are_in_the_units_part_of_the_mount(juju: jubilant.Juju) -> None:
    for unit in unit_names(juju):
        prefix = unit.replace("/", "-")
        assert vault(juju, f"kv list -format=json {MOUNT}/{prefix}/zfs") == '[\n  "local"\n]\n'
        luks = set(json.loads(vault(juju, f"kv list -format=json {MOUNT}/{prefix}/luks")))
        assert luks == {name.removeprefix("crypt-") for name in mappers(juju, unit)}


def test_ceph_keeps_no_osd_keys(juju: jubilant.Juju) -> None:
    keys = json.loads(ssh(juju, leader_unit(juju), "microceph.ceph config-key ls"))
    assert not [key for key in keys if "osd" in key and "dm-crypt" in key], keys


def test_a_reboot_unlocks_everything(juju: jubilant.Juju) -> None:
    unit = unit_names(juju)[-1]
    reboot(juju, unit)

    unlocked(juju, unit)
    pool = json.loads(ssh(juju, unit, "lxc query /1.0/storage-pools/local"))
    assert pool["status"] == "Created", pool
    assert ssh(juju, unit, f"systemctl show -p Result --value {UNLOCK_SERVICE}").strip() == (
        "success"
    )


def test_a_sealed_vault_holds_storage_until_unsealed(juju: jubilant.Juju) -> None:
    unit = unit_names(juju)[-1]
    seal_vault(juju)
    try:
        reboot(juju, unit)
        eventually(
            lambda: "retrying" in ssh(juju, unit, f"journalctl -b -u {UNLOCK_SERVICE}"),
            UNLOCK_TIMEOUT_IN_SECONDS,
            "the unlock service to retry",
        )
        assert not key_available(juju, unit)
        assert mappers(juju, unit) == []
    finally:
        unseal_vault(juju)
    unlocked(juju, unit)


def unlocked(juju: jubilant.Juju, unit: str) -> None:
    """Wait until ``unit``'s local pool key is loaded and every OSD is up."""
    eventually(
        lambda: key_available(juju, unit),
        UNLOCK_TIMEOUT_IN_SECONDS,
        f"the key of {unit}'s local pool",
    )
    eventually(lambda: osds_up(juju), UNLOCK_TIMEOUT_IN_SECONDS, "every OSD")

    eventually(
        lambda: key_status(juju, unit) == "available",
        UNLOCK_TIMEOUT_IN_SECONDS,
        f"the key of {unit}'s local pool after unsealing",
    )
    eventually(lambda: osds_up(juju), UNLOCK_TIMEOUT_IN_SECONDS, "every OSD after unsealing")
