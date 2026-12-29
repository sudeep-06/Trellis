# AWS bootstrap (one-time, run by an AWS administrator)

This directory holds the **account-level prerequisites** for the staging stack.
It is applied once by you with your own AWS admin credentials — GitHub Actions
never runs this module, and no credentials are stored in the repository.

It adds only what `infra/terraform/` does not already provision:

| Item | Status |
|---|---|
| S3 bucket for Terraform state (versioning, SSE-S3, public-access block, TLS-only policy, lifecycle rules, native S3 state locking) | **added here** |
| GitHub Actions OIDC provider + `trellis-staging-github-deploy` role (repo + `staging` environment scoped) | **added here** |
| Monthly AWS Budget at $10 with email alerts | **added here** |
| Optional Route53 hosted zone + ACM certificate (`enable_dns`, default `false`) | **added here** |
| VPC, EKS, ECR, RDS, Redis, EFS, IRSA, cluster add-ons, optional in-stack ACM | already in `infra/terraform/` — not duplicated |

## Files

```text
infra/bootstrap/
  versions.tf              Terraform >= 1.10, AWS provider ~> 5.70, local bootstrap state
  main.tf                  provider, account/partition locals, naming
  variables.tf             safe defaults, validation, DNS flag defaults to false
  bucket.tf                S3 state bucket + security/lifecycle/policy
  iam.tf                   GitHub OIDC provider, deploy role, 3 scoped policies
  budget.tf                $10 monthly COST budget + 80%/100% notifications
  dns.tf                   optional Route53 zone + DNS-validated ACM certificate
  outputs.tf               role ARN, bucket, DNS/ACM outputs, backend hint
  terraform.tfvars.example copy to terraform.tfvars (gitignored)
```

Bootstrap keeps its own small state locally (`terraform.tfstate`, gitignored);
the staging stack uses the S3 bucket created here. Native S3 locking is already
configured in `infra/terraform/versions.tf` (`use_lockfile = true`), so no
DynamoDB table or extra lock resource is needed.

## Expected monthly cost

| Resource | Estimated cost |
|---|---|
| S3 state bucket (typically < 1 MB of state + 90 days of noncurrent versions; SSE-S3, requests) | ~$0.00–$0.10 / month |
| GitHub OIDC provider, IAM role, 3 customer-managed policies | $0.00 |
| AWS Budget (first two budgets per account free; email subscribers need no SNS) | $0.00 |
| Route53 hosted zone **only when `enable_dns = true`** | $0.50 / month |
| ACM public certificate (DNS validation) | $0.00 |
| Route53 queries (if DNS enabled, first billion queries) | $0.40 per million, negligible |

**Total default (DNS disabled): ~$0.00–$0.10 / month. With DNS enabled:
~$0.50–$0.60 / month.** This does not include the staging stack itself
(roughly $200–$350/month, see `docs/eks-deployment.md`).

## Apply steps (run these yourself)

Prerequisites: Terraform **>= 1.10** (S3 lockfiles), AWS CLI v2, and an AWS
principal that can manage S3, IAM, Budgets (and Route53/ACM only if you enable
DNS). Never commit `terraform.tfvars` or `*.tfstate`.

```bash
cd infra/bootstrap
cp terraform.tfvars.example terraform.tfvars
$EDITOR terraform.tfvars        # at least replace budget_alert_email

terraform init
terraform fmt -check -recursive
terraform validate
terraform plan -out=tfplan
terraform apply tfplan
terraform output
```

Keep `enable_dns = false` until you have a real domain. Important outputs:

- `github_actions_role_arn` → GitHub variable `STAGING_AWS_ROLE_ARN`
- `state_bucket_name` → GitHub variable `TF_STATE_BUCKET`
- `github_oidc_provider_arn`, `state_bucket_arn`, `monthly_budget_name`
- `staging_backend_hint` → `terraform init -backend-config=...` values

The deploy role trusts only this exact OIDC subject:

```text
repo:<github_repository>:environment:<github_environment>
# default: repo:sudeep-06/Trellis:environment:staging
```

with `aud = sts.amazonaws.com`. Both `deploy-staging.yml` and
`terraform-plan.yml` already run in the GitHub `staging` environment. Create
that GitHub environment with required reviewers and branch restrictions, then
add repository/environment variables:

| GitHub variable | Value |
|---|---|
| `AWS_REGION` | e.g. `us-east-1` |
| `STAGING_AWS_ROLE_ARN` | `github_actions_role_arn` output |
| `TF_STATE_BUCKET` | `state_bucket_name` output |
| `OIDC_ISSUER` | Keycloak realm URL |
| `STAGING_API_HOST`, `STAGING_UI_HOST` | hostnames |
| `ACM_CERTIFICATE_ARN` | `acm_certificate_arn` output when using bootstrap DNS/ACM |
| `ROUTE53_ZONE_NAME` | leave empty when using bootstrap DNS/ACM |

Then initialize the staging stack against the new bucket:

```bash
cd infra/terraform
terraform init -input=false \
  -backend-config="bucket=<state_bucket_name>" \
  -backend-config="key=trellis/staging/terraform.tfstate" \
  -backend-config="region=us-east-1"
terraform plan -var-file=environments/staging.tfvars.example   # with admin creds
```

Pushes to `main` (and manual workflow dispatch) then run `deploy-staging.yml`
using the OIDC role; PRs run `terraform-plan.yml`.

## Enabling DNS/ACM later

1. Set in `infra/bootstrap/terraform.tfvars`:

   ```hcl
   enable_dns   = true
   domain_name  = "example.com"
   ui_hostname  = "trellis.example.com"
   api_hostname = "api.trellis.example.com"
   ```

2. `terraform apply`; copy `route53_name_servers` output to your registrar as
   the NS delegation for `domain_name`.
3. Set GitHub variable `ACM_CERTIFICATE_ARN` to `acm_certificate_arn` and leave
   `ROUTE53_ZONE_NAME` unset. `infra/terraform` accepts `acm_certificate_arn`
   (`TF_VAR_acm_certificate_arn`) and skips creating its own certificate.
4. After the ingress/ALB exists, create `api_hostname` and `ui_hostname` alias
   records in the hosted zone pointing at the ALB DNS name
   (`kubectl -n trellis get ingress`). ACM public certificates and validation
   records are free; the hosted zone is $0.50/month.

The alternative existing-zone path (`ROUTE53_ZONE_NAME` set) still makes
`infra/terraform` create an ACM certificate itself. Because the deploy role is
deliberately **not** granted Route53/ACM write access, use the bootstrap-owned
certificate path for unattended GitHub deploys (or manage that path manually).

## IAM permissions granted to the deploy role

Trust policy (not an IAM permission): `sts:AssumeRoleWithWebIdentity` from the
GitHub OIDC provider, constrained by `aud = sts.amazonaws.com` and the exact
`sub` above. Session duration is 1 hour. Three customer-managed policies are
attached (no `AdministratorAccess`, no AWS managed write policies).

### `<role>-platform` — state, networking, EKS, ECR

| Actions | Resource / condition | Why |
|---|---|---|
| `s3:ListBucket`, `s3:GetBucketVersioning`, `s3:GetBucketLocation` | state bucket ARN | Terraform S3 backend reads bucket state/location; `ListBucket` scoped to the state bucket |
| `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` | `<state bucket>/<state_key_prefix>/*` | Read/write/lock `trellis/staging/terraform.tfstate` and `.tflock` (prefix-scoped) |
| `sts:GetCallerIdentity` | `*` | AWS provider/CLI account identity check |
| `ec2:CreateVpc`, `DeleteVpc`, `DescribeVpcs`, `DescribeVpcAttribute`, `ModifyVpcAttribute` | `*`, region-conditioned | VPC and DNS attributes |
| `ec2:CreateSubnet`, `DeleteSubnet`, `DescribeSubnets`, `ModifySubnetAttribute` | `*`, region-conditioned | Two public + two private subnets and public-IP attribute |
| `ec2:CreateInternetGateway`, `DeleteInternetGateway`, `AttachInternetGateway`, `DetachInternetGateway`, `DescribeInternetGateways` | `*`, region-conditioned | Public internet gateway |
| `ec2:AllocateAddress`, `ReleaseAddress`, `DescribeAddresses`, `CreateNatGateway`, `DeleteNatGateway`, `DescribeNatGateways` | `*`, region-conditioned | NAT gateway and its EIP |
| `ec2:CreateRouteTable`, `DeleteRouteTable`, `DescribeRouteTables`, `CreateRoute`, `DeleteRoute`, `ReplaceRoute`, `AssociateRouteTable`, `DisassociateRouteTable` | `*`, region-conditioned | Public/private route tables |
| `ec2:CreateSecurityGroup`, `DeleteSecurityGroup`, `DescribeSecurityGroups`, `DescribeSecurityGroupRules`, `AuthorizeSecurityGroupIngress`, `AuthorizeSecurityGroupEgress`, `RevokeSecurityGroupIngress`, `RevokeSecurityGroupEgress`, `ModifySecurityGroupRules`, `DescribeNetworkInterfaces` | `*`, region-conditioned | ALB/node/data/EFS security groups and refresh |
| `ec2:DescribeAvailabilityZones`, `DescribeTags`, `CreateTags`, `DeleteTags` | `*`, region-conditioned | AZ selection and resource tags |
| `eks:CreateCluster`, `DeleteCluster`, `DescribeCluster`, `UpdateClusterConfig`, `UpdateClusterVersion`, `DescribeUpdate`, `ListUpdates`, `TagResource`, `UntagResource`, `ListTagsForResource`, `AccessKubernetesApi` | cluster ARN | Manage the staging EKS cluster and call Kubernetes (`helm`/`kubectl`) as cluster creator |
| `eks:ListClusters` | `*` | AWS provider lookup |
| `eks:CreateNodegroup`, `DeleteNodegroup`, `DescribeNodegroup`, `UpdateNodegroupConfig`, `UpdateNodegroupVersion`, `ListNodegroups`, `TagResource`, `UntagResource`, `ListTagsForResource` | nodegroup ARN | Managed node group lifecycle |
| `ecr:GetAuthorizationToken` | `*` (API requirement) | `aws-actions/amazon-ecr-login` and Docker push |
| `ecr:CreateRepository`, `DeleteRepository`, `DescribeRepositories`, `DescribeImages`, `ListImages`, `BatchGetImage`, `BatchDeleteImage`, `BatchCheckLayerAvailability`, `GetDownloadUrlForLayer`, `InitiateLayerUpload`, `UploadLayerPart`, `CompleteLayerUpload`, `PutImage`, `PutImageTagMutability`, `PutImageScanningConfiguration`, `GetLifecyclePolicy`, `PutLifecyclePolicy`, `DeleteLifecyclePolicy`, `ListTagsForResource`, `TagResource`, `UntagResource` | `repository/trellis/staging` | Manage ECR repo/lifecycle/scanning config and build/push the app image |

### `<role>-data` — RDS, ElastiCache, EFS, Secrets Manager

| Actions | Resource | Why |
|---|---|---|
| `rds:CreateDBInstance`, `DeleteDBInstance`, `DescribeDBInstances`, `ModifyDBInstance`, `AddTagsToResource`, `RemoveTagsFromResource`, `ListTagsForResource` | `db:trellis-staging-postgres` | RDS PostgreSQL instance |
| `rds:CreateDBSubnetGroup`, `DeleteDBSubnetGroup`, `DescribeDBSubnetGroups` | `subgrp:trellis-staging-postgres` | Private DB subnet group |
| `elasticache:CreateReplicationGroup`, `DeleteReplicationGroup`, `DescribeReplicationGroups`, `ModifyReplicationGroup`, `AddTagsToResource`, `RemoveTagsFromResource`, `ListTagsForResource` | `replicationgroup:trellis-staging-redis` | Redis replication group |
| `elasticache:CreateCacheSubnetGroup`, `DeleteCacheSubnetGroup`, `DescribeCacheSubnetGroups` | `subnetgroup:trellis-staging-redis` | Private cache subnet group |
| `elasticfilesystem:CreateFileSystem`, `DeleteFileSystem`, `DescribeFileSystems`, `UpdateFileSystem`, `CreateTags`, `DeleteTags`, `ListTagsForResource` | EFS file-system ARNs in the account/region | Shared RWX uploads volume |
| `elasticfilesystem:CreateMountTarget`, `DeleteMountTarget`, `DescribeMountTargets`, `DescribeMountTargetSecurityGroups` | EFS file-system/mount-target ARNs plus account/region subnet and security-group ARNs | Mount targets in private subnets |
| `secretsmanager:CreateSecret`, `DeleteSecret`, `DescribeSecret`, `GetSecretValue`, `PutSecretValue`, `UpdateSecret`, `RestoreSecret`, `GetResourcePolicy`, `ListSecretVersionIds`, `TagResource`, `UntagResource` | `secret:trellis/staging/*` | Create/refresh the single app secret JSON (DB/Redis/Qdrant/connector keys) |

### `<role>-iam` — staging IAM roles only

| Actions | Resource / condition | Why |
|---|---|---|
| `iam:CreateRole`, `DeleteRole`, `GetRole`, `UpdateAssumeRolePolicy`, `TagRole`, `UntagRole`, `ListRoleTags`, `ListInstanceProfilesForRole`, `ListRolePolicies`, `GetRolePolicy`, `PutRolePolicy`, `DeleteRolePolicy`, `ListAttachedRolePolicies` | exactly the four `trellis-staging-{cluster-role,node-role,external-secrets,alb-controller}` roles | Manage cluster/node/IRSA roles and inline policies |
| `iam:AttachRolePolicy`, `DetachRolePolicy` | the four staging roles, condition `iam:PolicyARN` = exactly `AmazonEKSClusterPolicy`, `AmazonEKSVPCResourceController`, `AmazonEKSWorkerNodePolicy`, `AmazonEKS_CNI_Policy`, `AmazonEC2ContainerRegistryReadOnly`, `AmazonEFSCSIDriverPolicy` | Attach only the six AWS managed policies used by `eks.tf`; cannot attach AdministratorAccess |
| `iam:PassRole` | only cluster-role and node-role ARNs, condition `iam:PassedToService` = `eks.amazonaws.com` or `ec2.amazonaws.com` | EKS API requires passing these two roles when creating the cluster/node group |
| `iam:CreateOpenIDConnectProvider`, `DeleteOpenIDConnectProvider`, `GetOpenIDConnectProvider`, `UpdateOpenIDConnectProviderThumbprint`, `TagOpenIDConnectProvider`, `UntagOpenIDConnectProvider`, `ListOpenIDConnectProviderTags` | `oidc-provider/*` in this account | Terraform creates the EKS OIDC provider used by IRSA |
| `iam:ListOpenIDConnectProviders` | `*` (list API requirement) | Provider lookup |
| `iam:CreateServiceLinkedRole` | `role/aws-service-role/*`, condition `iam:AWSServiceName` = EKS/RDS/ElastiCache/EFS only | First-time service-linked roles when AWS requires them |

Out of scope for the deploy role: no Route53/ACM permissions, no S3 access
outside the state prefix, no Secrets Manager access outside
`trellis/staging/*`, no IAM user/access-key management, no arbitrary managed
policy attachment, and no `AdministratorAccess`.

## Destroy and rollback

- **Routine rollback:** revert the application commit, use `helm rollback`, or
  re-run the workflow against the previous commit. Leave the bootstrap stack
  and state bucket in place.
- **Teardown order:** destroy the staging stack first with admin credentials
  (`terraform -chdir=infra/terraform destroy ...` with the same
  `-backend-config`/var file); wait for the ALB/ingress and cluster to be gone.
  Then remove any manually created DNS alias records and, if DNS was enabled,
  `terraform -chdir=infra/bootstrap destroy -var-file=terraform.tfvars` (same
  `enable_dns`/domain variables as apply).
- **State bucket protection:** the bucket has `prevent_destroy = true`,
  versioning, and denies non-TLS requests. Intentional deletion requires:
  1. Back up the latest `terraform.tfstate` and note the bucket contents.
  2. Remove the `prevent_destroy` guard in `bucket.tf` (or remove the bucket
     from Terraform state) and empty all object versions and delete markers
     (for example via S3 lifecycle expiration or the AWS CLI); the bucket will
     not delete while objects/versions remain.
  3. Destroy the remaining bootstrap resources. If the GitHub OIDC provider was
     reused from elsewhere (`create_github_oidc_provider = false`), bootstrap
     never owned it and will not delete it.
- **Partial apply / drift:** re-run `terraform plan` from `infra/bootstrap`
  using the local `terraform.tfstate`; bootstrap is idempotent. If local state
  is lost, re-import by resource ID following Terraform import docs before
  applying, and never delete the state bucket as a shortcut.

## Local validation (no credentials, no apply)

```bash
terraform -chdir=infra/bootstrap fmt -check -recursive
terraform -chdir=infra/bootstrap init -backend=false
terraform -chdir=infra/bootstrap validate
```
