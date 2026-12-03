variable "pool_name" {
  description = "Name of the Incus storage pool that holds every resource of this project."
  type        = string
  default     = "agent-traces"
}

variable "pool_source" {
  description = "ZFS dataset that backs the storage pool. Its parent must exist, and its encryption key must be loaded."
  type        = string
  default     = "storage/private/incus-agent-traces"
}

variable "object_store_endpoint" {
  description = "HTTPS address of the Incus storage bucket server, as set by core.storage_buckets_address on the host."
  type        = string
  default     = "https://10.77.0.1:8555"
}

variable "object_store_region" {
  description = "Region that S3 clients sign requests for. Incus accepts any region."
  type        = string
  default     = "us-east-1"
}

variable "incus_server_certificate" {
  description = "Path of the Incus server certificate on the host. The bucket endpoint presents it, so clients trust it as their CA."
  type        = string
  default     = "/var/lib/incus/server.crt"
}

variable "postgres_address" {
  description = "Fixed IPv4 address of the Postgres container on incusbr0. It must be free in the bridge's subnet."
  type        = string
  default     = "10.77.0.10"
}

variable "image" {
  description = "Container image reference of the application. Empty until the image exists."
  type        = string
  default     = ""
}
