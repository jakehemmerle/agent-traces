# object_store_url, database_url and image are the application contract from
# ADR 0002. Every target root outputs them under the same names. The other
# outputs configure the clients on this target.

locals {
  postgres_authority = "${var.postgres_address}:5432"
}

output "object_store_url" {
  description = "URL of the raw bucket."
  value       = "s3://${incus_storage_bucket.raw.name}"
}

output "object_store_endpoint" {
  description = "HTTPS address where the Incus storage bucket server listens, as set by core.storage_buckets_address."
  value       = var.object_store_endpoint
}

output "object_store_region" {
  description = "Region that S3 clients sign their requests for."
  value       = var.object_store_region
}

output "object_store_ca" {
  description = "PEM certificate that the bucket endpoint presents. Clients trust it as their root. It is valid for 127.0.0.1, ::1 and the host name, not for the bridge address."
  value       = file(var.incus_server_certificate)
}

output "database_url" {
  description = "traces_prod database, as its own role."
  value       = "postgresql://traces_prod:${random_password.role["traces_prod"].result}@${local.postgres_authority}/traces_prod"
  sensitive   = true
}

output "database_url_dev" {
  description = "traces_dev database, as its own role."
  value       = "postgresql://traces_dev:${random_password.role["traces_dev"].result}@${local.postgres_authority}/traces_dev"
  sensitive   = true
}

output "database_url_prefect" {
  description = "prefect database, as its own role."
  value       = "postgresql://prefect:${random_password.role["prefect"].result}@${local.postgres_authority}/prefect"
  sensitive   = true
}

output "database_url_admin" {
  description = "postgres database, as the superuser. For administration only."
  value       = "postgresql://postgres:${random_password.postgres.result}@${local.postgres_authority}/postgres"
  sensitive   = true
}

output "image" {
  description = "Container image reference of the application."
  value       = var.image
}

output "bucket_key_mirror" {
  description = "Admin key on the raw bucket, for the mirror stage."
  value = {
    access_key = incus_storage_bucket_key.mirror.access_key
    secret_key = incus_storage_bucket_key.mirror.secret_key
  }
  sensitive = true
}

output "bucket_key_etl" {
  description = "Read-only key on the raw bucket, for every later stage."
  value = {
    access_key = incus_storage_bucket_key.etl.access_key
    secret_key = incus_storage_bucket_key.etl.secret_key
  }
  sensitive = true
}
