# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

locals {
  channels = {
    microcloud              = coalesce(var.microcloud.channel, "${local.tracks.microcloud}/${var.risk}")
    opentelemetry_collector = coalesce(var.opentelemetry_collector.channel, "${local.tracks.opentelemetry_collector}/${var.risk}")
  }

  # Any COS integration brings in the collector; each then adds its own, so a
  # partial COS (say, metrics only) is still valid. Keyed on whether each
  # object is set, not on its url, so an offer url only known after apply
  # (from a COS module in the same root) still leaves every count known.
  cos_enabled = anytrue([for integration in values(var.cos) : integration != null])

  # The uuid decides, unless the caller says which it is: a uuid from a
  # juju_model in the same root is only known after apply, and a count cannot
  # wait for it.
  create_model = var.model.create != null ? var.model.create : var.model.uuid == null

  # Unset units follow machines when they are given, so the two cannot
  # disagree; otherwise three, the smallest cluster MicroCeph can replicate on.
  microcloud_units = (
    var.microcloud.units != null ? var.microcloud.units :
    length(var.microcloud.machines) > 0 ? length(var.microcloud.machines) : 3
  )

  # This module deploys the one application that forms the cluster. Member
  # applications are deployed alongside it and related to its "members".
  microcloud_config = merge(
    { orchestrator = "true" },
    # Vault mode needs LXD's storage_zfs_encryption extension, which no LXD
    # release has yet. latest/edge/eken is the daily build of lxd-eken's
    # staging branch, which does.
    var.vault != null ? { "storage-encryption" = "vault", "snap-channel-lxd" = "latest/edge/eken" } : {},
    var.microcloud.config,
  )

  # proxy and logging_config are model config underneath. An explicit
  # model.config wins, so a caller can still override a single key.
  model_config = merge(
    {
      for key, value in {
        "apt-http-proxy"   = var.proxy.http
        "apt-https-proxy"  = var.proxy.https
        "apt-no-proxy"     = var.proxy["no-proxy"]
        "juju-http-proxy"  = var.proxy.http
        "juju-https-proxy" = var.proxy.https
        "juju-no-proxy"    = var.proxy["no-proxy"]
        "snap-http-proxy"  = var.proxy.http
        "snap-https-proxy" = var.proxy.https
      } : key => value if value != null
    },
    var.logging_config == null ? {} : { "logging-config" = var.logging_config },
    coalesce(var.model.config, {}),
  )

  model_name = var.model.name != null ? var.model.name : "microcloud"

  # An existing model's uuid is the input itself, not the data source's copy.
  # A data source inside a module the caller gave depends_on is read at apply
  # whenever a dependency changes; its uuid would then be unknown at plan and
  # every resource in the model would be planned for replacement.
  model_uuid = local.create_model ? juju_model.microcloud[0].uuid : var.model.uuid

  tracks = {
    microcloud = "3"
    # Charmhub's default track, and unlike "2", built for ubuntu@26.04.
    opentelemetry_collector = "0.130"
  }

  # Bump alongside the tf-X.Y.Z tag that releases this module.
  version = "0.1.0"
}
