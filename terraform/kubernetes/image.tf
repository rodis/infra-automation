# The base image, resolved by name at plan time rather than pinned to a uuid.
#
# WHY NOT A PINNED UUID: DreamCompute mints a new uuid whenever it refreshes an image, so a pinned
# one stops existing and every create fails. All three of east, north and west were in that state
# on 2026-12-20 and could not have been rebuilt from Terraform.
#
# WHY ignore_changes ON image_id, WHICH IS THE OTHER HALF AND NOT OPTIONAL: image_id is ForceNew.
# Without it, the first plan after an image refresh proposes DESTROYING AND RECREATING every
# instance in the cluster, etcd included. ignore_changes confines the image to create time: new
# machines get the current image, existing ones are never replaced behind your back. Upgrading a
# running node's image is then a deliberate `terraform apply -replace=...`, one machine at a time,
# which is how it should have been all along.
data "openstack_images_image_v2" "base" {
  name        = var.IMAGE_NAME
  most_recent = true
}

locals {
  image_id = var.IMAGE_UUID != "" ? var.IMAGE_UUID : data.openstack_images_image_v2.base.id
}
