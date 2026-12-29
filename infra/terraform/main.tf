provider "aws" {
  region = var.aws_region
  default_tags {
    tags = merge(
      {
        Project     = "trellis"
        Environment = var.environment
        ManagedBy   = "terraform"
      },
      var.tags,
    )
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}

locals {
  azs            = slice(data.aws_availability_zones.available.names, 0, 2)
  public_cidrs   = [cidrsubnet(var.vpc_cidr, 3, 0), cidrsubnet(var.vpc_cidr, 3, 1)]
  private_cidrs  = [cidrsubnet(var.vpc_cidr, 3, 2), cidrsubnet(var.vpc_cidr, 3, 3)]
  pod_cidr       = cidrsubnet(var.vpc_cidr, 4, 8)
  cluster_name   = var.cluster_name
  common_tags    = { Project = "trellis", Environment = var.environment }
  secret_name    = "trellis/${var.environment}/secrets"
  oidc_issuer    = aws_eks_cluster.this.identity[0].oidc[0].issuer
  oidc_provider  = trimprefix(local.oidc_issuer, "https://")
  ecr_repository = aws_ecr_repository.app.name
}

resource "random_password" "db" {
  length  = 32
  special = false
}

resource "random_password" "redis" {
  length  = 32
  special = false
}

resource "random_password" "qdrant_api_key" {
  length  = 40
  special = false
}

resource "random_password" "connector_encryption_key" {
  length  = 32
  special = false
}

# Single JSON secret synced into Kubernetes by External Secrets Operator (IRSA).
# OpenRouter and OIDC client secrets are injected by operators after first apply.
resource "aws_secretsmanager_secret" "app" {
  name                    = local.secret_name
  recovery_window_in_days = var.environment == "prod" ? 30 : 0
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    DATABASE_URL             = "postgresql://trellis:${random_password.db.result}@${aws_db_instance.postgres.endpoint}/trellis"
    REDIS_URL                = "redis://:${random_password.redis.result}@${aws_elasticache_replication_group.redis.primary_endpoint_address}:6379/0"
    QDRANT_API_KEY           = random_password.qdrant_api_key.result
    CONNECTOR_ENCRYPTION_KEY = random_password.connector_encryption_key.result
    OPENROUTER_API_KEY       = ""
    OIDC_CLIENT_SECRET       = ""
  })
  lifecycle {
    ignore_changes = [secret_string]
  }
}
