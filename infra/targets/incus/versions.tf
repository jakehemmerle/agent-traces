terraform {
  required_version = ">= 1.11.0"

  required_providers {
    incus = {
      source  = "lxc/incus"
      version = "1.2.1"
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
    postgresql = {
      source  = "cyrilgdn/postgresql"
      version = "1.27.0"
    }
  }
}

provider "incus" {
  default_remote = "local"

  # tofu runs on the Incus host and talks to incusd over its unix socket.
  remote {
    name    = "local"
    address = "unix://"
  }

  # Docker Hub, for the official postgres image.
  remote {
    name     = "docker"
    address  = "https://docker.io"
    protocol = "oci"
    public   = true
  }
}
