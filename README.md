# MicroCloud charm for MAAS

This charm deploys MicroCloud using Juju.

## Build the charm

* Install `charmcraft` to build the charm: `snap install charmcraft --classic`
* Build the charm: `charmcraft pack`
  * For example use `--platform ubuntu@24.04:amd64` to only build the charm for a specific base and architecture

## Deploy the charm

Run `juju deploy <charm> --config orchestrator=true`.

The application with `orchestrator=true` starts the MicroCloud cluster. Without it, units wait for an `orchestrator` relation and never form a cluster of their own.

## Host CPU pools

Host CPU pool planning and enforcement is disabled by default. To enable it,
set `enable-host-cpu-pools=true` when deploying each application that should
manage CPU pools. The host and component combination must have a validated
profile; otherwise the unit blocks before joining. No host profiles are
currently validated, so enabling this option blocks setup on every host.

For example, to opt in a new application once a matching profile is available:

```sh
juju deploy <charm> microcloud --config orchestrator=true \
    --config enable-host-cpu-pools=true
```

The option applies only to new units. It cannot enable CPU pools on an
existing unmanaged member or after an unmanaged unit has started installing.
Turning it off does not remove an existing policy or stop the charm from
managing it. If setup has changed the host, the unit continues or recovers
that setup; otherwise it returns to normal deployment.

### Planning and enforcement

The charm selects an internal, versioned profile from the host's architecture,
CPU model and topology, and the enabled components. It assigns whole physical
cores, including their sibling threads, to LXD, the enabled MicroCeph and
MicroOVN services, and host housekeeping. It considers NUMA and device locality
and shared caches. The charm does not accept a user-supplied CPU allocation.
Unsupported hardware, unvalidated profiles, insufficient eligible CPUs and
incomplete topology block setup.

The host needs cgroup v2, snapd CPU-set quota group support, and systemd 261
or a verified backport of `CPUSetPartition=`. LXD must support its `cpus` snap
option and the `server_cpu_pool` API extension. Existing unowned CPU controls
or conflicting IRQ managers such as `irqbalance` and `tuned` block setup rather
than being overwritten. The charm also refuses to overwrite a detected
custom affinity for a managed IRQ when it cannot establish ownership.

For LXD and each enabled MicroCeph or MicroOVN snap, the charm creates a
CPU-set quota group and a systemd slice drop-in that makes the group a root CPU
partition. These partitions protect the assigned CPUs from processes outside
them while valid. The charm
also restricts each snap group's memory allocations to the NUMA nodes in its
plan and steers supported storage and network device IRQs toward local
housekeeping CPUs. It configures LXD's `cpus` snap option and verifies the
accepted pool, effective CPU and memory-node sets, partition validity and
service membership before publishing readiness. Initial setup can restart
snap services before the unit joins the cluster.

The memory-node restriction does not reserve RAM or limit memory capacity.
CPU pools do not isolate shared caches or memory bandwidth, and managed IRQs
and some kernel work cannot always be moved to housekeeping CPUs. CPU pools
are performance controls, not a security boundary against a privileged host
user.

### Inspect CPU pool status

Check the unit status and, after a charm-managed plan has been established,
run the `status` action:

```sh
juju status microcloud
juju run microcloud/0 status
```

The action reports `cpu-pool-monitor-state`, its check time, errors and
warnings, and a proposed plan when available. It reports `unverified` if the
monitor status cannot be read or is stale. If initial planning fails before a
plan is established, the action may not report CPU pool fields; check the unit
status and logs instead. The recorded plan, including the profile, pools, NUMA
allocations and topology snapshot, is on the unit at
`/var/lib/microcloud/cpu-pool-plan.json`. The monitor's latest result is at
`/run/microcloud/cpu-pool-status.json`. For example:

```sh
juju ssh microcloud/0 'sudo cat /var/lib/microcloud/cpu-pool-plan.json'
juju ssh microcloud/0 'sudo cat /run/microcloud/cpu-pool-status.json'
juju ssh microcloud/0 'sudo journalctl -u microcloud-cpu-pool-monitor@microcloud-0.service -n 50 --no-pager'
juju debug-log --include microcloud/0
```

The monitor checks the boundaries and IRQ policy every 10 seconds; a result
older than 30 seconds is stale. Detection is not instantaneous, and the charm
updates unit status during reconciliation. If enforcement or topology no
longer matches the plan, the charm blocks the unit and may report a proposed
replan. It does not remove the member, stop or evict workloads, prevent new
workloads, or automatically apply a new plan on a running host.

With a `cos-agent` relation, the monitor exposes
`microcloud_host_cpu_plan_valid`: `1` for a recent successful check and `0`
for a failed, missing or stale check. The charm provides alerts for an invalid
plan after one minute and an unavailable scrape target after five minutes. A
stopped monitor causes a failed scrape rather than emitting a new zero value.
See the unit and monitor logs for details.

### Reconfigure or recover a CPU plan

CPU pools cannot be reconfigured live. Keep the member out of service and
workloads evacuated throughout the action and verification.

#### Prerequisites

1. Identify the target Juju unit and its MicroCloud and LXD member name.
   Record which LXD, MicroCeph and MicroOVN services are running before
   stopping them.
2. Follow the [LXD evacuation procedure](https://github.com/canonical/lxd/blob/main/doc/howto/cluster_manage.md)
   and verify that all instances on the member are stopped in every project.
   LXD only moves instances to members of the same architecture.
3. If MicroCeph is enabled, follow the
   [MicroCeph maintenance procedure](https://github.com/canonical/microceph/blob/main/docs/snap/how-to/perform-cluster-maintenance.rst)
   and check whether the cluster can safely stop the target member:

   ```sh
   microceph cluster maintenance enter <member> --check-only
   ```

   Stop if the check fails or the installed MicroCeph version does not support
   it. Local service state alone does not establish Ceph safety. Do not bypass
   the checks with `--force` or `--ignore-check`.
4. Once safe for the cluster, stop the MicroCeph and MicroOVN services on the
   target if enabled, and any other running LXD snap services. Leave the LXD
   daemon running so the action can verify the all-project instance inventory.
   See the [MicroCloud shutdown guide](https://github.com/canonical/microcloud/blob/main/doc/how-to/member_shutdown.md)
   for cluster service dependencies; unlike a full shutdown, this action
   requires LXD to be running at the start.

#### Apply and restart

1. Run the action on the target unit:

   ```sh
   juju run --wait=10m microcloud/0 apply-cpu-plan
   ```

   The action checks the stopped services, instance inventory and ownership
   of the controls. It inhibits LXD socket activation, stops the daemon and
   applies the plan. On success it reports
   `state: applied-awaiting-service-restart` and `socket-start-required`.
2. Keep workloads evacuated and instances stopped. Restart the previously
   running storage and networking services before LXD. If the member entered
   MicroCeph maintenance mode, exit it using the linked procedure. Check
   cluster health before starting LXD. If `socket-start-required` is `true`,
   start the socket before the daemon:

   ```sh
   juju ssh microcloud/0 'sudo systemctl start snap.lxd.daemon.unix.socket'
   ```

   Then start the daemon:

   ```sh
   juju ssh microcloud/0 'sudo systemctl start snap.lxd.daemon.service'
   ```

   If `socket-start-required` is `false`, start the daemon directly without
   starting the socket. The charm restores the recorded socket state during
   post-restart verification.
3. Wait for reconciliation. Check that the unit is active, the `status` action
   reports `cpu-pool-monitor-state: ok`, and the recorded plan has
   `setup_state: verified`. Check cluster health, then restore the evacuated
   LXD member according to the linked procedure. Restoring the member can move
   or start workloads, so do not restore it before verification.

#### Recovery

Keep the member out of service and workloads evacuated until recovery and
verification are complete:

* If the action wait times out or the client disconnects, inspect the Juju
  operation and unit logs before submitting another action. A client timeout
  does not establish whether the action completed. The maintenance state, if
  present, is recorded at
  `/var/lib/microcloud/cpu-pool-plan.json.maintenance`.
* If the action succeeded with `applied-awaiting-service-restart`, follow the
  restart and verification steps above instead of running the action again.
* If the action failed during application, preserve the plan, maintenance
  state and logs. Resolve the reported ownership or service problem and rerun
  `apply-cpu-plan` to resume the interrupted apply. Keep workloads and
  component services stopped; do not restart LXD if the interrupted action
  has already stopped it. If the action outcome or required restart state is
  unclear, investigate before retrying or restarting services.
* If the plan is already `verified` but maintenance remains pending, allow
  reconciliation to finish recovery. If it stays blocked, inspect the unit
  logs and resolve the reported problem rather than repeating the apply on
  running services.

If applying controls fails during initial setup, the charm attempts to restore
its CPU and IRQ changes and reports if recovery is incomplete. Keep CPU pools
enabled so a subsequent hook can recover interrupted setup. Do not remove the
charm's state or controls to bypass a conflict.

### Recover an interrupted CPU-managed snap refresh

When a joining unit refreshes snaps to match the cluster, an interrupted or
timed-out refresh can leave its completion unknown. The charm blocks the unit
rather than assuming the refresh completed. Keep the unit out of service and
preserve the logs and refresh marker at
`/var/lib/microcloud/cpu-pool-refresh-pending`. Do not remove the marker to
bypass verification.

The `recover-cpu-refresh` action is for an unclustered unit with no LXD
instances. It refuses clustered units. To recover a refresh whose completion is
unknown:

1. Reboot the unit's host. This prevents a request from the previous boot
   arriving after the recovery check.
2. Run the action on the affected unit:

   ```sh
   juju run --wait=60m microcloud/0 recover-cpu-refresh
   ```

   The action holds the managed snaps, checks for running snapd changes, and
   retries the recorded refreshes. It verifies CPU enforcement and a fresh
   monitor result before clearing the marker.
3. If the action reports `verified-awaiting-reconciliation`, allow the charm
   to reconcile. The result does not mean the unit is ready to join. Confirm
   that the unit becomes active, the `status` action reports
   `cpu-pool-monitor-state: ok`, and its service versions match the cluster.

If a snapd change is still running, wait for it to finish and retry the action.
If the retry is interrupted or its completion is unknown, reboot again before
retrying. If the refresh completed but CPU verification failed, resolve the
reported problem and retry the action; verification alone does not require
another reboot. If the action wait times out or the client disconnects,
inspect the Juju operation and unit logs before submitting another action.

## Orchestrator and member applications

A Juju application has one architecture and one hardware profile. To add machines of another architecture or profile to the same MicroCloud, deploy them as a *member* application and relate it to the *orchestrator* application:

```sh
juju deploy <charm> microcloud -n 3 --constraints arch=amd64 \
    --config orchestrator=true --config snap-channel-microceph=tentacle/stable
juju deploy <charm> microcloud-arm64 -n 2 --constraints arch=arm64
juju integrate microcloud-arm64:orchestrator microcloud:members
```

The two endpoints share the `microcloud_cluster` interface:

* `members` (provides) on the orchestrator. Relate any number of member applications.
* `orchestrator` (requires, limit 1) on each member application.

The orchestrator leader bootstraps with its own units, then grows the cluster with member units, one member application at a time. A member unit never bootstraps. Member units can be related before or after the orchestrator bootstraps. Units added to the orchestrator application later join before member units do, but member units do not wait for an orchestrator unit that is not ready yet or whose join sessions keep failing.

`orchestrator` cannot change after the cluster forms; the units block until it is changed back. A cluster that formed before the charm had this option, or outside Juju, has neither side recorded: its units report `Cluster ready; no orchestrator relation, set orchestrator=true` until you set the option. The charm also blocks:

* an application with `orchestrator=true` related on `orchestrator`, or one with `orchestrator=false` on `members`;
* the `members` relation while the orchestrator has no MicroCeph. MicroCloud only adds members to clusters that have MicroCeph.

Member applications:

* **Snaps.** Member units install the channels the cluster's snaps track and ignore their own `snap-channel-*` options. Once the cluster has formed, changing `snap-channel-*` on the orchestrator does not change what member units install, nor what a unit added to the orchestrator application installs: both follow the channels the cluster tracks. MicroCloud only joins a system whose services report the same versions, so a member unit refreshes a snap whose version differs, and blocks while it still does.
* **MicroCeph across architectures.** Use a MicroCeph channel whose builds match on every architecture: `tentacle/stable` (the default) or `squid/edge`. `squid/stable` builds differ between amd64 and arm64.
* **Storage.** A member unit's storage must match the cluster's pools, which the orchestrator created at bootstrap. A unit blocks if it has Ceph disks on a cluster without Ceph pools, has no local device on a cluster with a `local` pool, or has a local device on a cluster without one. Ceph disks also follow `ceph-osd-architectures`. `storage-wipe` and `storage-encrypt` apply to each application's own disks, so a member application sets them itself.
* **Failed joins.** A member application whose join sessions fail 3 times in a row is excluded; its units block with `excluded after 3 failed join sessions: <error>`. Adding or removing one of its units, changing what a unit publishes (its address, service versions, OVN settings or storage), or removing and re-adding the relation clears the count.
* **Relation removal.** Removing the relation leaves the cluster as it is. Member units report `Cluster ready; orchestrator relation removed`, and the orchestrator's `status` action marks them `(detached)`. Re-adding the relation opens no new session.
* **Scale-down.** As for orchestrator units, `juju remove-unit` leaves the MicroCloud member behind. While the relation exists, the orchestrator leader blocks until you remove it with `microcloud remove <name>`. A unit of a detached application stays known, so its stale member is not flagged; remove it the same way.
* **Observability.** Relate each application to its own `cos-agent`.
* **Evacuation.** LXD only moves instances to members of the same architecture. Evacuating the only member of an architecture fails with `No suitable cluster member could be found`.

Assign the `control-plane` role (below) to orchestrator units before relating member applications. Member units then join as spares and the cluster database stays on the orchestrator's hardware.

The `status` action reports `cluster-mode` and, on the orchestrator leader, `joined-units`: the member units that joined, by MicroCloud member name.

Relate member applications in the same model only. Offering `members` across models would let anyone with `consume` access join machines to the cluster.

## Control plane

Recent LXD releases can keep the cluster database on chosen members: those with the `control-plane` role. Once at least 3 members hold the role, LXD only gives database roles to role holders. Members without the role, including new ones, stay spares. See [Control plane mode](https://documentation.ubuntu.com/lxd/latest/explanation/clusters/#clustering-control-plane) in the LXD documentation.

Pick the units that should hold the role and run the action on each:

```sh
juju run microcloud/0 microcloud/1 microcloud/2 add-control-plane-role
juju run microcloud/3 remove-control-plane-role
```

Each action changes only its own unit's LXD member, and running it twice changes nothing. Both report the role holders and whether the mode is active. The `status` action reports the mode too.

The role makes a member eligible for the database; it does not make it a voter. By default LXD keeps 3 voters and 2 standbys (`cluster.max_voters` and `cluster.max_standby`). Extra role holders stay spares until LXD needs to promote one.

Recommendations:

* Use at least 3 failure domains (Juju zones) with 2 role holders each. Losing a whole failure domain then leaves at least 4 role holders online, and LXD restores 3 voters.
* Don't give the role to more units than that without a reason. Every role holder is an LXD event hub, and every other member connects to each one.

The leader adds a warning to its status when the role holders drop to 1 or 2, or when a failure domain has fewer than 2 online role holders. The warning keeps the unit active.

Replacing a role holder:

1. `juju remove-unit` leaves the LXD member, and its role, in place. LXD keeps counting it. Remove it with `microcloud remove <name>` on a remaining unit.
2. Add the replacement unit. It joins without the role.
3. Run `add-control-plane-role` on the new unit.

Replace a failure domain's last member before removing it. The leader only checks failure domains that still have members.
