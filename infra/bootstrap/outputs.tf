output "state_bucket_name" {
  description = "S3 bucket for Terraform remote state; set as GitHub variable TF_STATE_BUCKET"
  value       = aws_s3_bucket.state.bucket
}

output "state_bucket_arn" {
  description = "ARN of the Terraform state bucket"
  value       = aws_s3_bucket.state.arn
}

output "state_key_prefix" {
  description = "S3 key prefix granted to the deploy role"
  value       = local.state_key_prefix
}

output "github_actions_role_arn" {
  description = "IAM role ARN for GitHub Actions; set as GitHub variable STAGING_AWS_ROLE_ARN"
  value       = aws_iam_role.github_deploy.arn
}

output "github_oidc_provider_arn" {
  description = "GitHub Actions OIDC provider ARN"
  value       = local.github_oidc_provider
}

output "github_oidc_subject" {
  description = "Exact OIDC subject claim trusted by the deploy role"
  value       = local.github_subject
}

output "monthly_budget_name" {
  description = "Name of the monthly AWS Budget"
  value       = aws_budgets_budget.monthly.name
}

output "dns_enabled" {
  description = "Whether the optional Route53 + ACM resources are enabled"
  value       = var.enable_dns
}

output "route53_zone_id" {
  description = "Route53 hosted zone ID when enable_dns = true, otherwise null"
  value       = var.enable_dns ? aws_route53_zone.this[0].zone_id : null
}

output "route53_name_servers" {
  description = "Name servers to delegate at the registrar when enable_dns = true"
  value       = var.enable_dns ? aws_route53_zone.this[0].name_servers : []
}

output "acm_certificate_arn" {
  description = "Validated ACM certificate ARN when enable_dns = true; set as GitHub variable ACM_CERTIFICATE_ARN"
  value       = var.enable_dns ? aws_acm_certificate_validation.this[0].certificate_arn : ""
}

output "api_hostname" {
  description = "API hostname when enable_dns = true"
  value       = var.enable_dns ? var.api_hostname : ""
}

output "ui_hostname" {
  description = "UI hostname when enable_dns = true"
  value       = var.enable_dns ? var.ui_hostname : ""
}

output "staging_backend_hint" {
  description = "Values to pass to terraform init -backend-config for infra/terraform"
  value = {
    bucket       = aws_s3_bucket.state.bucket
    key          = "trellis/staging/terraform.tfstate"
    region       = var.aws_region
    use_lockfile = true
  }
}
