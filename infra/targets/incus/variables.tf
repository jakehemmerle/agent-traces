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

variable "image" {
  description = "Container image reference of the application. Empty until the image exists."
  type        = string
  default     = ""
}
