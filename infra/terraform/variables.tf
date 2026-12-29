variable "aws_region" {
  description = "AWS region for the staging environment"
  type        = string
  default     = "us-east-1"
}

variable "environment" {
  description = "Environment name (staging | prod)"
  type        = string
  default     = "staging"

  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod"
  }
}

variable "cluster_name" {
  description = "EKS cluster name"
  type        = string
  default     = "trellis-staging"
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "single_nat_gateway" {
  description = "One NAT gateway for staging cost savings; use false in prod"
  type        = bool
  default     = true
}

variable "node_instance_type" {
  type    = string
  default = "t3.medium"
}

variable "node_desired_size" {
  type    = number
  default = 2
}

variable "node_min_size" {
  type    = number
  default = 1
}

variable "node_max_size" {
  type    = number
  default = 4
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "redis_node_type" {
  type    = string
  default = "cache.t4g.micro"
}

variable "qdrant_instance_type" {
  description = "EC2 instance type hint for pods requesting Qdrant resources"
  type        = string
  default     = "t3.medium"
}

variable "ecr_image_retention_count" {
  type    = number
  default = 10
}

variable "skip_final_snapshot" {
  description = "Set false in prod"
  type        = bool
  default     = true
}

variable "route53_zone_name" {
  description = "Existing Route53 hosted zone for api/ui DNS records; empty skips DNS"
  type        = string
  default     = ""
}

variable "acm_certificate_arn" {
  description = "Existing validated ACM certificate ARN (e.g. from infra/bootstrap DNS/ACM). When set, this stack skips creating its own certificate."
  type        = string
  default     = ""
}

variable "api_hostname" {
  type    = string
  default = "api.trellis.example.com"
}

variable "ui_hostname" {
  type    = string
  default = "trellis.example.com"
}

variable "tags" {
  type    = map(string)
  default = {}
}
