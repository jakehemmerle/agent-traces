locals {
  network          = "incusbr0"
  secrets_path     = "/run/secrets"
  password_file    = "postgres-password"
  postgres_uid_gid = 999 # The postgres user in the official Debian-based image.
}

resource "incus_storage_pool" "this" {
  name        = var.pool_name
  driver      = "zfs"
  description = "agent-traces: raw bucket and Postgres data"

  config = {
    source = var.pool_source
  }
}

# Raw trace bucket

resource "incus_storage_bucket" "raw" {
  name        = "raw"
  pool        = incus_storage_pool.this.name
  description = "Mirror of the raw agent-traces archive"
}

resource "incus_storage_bucket_key" "mirror" {
  name           = "mirror"
  pool           = incus_storage_bucket.raw.pool
  storage_bucket = incus_storage_bucket.raw.name
  role           = "admin"
  description    = "Mirror stage: writes new captures"
}

resource "incus_storage_bucket_key" "etl" {
  name           = "etl"
  pool           = incus_storage_bucket.raw.pool
  storage_bucket = incus_storage_bucket.raw.name
  role           = "read-only"
  description    = "Later stages: read captures and inventories"
}

# Profile

resource "incus_profile" "this" {
  name        = "agent-traces"
  description = "agent-traces containers: root disk on the project pool, NIC on ${local.network}"

  config = {
    # The pool sits on an encrypted dataset that is unlocked by hand after
    # boot. A host unit starts the containers once the key is loaded.
    "boot.autostart" = "false"
  }

  device {
    name = "root"
    type = "disk"
    properties = {
      pool = incus_storage_pool.this.name
      path = "/"
    }
  }

  device {
    name = "eth0"
    type = "nic"
    properties = {
      network = local.network
    }
  }
}

# Postgres

resource "random_password" "postgres" {
  length  = 40
  special = false
}

resource "incus_storage_volume" "postgres_data" {
  name        = "postgres-data"
  pool        = incus_storage_pool.this.name
  description = "Postgres data directory"
}

# The provider uploads instance files only after the instance starts, which
# races the image's entrypoint. Files on a custom volume are written when the
# volume is created, so the password file exists before Postgres first runs.
resource "incus_storage_volume" "postgres_secrets" {
  name        = "postgres-secrets"
  pool        = incus_storage_pool.this.name
  description = "Postgres superuser password file"

  file {
    content     = random_password.postgres.result
    target_path = "/${local.password_file}"
    uid         = local.postgres_uid_gid
    gid         = local.postgres_uid_gid
    mode        = "0400"
  }
}

resource "incus_instance" "postgres" {
  name     = "agent-traces-postgres"
  image    = "docker:postgres:17"
  profiles = [incus_profile.this.name]

  config = {
    "environment.POSTGRES_PASSWORD_FILE" = "${local.secrets_path}/${local.password_file}"
  }

  # A fixed address keeps the database URLs valid across restarts. It
  # overrides the profile's NIC of the same name.
  device {
    name = "eth0"
    type = "nic"
    properties = {
      network        = local.network
      "ipv4.address" = var.postgres_address
    }
  }

  device {
    name = "data"
    type = "disk"
    properties = {
      pool   = incus_storage_volume.postgres_data.pool
      source = incus_storage_volume.postgres_data.name
      path   = "/var/lib/postgresql/data"
    }
  }

  device {
    name = "secrets"
    type = "disk"
    properties = {
      pool     = incus_storage_volume.postgres_secrets.pool
      source   = incus_storage_volume.postgres_secrets.name
      path     = local.secrets_path
      readonly = "true"
    }
  }

  device {
    name = "shm"
    type = "disk"
    properties = {
      source         = "tmpfs:"
      path           = "/dev/shm"
      "initial.mode" = "1777"
    }
  }

  wait_for {
    type = "ipv4"
  }
}
