# The first three outputs are the application contract from ADR 0002. Every
# target root outputs them under the same names.

output "object_store_url" {
  description = "URL of the raw bucket."
  value       = "s3://${incus_storage_bucket.raw.name}"
}

output "object_store_endpoint" {
  description = "HTTPS endpoint of the Incus storage bucket server."
  value       = var.object_store_endpoint
}

output "database_url" {
  description = "Superuser connection URL for the Postgres container."
  value       = "postgresql://postgres:${random_password.postgres.result}@${incus_instance.postgres.ipv4_address}:5432/postgres"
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
