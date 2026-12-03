# Application container (ADR 0004, 0009 and 0010): the Prefect server and the
# daily flow in one OCI container, from the image that import-image.sh imports.

locals {
  app_secrets_path = "/run/secrets"
  archive_path     = "/srv/archive"
  # host:port of the bucket server, for the proxy device's connect side.
  bucket_listener = regex("^https://([^/]+)$", var.object_store_endpoint)[0]
  # The forward inside the container. The bucket certificate names 127.0.0.1
  # (ADR 0008), so the flow verifies TLS there.
  bucket_forward = "127.0.0.1:8555"
  prefect_port   = 4200

  # File name in the secrets volume -> content. Every file is the archive
  # owner's, mode 0400, because the flow runs as that user.
  app_secrets = {
    "database-url"         = "postgresql://traces_prod:${random_password.role["traces_prod"].result}@${local.postgres_authority}/traces_prod"
    "prefect-database-url" = "postgresql://prefect:${random_password.role["prefect"].result}@${local.postgres_authority}/prefect"
    "mirror-bucket-key" = jsonencode({
      access_key = incus_storage_bucket_key.mirror.access_key
      secret_key = incus_storage_bucket_key.mirror.secret_key
    })
    "etl-bucket-key" = jsonencode({
      access_key = incus_storage_bucket_key.etl.access_key
      secret_key = incus_storage_bucket_key.etl.secret_key
    })
    "object-store-ca" = file(var.incus_server_certificate)
  }
}

# The provider writes a volume's files when it creates the volume, before any
# instance mounts it, as for postgres-secrets.
resource "incus_storage_volume" "app_secrets" {
  name        = "app-secrets"
  pool        = incus_storage_pool.this.name
  description = "Application secrets as files: database URLs, bucket keys, bucket CA"

  dynamic "file" {
    for_each = local.app_secrets
    content {
      content     = file.value
      target_path = "/${file.key}"
      uid         = var.archive_uid
      gid         = var.archive_gid
      mode        = "0400"
    }
  }
}

resource "incus_instance" "app" {
  # No application until an image is imported.
  count = var.image == "" ? 0 : 1

  name     = "agent-traces-app"
  image    = var.image
  profiles = [incus_profile.this.name]

  config = {
    # The whole entrypoint runs as the archive's owner. With the shifted
    # archive mount below, that user reads the 0700 archive tree.
    "oci.uid"       = tostring(var.archive_uid)
    "oci.gid"       = tostring(var.archive_gid)
    "limits.memory" = var.app_memory_limit

    # Settings (agent_traces.config). The secrets are files, never values here.
    "environment.OBJECT_STORE_URL"          = "s3://${incus_storage_bucket.raw.name}"
    "environment.OBJECT_STORE_ENDPOINT"     = "https://${local.bucket_forward}"
    "environment.OBJECT_STORE_REGION"       = var.object_store_region
    "environment.OBJECT_STORE_CA_FILE"      = "${local.app_secrets_path}/object-store-ca"
    "environment.DATABASE_URL_FILE"         = "${local.app_secrets_path}/database-url"
    "environment.PREFECT_DATABASE_URL_FILE" = "${local.app_secrets_path}/prefect-database-url"
    "environment.MIRROR_BUCKET_KEY_FILE"    = "${local.app_secrets_path}/mirror-bucket-key"
    "environment.ETL_BUCKET_KEY_FILE"       = "${local.app_secrets_path}/etl-bucket-key"
    "environment.ARCHIVE_DIR"               = local.archive_path
    "environment.FLOW_CRON"                 = var.flow_cron
    "environment.FLOW_TIMEZONE"             = var.flow_timezone
  }

  device {
    name = "eth0"
    type = "nic"
    properties = {
      network        = local.network
      "ipv4.address" = var.app_address
    }
  }

  # The bucket endpoint, as 127.0.0.1:8555 inside the container (ADR 0008).
  device {
    name = "bucket"
    type = "proxy"
    properties = {
      bind    = "instance"
      listen  = "tcp:${local.bucket_forward}"
      connect = "tcp:${local.bucket_listener}"
    }
  }

  # The Prefect UI and API on the host's loopback only. Reach it through an
  # SSH tunnel; the tailnet and the LAN cannot.
  device {
    name = "prefect"
    type = "proxy"
    properties = {
      bind    = "host"
      listen  = "tcp:127.0.0.1:${var.prefect_host_port}"
      connect = "tcp:127.0.0.1:${local.prefect_port}"
    }
  }

  # The raw archive, read-only. shift makes it an idmapped mount, so files
  # owned by the archive's host user appear as that uid in the container.
  device {
    name = "archive"
    type = "disk"
    properties = {
      source   = var.archive_source
      path     = local.archive_path
      readonly = "true"
      shift    = "true"
    }
  }

  device {
    name = "secrets"
    type = "disk"
    properties = {
      pool     = incus_storage_volume.app_secrets.pool
      source   = incus_storage_volume.app_secrets.name
      path     = local.app_secrets_path
      readonly = "true"
    }
  }

  wait_for {
    type = "ipv4"
  }

  # The entrypoint migrates traces_prod and connects to prefect on start.
  depends_on = [postgresql_extension.pg_trgm, postgresql_grant.revoke_public]
}
