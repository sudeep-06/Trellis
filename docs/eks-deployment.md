# Staging deployment on AWS EKS (Phase 3D)

Production-shaped staging on EKS with **self-hosted Qdrant StatefulSet**, RDS PostgreSQL,
ElastiCache Redis, EFS shared uploads, External Secrets Operator (AWS Secrets Manager via
IRSA), AWS Load Balancer Controller, and GitHub Actions OIDC deployment. No static AWS
keys are used.

## Layout

```text
infra/bootstrap/          One-time account bootstrap (admin-run, see its README):
                          S3 state bucket, GitHub OIDC deploy role, $10 budget,
                          optional Route53 hosted zone + ACM certificate (enable_dns=false)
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

1. **Bootstrap (admin, once):** follow `infra/bootstrap/README.md` with your own AWS
   admin credentials. It creates the versioned/encrypted S3 state bucket (consumed by
   Terraform 1.10's native `use_lockfile = true` S3 locking), the GitHub OIDC provider,
   the least-privilege `trellis-staging-github-deploy` role and the $10 monthly budget.
   All IAM permissions granted to the deploy role are itemized in that README.
2. **GitHub environment `staging`:** enable required reviewers and set variables:
   - `STAGING_AWS_ROLE_ARN` (bootstrap output), `TF_STATE_BUCKET` (bootstrap output),
     `AWS_REGION`
   - `OIDC_ISSUER` (Keycloak realm URL)
   - `STAGING_API_HOST`, `STAGING_UI_HOST`
   - `ACM_CERTIFICATE_ARN` when using bootstrap DNS/ACM; leave `ROUTE53_ZONE_NAME` empty
   The role trust is scoped to `repo:sudeep-06/Trellis:environment:staging`, which both
   `deploy-staging.yml` and `terraform-plan.yml` use. Ensure your Keycloak `trellis-ui`
   client's redirect URI is `https://<STAGING_UI_HOST>/?view=workspace`
   (see `docs/keycloak.md`).
3. **DNS/ACM (optional, disabled until a domain is provided):** enable it in
   `infra/bootstrap` (`enable_dns = true`, `domain_name`, hostnames), delegate the output
   name servers at your registrar, and set GitHub variable `ACM_CERTIFICATE_ARN` to the
   bootstrap output. The staging stack accepts `acm_certificate_arn`
   (`TF_VAR_acm_certificate_arn`) and skips creating its own certificate. Point
   `<STAGING_API_HOST>` and `<STAGING_UI_HOST>` at the ALB hostname from
   `kubectl -n trellis get ingress` (alias records). The alternative
   `ROUTE53_ZONE_NAME` path creates the ACM certificate in `infra/terraform` itself and
   is intended for manual admin applies, since the deploy role has no Route53/ACM write
   permissions. For prod, replace the scoped ALB Controller policy in `eks.tf` with the
   official AWS policy.
4. **Secrets:** after the first `terraform apply`, edit the AWS Secrets Manager secret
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
