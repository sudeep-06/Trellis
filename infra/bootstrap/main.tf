provider "aws" {
  region = var.aws_region

  default_tags {
    tags = merge(
      {
        Project     = var.project
        Environment = var.environment
        ManagedBy   = "terraform"
        Component   = "bootstrap"
      },
      var.tags,
    )
  }
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = var.aws_region

  name_prefix = "${var.project}-${var.environment}"
  common_tags = {
    Project     = var.project
    Environment = var.environment
  }

  state_bucket_name = var.state_bucket_name != "" ? var.state_bucket_name : "${var.project}-tfstate-${local.account_id}-${local.region}"
  state_key_prefix  = trimsuffix(var.state_key_prefix, "/")
  deploy_role_name  = "${local.name_prefix}-github-deploy"

  cluster_name = var.cluster_name
  cluster_arn  = "arn:${local.partition}:eks:${local.region}:${local.account_id}:cluster/${local.cluster_name}"

  github_oidc_url      = "https://token.actions.githubusercontent.com"
  github_oidc_provider = var.create_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : var.github_oidc_provider_arn
  github_subject       = "repo:${var.github_repository}:environment:${var.github_environment}"

  ecr_repository_arn = "arn:${local.partition}:ecr:${local.region}:${local.account_id}:repository/${local.name_prefix}"
  secret_arn_prefix  = "arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:trellis/${var.environment}/"
}
