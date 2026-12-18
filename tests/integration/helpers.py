"""Shared helpers for the MicroCloud charm integration tests."""

from __future__ import annotations

import json
import shlex
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jubilant
import yaml

MICROCLOUD_CHARM = "microcloud"

# LXD-only profile.
#
# MicroCeph wants real block devices and MicroOVN wants openvswitch kernel
# modules; neither is dependable on a CI runner. Leaving both snap channels
# empty makes the charm omit the corresponding preseed sections entirely, which
# is also what lets the units run as LXD containers rather than virtual
# machines - a nested container has no spare disks to hand to Ceph anyway.
LXD_ONLY_CONFIG: dict[str, str] = {
    "snap-channel-microceph": "",
    "snap-channel-microovn": "",
}

# Forming or growing the cluster pulls the snaps on every new unit and runs a
# join session, well past jubilant's default wait. The slowest step on CI takes
# under ten minutes; anything much longer is stuck, and waiting for the full
# job timeout only hides why.
DEPLOY_TIMEOUT_IN_SECONDS = 20 * 60

ROLE = "control-plane"
DATABASE_ROLES = {"database-leader", "database-voter", "database-standby"}

# LXD applies role changes on its heartbeat and marks a member offline after
# its offline threshold, both well under a minute by default.
ROLE_TIMEOUT_IN_SECONDS = 5 * 60


def microceph_config() -> dict[str, str]:
    """Enable MicroCeph at the charm's default channel, without CephFS.

    MicroCloud can only add systems to a cluster that runs MicroCeph. CephFS
    needs OSDs, and these units have no disks to give it.
    """
    options = yaml.safe_load(Path("charmcraft.yaml").read_text())["config"]["options"]
    return {
        "snap-channel-microceph": options["snap-channel-microceph"]["default"],
        "ceph-cephfs": "false",
    }


def deploy_microcloud(
    juju: jubilant.Juju,
    charm_path: Path,
    num_units: int,
    constraints: dict[str, str] | None = None,
    config: dict[str, str] | None = None,
    app: str = MICROCLOUD_CHARM,
    orchestrator: bool = True,
    storage: dict[str, str] | None = None,
    base: str | None = None,
) -> None:
    """Deploy MicroCloud without waiting, so callers can test blocked states.

    The application forms its own cluster unless ``orchestrator`` is False,
    which deploys a member application to relate to an orchestrator.
    """
    if constraints:
        juju.cli("set-model-constraints", *[f"{k}={v}" for k, v in constraints.items()])

    juju.deploy(
        charm_path,
        app=app,
        num_units=num_units,
        config={
            **LXD_ONLY_CONFIG,
            "orchestrator": "true" if orchestrator else "false",
            **(config or {}),
        },
        storage=storage,
        base=base,
    )


def machine_error(status: jubilant.Status) -> bool:
    """Return True if Juju failed to create a machine.

    A unit on such a machine only ever reads "waiting for machine", so
    without this a wait runs its full timeout before failing. Running out of
    disk for a new container is the usual cause.
    """
    return any(
        machine.machine_status.current == "provisioning error"
        for machine in status.machines.values()
    )


def agent_lost(status: jubilant.Status, *apps: str) -> bool:
    """Return True if a unit of ``apps`` has lost its Juju agent.

    Such a unit never settles, so without this a wait runs its full timeout
    before failing.
    """
    return any(
        unit.juju_status.current == "lost"
        for app in apps
        if app in status.apps
        for unit in status.apps[app].units.values()
    )


def wait_active(juju: jubilant.Juju, *, recovering: bool = False) -> None:
    """Wait for convergence, allowing an old blocked status during recovery."""
    juju.wait(
        lambda status: jubilant.all_active(status, MICROCLOUD_CHARM),
        # A hook error is terminal: concierge disables automatic hook retries,
        # so without this the wait runs the full timeout before failing.
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM)
            or machine_error(status)
            or agent_lost(status, MICROCLOUD_CHARM)
            or (not recovering and jubilant.any_blocked(status, MICROCLOUD_CHARM))
        ),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=5,
    )


def ssh(juju: jubilant.Juju, unit: str, command: str) -> str:
    """Run ``command`` on ``unit`` and return its stdout.

    Uses "juju exec" rather than "juju ssh": Juju 4 no longer adds SSH keys to
    new models, and "juju exec" needs none on 3.6 or 4.x. It also allocates no
    pseudo-terminal, so the output is the same however pytest was started.
    Raises jubilant.TaskError if the command fails.
    """
    return juju.exec(command, unit=unit).stdout


def unit_names(juju: jubilant.Juju, app: str = MICROCLOUD_CHARM) -> list[str]:
    """Return every unit name of ``app``, sorted."""
    return sorted(juju.status().apps[app].units)


def leader_unit(juju: jubilant.Juju, app: str = MICROCLOUD_CHARM) -> str:
    """Return the name of the leader unit of ``app``."""
    for name, unit in juju.status().apps[app].units.items():
        if unit.leader:
            return name
    raise AssertionError(f"no leader unit found for {app}")


def run_action(juju: jubilant.Juju, action: str, unit: str | None = None) -> dict[str, Any]:
    """Run a charm action on the leader (or ``unit``) and return its results."""
    task = juju.run(unit or leader_unit(juju), action)
    assert task.success, f"action {action} failed: {task.message}"
    return task.results


def as_bool(value: Any) -> bool:
    """Coerce a Juju action result to a bool.

    Juju renders action results through YAML, so a boolean may come back as a
    real bool or as its string form depending on the client version.
    """
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "1")


def cluster_members(juju: jubilant.Juju, unit: str | None = None) -> list[dict[str, str]]:
    """Return the MicroCloud members reported by the "status" action."""
    results = run_action(juju, "status", unit)
    assert as_bool(results["initialized"]), f"MicroCloud is not initialized: {results}"
    assert "microcloud-members-error" not in results, results.get("microcloud-members-error")
    assert "microcloud-members" in results, f"status action reported no members: {results}"
    return json.loads(results["microcloud-members"])


def unit_hostnames(juju: jubilant.Juju, app: str = MICROCLOUD_CHARM) -> dict[str, str]:
    """Map each unit name to the hostname its machine reports.

    The charm matches Juju units to MicroCloud members on hostname, so the
    tests verify that same mapping rather than trusting unit ordering.
    """
    return {unit: ssh(juju, unit, "hostname").strip() for unit in unit_names(juju, app)}


def snap_installed(juju: jubilant.Juju, unit: str, snap: str) -> bool:
    """Return True if ``snap`` is installed on ``unit``'s machine.

    Matches the first column of ``snap list``, skipping its header row::

        Name        Version   Rev    Tracking       Publisher   Notes
        core24      20250808  1382   latest/stable  canonical   base
        lxd         6.5       35507  6/stable       canonical   -
        microcloud  2.1.0     1145   3/stable       canonical   -
    """
    # A transport error must fail the test, not masquerade as an absent snap.
    installed = ssh(juju, unit, "snap list")
    return any(line.split()[0] == snap for line in installed.splitlines()[1:] if line.split())


def member_addresses(juju: jubilant.Juju) -> dict[str, str]:
    """Map each MicroCloud member name to its address.

    A stable identity for the cluster, so a test can assert that an operation
    left membership untouched.
    """
    return {member["name"]: member["address"] for member in cluster_members(juju)}


def assert_membership(juju: jubilant.Juju, expected_count: int) -> None:
    """Check both the MicroCloud and LXD clusters against Juju."""
    hostnames = unit_hostnames(juju)
    assert len(hostnames) == expected_count, hostnames
    members = cluster_members(juju)
    assert len(members) == expected_count, members
    assert {member["name"] for member in members} == set(hostnames.values()), members
    for member in members:
        assert member["address"], member
        assert member["status"].upper() == "ONLINE", member

    lxd_members = json.loads(ssh(juju, leader_unit(juju), "sudo lxc cluster list --format json"))
    assert len(lxd_members) == expected_count, lxd_members
    assert {member["server_name"] for member in lxd_members} == set(hostnames.values())
    assert all(member["status"] == "Online" for member in lxd_members), lxd_members


def wait_units_active(juju: jubilant.Juju, count: int) -> None:
    """Wait until the application has ``count`` units, all of them active.

    Checking the count as well matters right after "juju add-unit": until the
    new units show up, the existing ones already read as all active.
    """

    def converged(status: jubilant.Status) -> bool:
        app = status.apps.get(MICROCLOUD_CHARM)
        return (
            app is not None
            and len(app.units) == count
            and jubilant.all_active(status, MICROCLOUD_CHARM)
        )

    juju.wait(
        converged,
        error=lambda status: (
            jubilant.any_error(status, MICROCLOUD_CHARM)
            or machine_error(status)
            or agent_lost(status, MICROCLOUD_CHARM)
            or jubilant.any_blocked(status, MICROCLOUD_CHARM)
        ),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=5,
    )


def microceph_members(juju: jubilant.Juju) -> set[str]:
    """Return the member names "microceph status" reports on the leader.

    Each member is summarised on a line of its own::

        MicroCeph deployment summary:
        - juju-5cdc9f-0 (10.42.254.71)
          Services: mds, mgr, mon
          Disks: 0
    """
    output = ssh(juju, leader_unit(juju), "sudo microceph status")
    return {line.split()[1] for line in output.splitlines() if line.startswith("- ")}


def leader_relations(juju: jubilant.Juju, app: str = MICROCLOUD_CHARM) -> list[dict]:
    """Return the relations of ``app``'s leader, as ``juju show-unit`` reports them."""
    unit = leader_unit(juju, app)
    info = json.loads(juju.cli("show-unit", unit, "--format", "json"))[unit]
    return info.get("relation-info", [])


def cluster_app_data(juju: jubilant.Juju) -> dict[str, str]:
    """Return the application data the charm shares on its peer relation."""
    relations = leader_relations(juju)
    for relation in relations:
        if relation["endpoint"] == "cluster":
            return relation.get("application-data", {})
    raise AssertionError(f"The leader has no cluster relation: {relations}")


def session_passphrase(juju: jubilant.Juju) -> str:
    """Return the join session passphrase the leader keeps in a Juju secret."""
    secret_id = cluster_app_data(juju)["session-passphrase-secret-id"]
    secret = json.loads(juju.cli("show-secret", secret_id, "--reveal", "--format", "json"))
    [details] = secret.values()
    content = details["content"]
    return (content.get("Data") or content.get("data"))["passphrase"]


def assert_no_session_state(juju: jubilant.Juju) -> None:
    """Check that no join session is left behind once the cluster converged.

    No session is still published for the units, no worker is still running
    on any of them, and the passphrase the preseed carries was never written
    to the charm's state or temporary files.
    """
    assert "join-session" not in cluster_app_data(juju), cluster_app_data(juju)

    # A worker exits right after the hook it fires, which may have only just
    # set the unit active.
    deadline = time.monotonic() + 60
    while True:
        workers = {
            unit: ssh(juju, unit, "pgrep -fa '[j]oin_session.py' || true").strip()
            for unit in unit_names(juju)
        }
        if not any(workers.values()) or time.monotonic() > deadline:
            break
        time.sleep(5)
    assert not any(workers.values()), workers

    # "juju exec" runs this command from a script under /tmp/juju-exec*, and
    # that script holds the passphrase, so the search skips those directories.
    # Juju refuses a command that contains "juju-exec", hence the brackets.
    pattern = shlex.quote(session_passphrase(juju))
    for unit in unit_names(juju):
        found = ssh(
            juju,
            unit,
            f"sudo grep -rlF --exclude-dir='juju-exe[c]*' -e {pattern} "
            "/var/lib/charm-microcloud /tmp 2>/dev/null || true",
        )
        assert not found.strip(), (unit, found)


def machine_zones(juju: jubilant.Juju, app: str = MICROCLOUD_CHARM) -> dict[str, str]:
    """Map each unit's hostname to the zone Juju reports for its machine.

    Juju renders the zone into the machine's hardware characteristics, e.g.
    "arch=amd64 cores=0 mem=0M availability-zone=node1".
    """
    status = json.loads(juju.cli("status", "--format", "json"))
    hostnames = unit_hostnames(juju)
    zones = {}
    for unit, details in status["applications"][app]["units"].items():
        hardware = status["machines"][details["machine"]].get("hardware", "")
        fields = dict(item.split("=", 1) for item in hardware.split() if "=" in item)
        zones[hostnames[unit]] = fields.get("availability-zone", "")
    return zones


def lxd_members(juju: jubilant.Juju) -> dict[str, dict[str, Any]]:
    """Map each LXD cluster member's name to its details, as LXD reports them."""
    output = ssh(juju, leader_unit(juju), "sudo lxc query /1.0/cluster/members?recursion=1")
    return {member["server_name"]: member for member in json.loads(output)}


def run_update_status(juju: jubilant.Juju, unit: str) -> None:
    """Run the update-status hook on ``unit`` now, instead of waiting for Juju."""
    charm_dir = f"/var/lib/juju/agents/unit-{unit.replace('/', '-')}/charm"
    juju.cli(
        "exec",
        "--unit",
        unit,
        "--",
        f"JUJU_DISPATCH_PATH=hooks/update-status {charm_dir}/dispatch",
    )


def roles(juju: jubilant.Juju) -> dict[str, set[str]]:
    """Map each LXD member to its roles."""
    return {name: set(member["roles"]) for name, member in lxd_members(juju).items()}


def database_members(current: dict[str, set[str]]) -> set[str]:
    return {name for name, member_roles in current.items() if member_roles & DATABASE_ROLES}


def role_holders(current: dict[str, set[str]]) -> set[str]:
    return {name for name, member_roles in current.items() if ROLE in member_roles}


def wait_for_roles(
    juju: jubilant.Juju, check: Callable[[dict[str, set[str]]], bool], what: str
) -> dict[str, set[str]]:
    """Poll LXD until ``check`` holds for the members' roles."""
    deadline = time.monotonic() + ROLE_TIMEOUT_IN_SECONDS
    while True:
        current = roles(juju)
        if check(current):
            return current
        assert time.monotonic() < deadline, f"timed out waiting for {what}: {current}"
        time.sleep(5)


# ---- Vault ----

VAULT = "vault"

# Runs on the Vault unit, as root. Initializes Vault with one key share on the
# first call, keeps the init output readable by root only, and unseals it.
_VAULT_ENV = (
    'export VAULT_ADDR="https://$(hostname -I | cut -d" " -f1):8200" VAULT_SKIP_VERIFY=true; '
)
_VAULT_INIT = (
    _VAULT_ENV
    + "umask 077; "
    + "[ -s /root/vault-init.json ] || "
    + "vault operator init -key-shares=1 -key-threshold=1 -format=json | cat > /root/vault-init.json; "
    + "vault operator unseal "
    + '"$(python3 -c \'import json; print(json.load(open("/root/vault-init.json"))["unseal_keys_b64"][0])\')"'
    + " >/dev/null"
)
_VAULT_TOKEN = (
    'python3 -c \'import json; print(json.load(open("/root/vault-init.json"))["root_token"])\''
)


def vault_unit(juju: jubilant.Juju) -> str:
    """Return the name of the Vault unit."""
    return unit_names(juju, VAULT)[0]


def vault(juju: jubilant.Juju, command: str) -> str:
    """Run the vault CLI on the Vault unit with the root token. Returns stdout."""
    return ssh(
        juju,
        vault_unit(juju),
        f'{_VAULT_ENV}VAULT_TOKEN="$({_VAULT_TOKEN})" vault {command}',
    )


def unseal_vault(juju: jubilant.Juju) -> None:
    """Initialize Vault on the first call, and unseal it."""
    ssh(juju, vault_unit(juju), _VAULT_INIT)


def seal_vault(juju: jubilant.Juju) -> None:
    """Seal Vault, so that it answers no request until it is unsealed."""
    vault(juju, "operator seal")


def deploy_vault(juju: jubilant.Juju, channel: str, to: str = "") -> None:
    """Deploy the vault charm, initialize and unseal it, and authorize the charm.

    ``to`` is a machine to add and deploy Vault to, such as "ssh:ubuntu@<ip>";
    without it, Vault gets a new machine of the model's cloud.
    """
    machine = None
    if to:
        before = set(juju.status().machines)
        juju.cli("add-machine", to)
        (machine,) = set(juju.status().machines) - before
    juju.deploy(VAULT, channel=channel, base="ubuntu@24.04", to=machine)
    juju.wait(
        lambda status: jubilant.all_blocked(status, VAULT),
        error=lambda status: jubilant.any_error(status, VAULT) or machine_error(status),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=10,
    )
    unseal_vault(juju)
    token = ssh(juju, vault_unit(juju), _VAULT_TOKEN).strip()
    secret = juju.add_secret("vault-token", {"token": token})
    del token
    juju.grant_secret(secret, VAULT)
    juju.run(vault_unit(juju), "authorize-charm", {"secret-id": str(secret)}, wait=300)
    juju.wait(
        lambda status: jubilant.all_active(status, VAULT),
        error=lambda status: jubilant.any_error(status, VAULT),
        timeout=DEPLOY_TIMEOUT_IN_SECONDS,
        delay=10,
    )


# The LXD snap's ZFS tools, run in LXD's mount namespace as the charm runs
# them: the hosts have no zfsutils-linux.
_SNAP_ZFS = (
    "v=$(cut -d. -f1-2 /sys/module/zfs/version); t=/snap/lxd/current/zfs-$v; "
    "nsenter --mount=/run/snapd/ns/lxd.mnt -- env "
    'LD_LIBRARY_PATH="$t/lib:/snap/lxd/current/lib:/snap/lxd/current/lib/x86_64-linux-gnu" '
    'PATH="$t/bin:/snap/lxd/current/bin:$PATH" '
)


def snap_zfs(juju: jubilant.Juju, unit: str, command: str) -> str:
    """Run a ZFS command, such as "zfs get ...", on ``unit``. Returns stdout."""
    return ssh(juju, unit, _SNAP_ZFS + command)


def reboot(juju: jubilant.Juju, unit: str) -> None:
    """Reboot ``unit``'s machine and wait until its agent answers again."""
    before = ssh(juju, unit, "cat /proc/sys/kernel/random/boot_id").strip()
    # In the background, so that "juju exec" returns before the machine goes.
    ssh(juju, unit, "nohup sh -c 'sleep 5; systemctl reboot' >/dev/null 2>&1 &")
    deadline = time.monotonic() + DEPLOY_TIMEOUT_IN_SECONDS
    while True:
        assert time.monotonic() < deadline, f"{unit} did not come back after a reboot"
        time.sleep(15)
        try:
            after = ssh(juju, unit, "cat /proc/sys/kernel/random/boot_id").strip()
        except (jubilant.CLIError, jubilant.TaskError):
            continue
        if after != before:
            return


def eventually(check: Callable[[], bool], timeout: float, what: str, delay: float = 10) -> None:
    """Wait until ``check`` returns True, failing with ``what`` after ``timeout`` seconds.

    A check that raises counts as not yet, because commands fail while a
    machine boots, such as "zfs get" before LXD imports its pool.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            if check():
                return
            last = None
        except (jubilant.CLIError, jubilant.TaskError, ValueError, KeyError) as e:
            last = e
        assert time.monotonic() < deadline, f"timed out waiting for {what}: {last!r}"
        time.sleep(delay)
