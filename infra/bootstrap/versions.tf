terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }

  # Bootstrap state is local on purpose: this module creates the remote state
  # bucket that the staging stack uses (see infra/terraform/versions.tf).
  # The local terraform.tfstate file is gitignored; keep a secure backup.
}
