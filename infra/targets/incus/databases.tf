# Databases and roles (ADR 0004): one database per environment plus Prefect's,
# each owned by a login role of the same name. No role but the superuser and
# the owner can connect to a database.
#
# The provider connects as the superuser over incusbr0, from the Incus host.
# The official image serves no TLS, so the connection is plain text on the
# host's private bridge.

locals {
  databases = toset(["traces_prod", "traces_dev", "prefect"])
}

provider "postgresql" {
  host            = var.postgres_address
  port            = 5432
  username        = "postgres"
  password        = random_password.postgres.result
  sslmode         = "disable"
  superuser       = true
  connect_timeout = 15
}

# The instance counts as created once it has an address, but the image's
# entrypoint first initializes the data directory with a server that listens
# on the unix socket only. Wait until Postgres accepts TCP connections.
resource "terraform_data" "postgres_ready" {
  triggers_replace = [incus_instance.postgres.name, var.postgres_address]

  provisioner "local-exec" {
    interpreter = ["/bin/sh", "-c"]
    command     = <<-EOT
      for _ in $(seq 120); do
        incus exec ${incus_instance.postgres.name} -- pg_isready -q -h ${var.postgres_address} && exit 0
        sleep 1
      done
      echo "Postgres did not accept connections within 120 s" >&2
      exit 1
    EOT
  }
}

resource "random_password" "role" {
  for_each = local.databases
  length   = 40
  special  = false
}

resource "postgresql_role" "this" {
  for_each = local.databases
  name     = each.key
  login    = true
  password = random_password.role[each.key].result

  depends_on = [terraform_data.postgres_ready]
}

resource "postgresql_database" "this" {
  for_each = local.databases
  name     = each.key
  owner    = postgresql_role.this[each.key].name
  template = "template0"
  encoding = "UTF8"
}

# Postgres grants CONNECT and TEMPORARY on every new database to PUBLIC. Revoke
# them, so the traces_dev role cannot connect to traces_prod and the reverse.
resource "postgresql_grant" "revoke_public" {
  for_each    = postgresql_database.this
  database    = each.value.name
  role        = "public"
  object_type = "database"
  privileges  = []
}

# Prefect's server needs pg_trgm in its database.
resource "postgresql_extension" "pg_trgm" {
  name     = "pg_trgm"
  database = postgresql_database.this["prefect"].name
}
