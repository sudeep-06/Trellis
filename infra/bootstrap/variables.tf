variable "aws_region" {
  description = "AWS region for the state bucket, budget and staging deploy role"
  type        = string
  default     = "us-east-1"
}

variable "project" {
  description = "Project name used for naming and tags"
  type        = string
  default     = "trellis"
}

variable "environment" {
  description = "Deployment environment (staging | prod)"
  type        = string
  default     = "staging"

  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod."
  }
}

variable "cluster_name" {
  description = "EKS cluster name; must match infra/terraform cluster_name (scopes deploy-role IAM resources)"
  type        = string
  default     = "trellis-staging"
}

variable "github_repository" {
  description = "GitHub repository allowed to assume the deploy role (owner/name)"
  type        = string
  default     = "sudeep-06/Trellis"

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must be in owner/name form."
  }
}

variable "github_environment" {
  description = "GitHub Actions environment that scopes the OIDC subject claim"
  type        = string
  default     = "staging"

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+$", var.github_environment))
    error_message = "github_environment must be a simple environment name."
  }
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub Actions OIDC provider (set false and pass github_oidc_provider_arn if the account already has one)"
  type        = bool
  default     = true
}

variable "github_oidc_provider_arn" {
  description = "Existing GitHub Actions OIDC provider ARN; only used when create_github_oidc_provider = false"
  type        = string
  default     = ""

  validation {
    condition     = var.create_github_oidc_provider || trimspace(var.github_oidc_provider_arn) != ""
    error_message = "github_oidc_provider_arn is required when create_github_oidc_provider = false."
  }
}

variable "state_bucket_name" {
  description = "S3 bucket for Terraform state. Empty derives trellis-tfstate-<account-id>-<region>"
  type        = string
  default     = ""
}

variable "state_key_prefix" {
  description = "S3 key prefix the deploy role may read/write in the state bucket"
  type        = string
  default     = "trellis/staging/"

  validation {
    condition     = trimspace(var.state_key_prefix) != "" && !startswith(var.state_key_prefix, "/")
    error_message = "state_key_prefix must be a non-empty relative S3 key prefix."
  }
}

variable "budget_limit_usd" {
  description = "Monthly AWS cost budget limit in USD"
  type        = number
  default     = 10

  validation {
    condition     = var.budget_limit_usd > 0
    error_message = "budget_limit_usd must be greater than zero."
  }
}

variable "budget_alert_email" {
  description = "Email address that receives monthly AWS Budget alerts (replace the placeholder)"
  type        = string
  default     = "aws-alerts@example.com"

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_alert_email))
    error_message = "budget_alert_email must be a valid email address."
  }
}

variable "enable_dns" {
  description = "Create the Route53 hosted zone and ACM certificate for the Trellis hostnames. Disabled until a domain is provided."
  type        = bool
  default     = false
}

variable "domain_name" {
  description = "Public DNS zone to create when enable_dns = true (e.g. example.com)"
  type        = string
  default     = ""

  validation {
    condition     = !var.enable_dns || can(regex("^[a-z0-9][a-z0-9.-]*\\.[a-z]{2,}$", var.domain_name))
    error_message = "domain_name must be a lowercase DNS name such as example.com when enable_dns = true."
  }
}

variable "api_hostname" {
  description = "Hostname for the Trellis API; must be inside domain_name"
  type        = string
  default     = "api.trellis.example.com"

  validation {
    condition     = !var.enable_dns || var.api_hostname == var.domain_name || endswith(var.api_hostname, ".${var.domain_name}")
    error_message = "api_hostname must be equal to or a subdomain of domain_name when enable_dns = true."
  }
}

variable "ui_hostname" {
  description = "Hostname for the Trellis UI; must be inside domain_name"
  type        = string
  default     = "trellis.example.com"

  validation {
    condition     = !var.enable_dns || var.ui_hostname == var.domain_name || endswith(var.ui_hostname, ".${var.domain_name}")
    error_message = "ui_hostname must be equal to or a subdomain of domain_name when enable_dns = true."
  }
}

variable "tags" {
  description = "Additional tags applied to all bootstrap resources"
  type        = map(string)
  default     = {}
}
