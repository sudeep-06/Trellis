output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "cluster_endpoint" {
  value = aws_eks_cluster.this.endpoint
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "rds_endpoint" {
  value = aws_db_instance.postgres.endpoint
}

output "redis_endpoint" {
  value = aws_elasticache_replication_group.redis.primary_endpoint_address
}

output "efs_file_system_id" {
  value = aws_efs_file_system.uploads.id
}

output "app_secret_arn" {
  value = aws_secretsmanager_secret.app.arn
}

output "certificate_arn" {
  value = var.acm_certificate_arn != "" ? var.acm_certificate_arn : (length(aws_acm_certificate_validation.trellis) > 0 ? aws_acm_certificate_validation.trellis[0].certificate_arn : "")
}

output "helm_upgrade_command" {
  value = "helm upgrade --install trellis ./charts/trellis --namespace trellis --create-namespace --values ./charts/trellis/values-staging.yaml --set image.tag=<SHA>"
}
