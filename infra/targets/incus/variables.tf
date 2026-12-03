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
  description = "Incus image alias of the application, such as agent-traces-app/<fingerprint prefix>. import-image.sh writes it to image.auto.tfvars. Empty means no application container."
  type        = string
  default     = ""
}

variable "app_address" {
  description = "Fixed IPv4 address of the application container on incusbr0. It must be free in the bridge's subnet."
  type        = string
  default     = "10.77.0.11"
}

variable "app_memory_limit" {
  description = "Memory limit of the application container. The mirror holds up to 256 MiB of payloads, or one larger payload, at a time (ADR 0007)."
  type        = string
  default     = "16GiB"
}

variable "archive_source" {
  description = "Host path of the raw archive. The application container mounts it read-only."
  type        = string
  default     = "/srv/storage/agent-traces"
}

variable "archive_uid" {
  description = "Host uid that owns the raw archive (the agent-traces user on gpu). The application runs as this uid, so it can read the 0700 archive through the shifted mount."
  type        = number
  default     = 989
}

variable "archive_gid" {
  description = "Host gid of the raw archive's owner."
  type        = number
  default     = 982
}

variable "flow_cron" {
  description = "When the daily flow runs, as a cron line in flow_timezone. Devices sync at 04:00."
  type        = string
  default     = "0 5 * * *"
}

variable "flow_timezone" {
  description = "Time zone of flow_cron. Keep it equal to the host's time zone (timedatectl)."
  type        = string
  default     = "America/Chicago"
}

variable "prefect_host_port" {
  description = "Port on the host's loopback where the Prefect UI and API listen."
  type        = number
  default     = 4200
}
