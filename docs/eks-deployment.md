# Staging deployment on AWS EKS (Phase 3D)

Production-shaped staging on EKS with **self-hosted Qdrant StatefulSet**, RDS PostgreSQL,
ElastiCache Redis, EFS shared uploads, External Secrets Operator (AWS Secrets Manager via
IRSA), AWS Load Balancer Controller, and GitHub Actions OIDC deployment. No static AWS
keys are used.

## Layout

```text
infra/terraform/          EKS VPC/nodes, ECR, RDS, Redis, EFS, IRSA, cluster add-ons
  versions.tf             provider versions + S3 remote state (use_lockfile = true)
  vpc.tf                  2 AZs, public/private subnets, NAT, security groups
  eks.tf                  EKS cluster, managed node group, OIDC provider, IRSA roles
  data.tf                 ECR, RDS Postgres 16, ElastiCache Redis 7, EFS
  addons.tf               ALB Controller, External Secrets, EFS CSI, StorageClass,
                          ClusterSecretStore, optional ACM certificate
  environments/staging.tfvars.example
charts/trellis/           Helm chart (api, ui, worker, Qdrant StatefulSet, ingress, policy)
  values.yaml, values-staging.yaml
.github/workflows/
  ci.yml                  ruff + pytest + terraform fmt/validate + helm lint/kubeconform
  terraform-plan.yml      PR-only terraform plan via OIDC
  deploy-staging.yml      apply + ECR build/push + helm upgrade --atomic + smoke test
```

## Local validation (no AWS credentials)

```bash
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform init -backend=false && terraform -chdir=infra/terraform validate
helm lint charts/trellis --values charts/trellis/values-staging.yaml
helm template trellis charts/trellis --namespace trellis \
  --values charts/trellis/values-staging.yaml | kubeconform -strict -ignore-missing-schemas -summary
```

## One-time AWS / GitHub setup

1. **Remote state:** create an S3 bucket (versioning + encryption) for Terraform state;
   Terraform 1.10's native S3 lockfile (`use_lockfile = true`) removes the DynamoDB table.
2. **GitHub OIDC role:** create an IAM role trusted by
   `token.actions.githubusercontent.com` for `repo:<owner>/Trellis:ref:refs/heads/main`
   (plus `pull_request` for `terraform-plan.yml`) with permissions to manage the staging
   VPC/EKS/RDS/Redis/EFS/ECR/Secrets Manager/IAM resources. Use the official AWS Load
   Balancer Controller policy in place of the scoped staging policy in `eks.tf` for prod.
3. **GitHub environment `staging`:** enable required reviewers and set variables:
   - `STAGING_AWS_ROLE_ARN`, `TF_STATE_BUCKET`, `AWS_REGION`
   - `OIDC_ISSUER` (Keycloak realm URL), `ROUTE53_ZONE_NAME` (optional)
   - `STAGING_API_HOST`, `STAGING_UI_HOST`
   Ensure your Keycloak `trellis-ui` client's redirect URI is
   `https://<STAGING_UI_HOST>/?view=workspace` (see `docs/keycloak.md`).
4. **DNS:** point `<STAGING_API_HOST>` and `<STAGING_UI_HOST>` at the ALB hostname from
   `kubectl -n trellis get ingress`. If `ROUTE53_ZONE_NAME` is set, Terraform provisions
   an ACM certificate and validates it via DNS; pass its ARN to the chart via
   `ingress.certificateArn`.
5. **Secrets:** after the first `terraform apply`, edit the AWS Secrets Manager secret
   `trellis/staging/secrets` to set `OPENROUTER_API_KEY` and `OIDC_CLIENT_SECRET`.
   Terraform generates `DATABASE_URL`, `REDIS_URL`, `QDRANT_API_KEY` and
   `CONNECTOR_ENCRYPTION_KEY`; `ignore_changes` preserves operator edits.
   External Secrets Operator syncs the JSON secret into Kubernetes as
   `trellis-trellis-secrets` every hour.

## Live deployment

Trigger **Deploy staging (EKS)** via `workflow_dispatch` or push to `main` with the
`staging` environment approval. The workflow:

1. `terraform apply -auto-approve` with `environments/staging.tfvars.example`.
2. Builds and pushes the image to ECR with the commit SHA tag (`scan_on_push = true`).
3. `helm upgrade --install trellis charts/trellis --atomic --timeout 10m` with the new
   image tag, OIDC issuer/redirect URI, hosts and certificate ARN.
4. Waits for deployments and the Qdrant StatefulSet, then curls `/health`, `/` and the UI.
5. On failure, runs `helm rollback trellis` (Terraform state is left intact).

To apply manually from your machine (after `aws sso login` / `aws eks update-kubeconfig`):

```bash
cd infra/terraform
terraform init -backend-config="bucket=..." -backend-config="key=trellis/staging/terraform.tfstate"
terraform plan -var-file=environments/staging.tfvars.example
terraform apply -var-file=environments/staging.tfvars.example
aws eks update-kubeconfig --name trellis-staging --region us-east-1
helm upgrade --install trellis ../../charts/trellis --namespace trellis --create-namespace \
  --values ../../charts/trellis/values-staging.yaml --set image.tag=<SHA>
```

## Self-hosted Qdrant StatefulSet notes

- Single replica + 20Gi gp3 PVC for staging. For multi-replica clustering set
  `qdrant.replicas=3` and `qdrant.clustered=true`, add a `qdrant/config.yaml` ConfigMap
  with `cluster.enabled: true` and peers via the headless `trellis-qdrant` service, and
  use `antiAffinity` across nodes.
- Collection data lives on EBS via `volumeClaimTemplates`; retain PVCs on StatefulSet
  deletion (`helm uninstall` does not delete PVCs). Take periodic Qdrant snapshots to S3
  using `POST /collections/{name}/snapshots` for backups before upgrades.
- `QDRANT_API_KEY` is shared between the StatefulSet (`QDRANT__SERVICE__API_KEY`) and
  Trellis clients, and `acl` has a keyword payload index (created by `ChunkStore`).
- Scale ingestion workers with `worker.replicas` / HPA and OpenRouter embedding rate
  limits, not just CPU.

## Staging cost estimate

Roughly **$200–350/month** in `us-east-1`: EKS control plane ~$73, 2× `t3.medium`
nodes, RDS `db.t4g.micro`, ElastiCache `cache.t4g.micro`, one NAT gateway, ALB, EFS,
and EBS volumes for Qdrant. Set `single_nat_gateway = false`, larger node/db classes and
`skip_final_snapshot = false` for production.
