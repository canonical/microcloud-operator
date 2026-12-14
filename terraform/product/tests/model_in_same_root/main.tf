# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# The model in the same root, as when a second product is deployed into it:
# its uuid is only known after apply, and the product module must still plan.

terraform {
  required_providers {
    juju = {
      source = "juju/juju"
    }
  }
}

resource "juju_model" "shared" {
  name = "shared"
}

module "microcloud" {
  source = "../.."

  model = { uuid = juju_model.shared.uuid, create = false }
}

output "model_uuid" {
  value = module.microcloud.models.microcloud.model_uuid
}

output "shared_model_uuid" {
  value = juju_model.shared.uuid
}
