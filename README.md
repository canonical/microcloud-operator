# MicroCloud charm for MAAS

This charm deploys MicroCloud using Juju.

## Build the charm

* Install `charmcraft` to build the charm: `snap install charmcraft --classic`
* Build the charm: `charmcraft pack`
  * For example use `--platform ubuntu@24.04:amd64` to only build the charm for a specific base and architecture

## Deploy the charm

Run `juju deploy <charm> --config orchestrator=true`.

The application with `orchestrator=true` starts the MicroCloud cluster. Without it, units wait for an `orchestrator` relation and never form a cluster of their own.

## Test a snap that is not in the store

Each of the four snaps has a file resource of its own name (`lxd`, `microcloud`, `microceph`, `microovn`). Attach a snap file to run that build in place of the channel's revision:

```sh
juju deploy <charm> --config orchestrator=true --resource microovn=./microovn_test.snap
juju attach-resource microcloud lxd=./lxd_test.snap
```

* The unit installs the revision of the snap's `snap-channel-*` option first and the file over it. A snap installed from a file alone has none of the interface connections the store grants, and a file installed over a store revision keeps that revision's. The file is therefore a build of a snap the store has, with the plugs that revision has; a plug the build adds stays unconnected.
* Like a channel, a file is installed when a unit forms or joins the cluster. Attaching one to a cluster that has formed changes nothing on its members.
* A resource belongs to one application: give a member application the same files as its orchestrator. A member unit whose snap comes from a file is not refreshed when its service version differs from the cluster's, and blocks until it matches.
* An empty file means no file. A release carries one as the placeholder revision of each resource, and attaching one before a unit installs goes back to the channel.

## Provisioned service addresses

A service network with no interface on the machines is named in the
application config instead of being bound to a space. Each unit looks for one
global IPv6 /128 on `lo` in each configured subnet. IPv4 and IPv6 management
bindings both work. Provisioning owns the choice of address, Netplan and route
advertisement: the charm puts no address on `lo` and configures no routing
daemon. `preconfigured-service-addresses` is deprecated and ignored: this is
the only mode.

MicroCloud adds MicroOVN to the cluster whenever that snap's daemon runs on
the machines, whatever `snap-channel-microovn` says. Provisioning that installs
the MicroOVN snap for another use, such as its BIRD, has to stop and disable
the snap's other services before the cluster forms.

For example, a host with one subnet each for MicroCloud, Ceph replication,
and Ceph clients can use the following configuration.

```yaml
microcloud-internal-network: "fd00:0:0:101::/64"
ceph-internal-network: "fd00:0:0:300::/64"
ceph-public-network: "fd00:0:0:400::/64"
```

`microcloud-internal-network` selects the address for MicroCloud peer
sessions. The Ceph options supply networks to the preseed. A Ceph /56
selects its first /64 for host address discovery. A host with a provisioned
OVN underlay can also set `ovn-underlay-network`. A missing or ambiguous
address blocks the unit before bootstrap.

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
* **Storage.** A member unit's storage must match the cluster's pools, which the orchestrator created at bootstrap. A unit blocks if it has Ceph disks on a cluster without Ceph pools, has no local device on a cluster with a `local` pool, or has a local device on a cluster without one. Ceph disks also follow `ceph-osd-architectures`. `storage-wipe` and `storage-encryption` apply to each application's own disks, so a member application sets them itself.
* **Failed joins.** A member application whose join sessions fail 3 times in a row is excluded; its units block with `excluded after 3 failed join sessions: <error>`. Adding or removing one of its units, changing what a unit publishes (its address, service versions, OVN settings or storage), or removing and re-adding the relation clears the count.
* **Relation removal.** Removing the relation leaves the cluster as it is. Member units report `Cluster ready; orchestrator relation removed`, and the orchestrator's `status` action marks them `(detached)`. Re-adding the relation opens no new session.
* **Scale-down.** As for orchestrator units, `juju remove-unit` leaves the MicroCloud member behind. While the relation exists, the orchestrator leader blocks until you remove it with `microcloud remove <name>`. A unit of a detached application stays known, so its stale member is not flagged; remove it the same way.
* **Observability.** Relate each application to its own `cos-agent`.
* **Vault.** Relate each application to `vault-kv` itself. Each gets its own KV mount.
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

## DPUs

The [`microcloud-dpu`](https://github.com/canonical/microcloud-dpu-operator) charm runs the LXD DPU agent on each BlueField DPU of a host. Relate it on the `dpus` endpoint.

By default, LXD gives each DPU the host's cluster address in its join token (from `microcloud-internal-network` when configured, or the `cluster` binding), and the agent accepts LXD from that address only. To pair DPU agents over a dedicated network such as OAM instead, set `dpu-agent-network` to that subnet's IPv4 or IPv6 CIDR (e.g. `10.22.2.0/24` or `fd2b:5d1a:7c93::/64`). Each unit then selects its provisioned global host IP in that subnet, configures LXD's per-member `core.dpu_agent_address` listener on it (port `8443`), and publishes that IP to related `microcloud-dpu` units. This requires an LXD build with the `core_dpu_agent_address` API extension.

With Juju-managed networks, bind both charms to the matching space as shown below.

```sh
juju deploy <charm> microcloud ... --bind cluster=internal
juju deploy microcloud-dpu ... --bind microcloud-internal=internal
juju integrate microcloud-dpu:host microcloud:dpus
```

Each unit pairs the DPUs of its own LXD member. For each one, it adds an LXD constituent of type `dpu` and shares the join token in a Juju secret granted to that DPU unit only. The secret expires with the token, and the unit removes it once LXD trusts the DPU. Removing a DPU unit or the relation removes its constituent.

This needs an LXD with the `cluster_constituents` API extension; set `snap-channel-lxd` to a build that has it. A unit only pairs DPUs once its LXD is a cluster member.

Pairing problems appear in the unit status without blocking the unit. For example, `Cluster ready; DPU node-1-dpu-0 unreachable` means the DPU is trusted and its health probe is failing.

* `DPU <name> unreachable`: LXD trusts the DPU but its health probe fails.
* `DPU <name> not in LXD; run refresh-pairing on <unit>`: the constituent was removed in LXD. The unit doesn't pair it again by itself; run the `refresh-pairing` action on the DPU unit it names.
* `DPUs <unit> and <unit> share a name`: two DPUs have the same hostname. Rename one.
* `DPU name <name> is taken`: LXD already has a constituent or a pending token with that name that this unit didn't issue. Remove it, or wait for the token to expire.
* `cannot pair DPU <name>`, `cannot remove DPU <name>` or `cannot pair DPUs; see juju debug-log`: the LXD call failed.

Each MicroCloud unit publishes `member` (its LXD member name), `cluster-address` (the host IP that LXD advertises in join tokens and the only source the DPU agents accept — the unit's `dpu-agent-network` IP when configured, otherwise its selected cluster address) and `tokens` (the secret ID per DPU unit waiting to join). Each DPU unit publishes `name`, `host`, `address` and, once joined, `joined`.

### DPU-hosted OVN

Relate `dpus` before the MicroCloud cluster forms, for example by including the relation in the initial deployment bundle. Deploy MicroCloud with `snap-channel-microovn=""`, and stop and disable any host MicroOVN snap services other than `microovn.bird` before running the charm. This requires an LXD build with the `network_ovn_southbound_connection` API extension. When the DPU cluster is ready with `ovn-cluster=true`, its application publishes the following `lxd_dpu` data.

For clusters spanning multiple MicroCloud applications, relate the
OVN-publishing DPU application to the orchestrator. The orchestrator owns the
cluster-wide LXD OVN settings. Joining DPU-backed hosts in separate member
applications to the same DPU OVN cluster is not yet supported.

| DPU application data | LXD configuration |
|---|---|
| `ovn-northbound` | `network.ovn.northbound_connection` |
| `ovn-client` secret field `ca-cert` | `network.ovn.ca_cert` |
| `ovn-client` secret field `client-cert` | `network.ovn.client_cert` |
| `ovn-client` secret field `client-key` | `network.ovn.client_key` |
| `ovn-southbound` | `network.ovn.southbound_connection` |

After its LXD joins the cluster, the MicroCloud leader sets the cluster-wide keys when the hosts have no active MicroOVN services except BIRD. It reads `ovn-client` as a Juju secret and updates LXD when the DPU application rotates the credentials. If the applied provider stops publishing OVN data while still related, the leader keeps the existing LXD settings and reports that it is waiting for OVN access data. Breaking the source relation removes the DPU constituents first, holding the OVN clear (`Waiting for DPU constituents to be removed before clearing OVN access`) until LXD reports no DPU constituents left, and then unsets LXD's `network.ovn.*` settings. Removing the relation disrupts existing OVN networks until it is restored.

| Blocked status | When it occurs |
|---|---|
| `DPUs run OVN; clear snap-channel-microovn` | MicroCloud is about to form or join a cluster with `dpus` related and a host MicroOVN channel selected. |
| `DPUs run OVN; stop MicroOVN's services other than bird` | MicroCloud is about to form or join a cluster with `dpus` related and host MicroOVN services running. |
| `OVN from both the hosts and the DPUs` | The cluster has formed with host MicroOVN services, and a DPU application publishes an OVN connection. |
| `OVN from more than one DPU application` | Multiple related DPU applications publish OVN connections. |
| `Relate the DPU OVN provider to the MicroCloud orchestrator` | A DPU provider publishes OVN data to a MicroCloud member application. |

## Vault

Relate the charm to the [`vault`](https://charmhub.io/vault) charm on `vault-kv` to keep storage encryption keys in Vault:

```sh
juju integrate microcloud:vault-kv vault:vault-kv
```

Each unit asks Vault for an AppRole on the application's KV version 2 mount, `charm-<app>-storage`, bound to the egress subnets of its `vault-kv` binding. Bind `vault-kv` to a space from which the unit reaches Vault, and behind NAT set the model's `egress-subnets` to the address Vault sees. Each application relates on its own, including member applications.

Each unit writes the role ID, secret ID, Vault's URL and mount to `/var/lib/microcloud/storage-unlock/config.json`, and Vault's CA to `vault-ca.pem` beside it. Both files are readable by root only. They stay when the relation is removed. Until Vault has sent the credentials, the unit adds `waiting for Vault credentials` to its status.

With `storage-encryption=vault`, each unit encrypts its disks before it joins the cluster. Vault mode needs Ubuntu 26.04. MicroCloud gets each Ceph disk's LUKS2 mapper, `/dev/mapper/crypt-<luks-uuid>`, and the encrypted zpool `local` in place of the local disk:

* The unit stores a random 128-byte key for each disk at `<mount>/<unit>/luks/<luks-uuid>`, with the unit name dashed (`microcloud-0`), before it formats the disk. It never replaces a key.
* It checks every disk before it erases any: a disk that is mounted, swap, held by anything else or under the root filesystem blocks the unit. Without `storage-wipe`, so does a disk with a signature or with a LUKS header whose key is not in the mount. A header whose key is in the mount is reopened, never reformatted.
* The unit creates the zpool `local` on its local disk with ZFS native encryption (`aes-256-gcm`), with a random 32-byte key stored at `<mount>/<unit>/zfs/local` first. It uses the LXD snap's ZFS tools for the loaded kernel module, so it installs LXD at `snap-channel-lxd` first. That channel must have the `storage_zfs_encryption` API extension, which lets LXD adopt the pool. Until an LXD release has it, set `snap-channel-lxd` to `latest/edge/eken`, the daily build of lxd-eken's `staging` branch. Its database schema is ahead of `6/stable`, so a unit on it can only refresh to a newer LXD release, never back to `6/stable`. Units of a member application install the LXD channel their orchestrator publishes. An encrypted pool `local` on the disk with its key in the mount is kept, and imported first if a restart before the unit joined left it exported. Any other pool `local` blocks the unit without `storage-wipe`, and is destroyed with it.
* `microcloud-storage-unlock.service` opens the disks at boot with their keys from Vault, and loads the key of the `local` pool once LXD has imported it. It retries until Vault answers. Nothing waits for it, so a Vault outage never holds up the boot. MicroCeph tries each OSD once when it starts, so the service restarts the OSDs after it opens a disk. LXD mounts the pool once its key is loaded. A unit with closed storage adds `waiting for storage unlock` to its status and starts the service again.
* MicroCeph must accept an opened LUKS mapper as an OSD, which needs a channel with canonical/microceph#929.
