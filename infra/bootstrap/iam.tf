# GitHub Actions OIDC provider and staging deploy role.
# Trust is limited to this repository and the GitHub environment "staging";
# both deploy-staging.yml and terraform-plan.yml run in that environment.
locals {
  role_arns = {
    cluster          = "arn:${local.partition}:iam::${local.account_id}:role/${local.cluster_name}-cluster-role"
    nodes            = "arn:${local.partition}:iam::${local.account_id}:role/${local.cluster_name}-node-role"
    external_secrets = "arn:${local.partition}:iam::${local.account_id}:role/${local.cluster_name}-external-secrets"
    alb_controller   = "arn:${local.partition}:iam::${local.account_id}:role/${local.cluster_name}-alb-controller"
  }

  staging_role_arns = values(local.role_arns)

  # Exactly the managed policies attached by infra/terraform/eks.tf.
  approved_managed_policies = [
    "arn:${local.partition}:iam::aws:policy/AmazonEKSClusterPolicy",
    "arn:${local.partition}:iam::aws:policy/AmazonEKSVPCResourceController",
    "arn:${local.partition}:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:${local.partition}:iam::aws:policy/AmazonEKS_CNI_Policy",
    "arn:${local.partition}:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    "arn:${local.partition}:iam::aws:policy/service-role/AmazonEFSCSIDriverPolicy",
  ]

  rds_db_arn         = "arn:${local.partition}:rds:${local.region}:${local.account_id}:db:${local.cluster_name}-postgres"
  rds_subnet_arn     = "arn:${local.partition}:rds:${local.region}:${local.account_id}:subgrp:${local.cluster_name}-postgres"
  redis_group_arn    = "arn:${local.partition}:elasticache:${local.region}:${local.account_id}:replicationgroup:${local.cluster_name}-redis"
  redis_subnet_arn   = "arn:${local.partition}:elasticache:${local.region}:${local.account_id}:subnetgroup:${local.cluster_name}-redis"
  efs_filesystem_arn = "arn:${local.partition}:elasticfilesystem:${local.region}:${local.account_id}:file-system/*"
  efs_mount_arn      = "arn:${local.partition}:elasticfilesystem:${local.region}:${local.account_id}:mount-target/*"
  app_secret_arn     = "${local.secret_arn_prefix}*"
  eks_nodegroup_arn  = "arn:${local.partition}:eks:${local.region}:${local.account_id}:nodegroup/${local.cluster_name}/*"
}

resource "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_oidc_provider ? 1 : 0

  url            = local.github_oidc_url
  client_id_list = ["sts.amazonaws.com"]
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58a3a8518e8759bf075b76b750d4f2df264fcd",
  ]

  tags = merge(local.common_tags, { Name = "github-actions-oidc" })
}

data "aws_iam_policy_document" "github_assume_role" {
  statement {
    sid     = "GitHubActionsOIDC"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_provider]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [local.github_subject]
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  name                 = local.deploy_role_name
  description          = "Terraform + Helm staging deploy role assumed by GitHub Actions via OIDC"
  assume_role_policy   = data.aws_iam_policy_document.github_assume_role.json
  max_session_duration = 3600

  tags = merge(local.common_tags, { Name = local.deploy_role_name })
}

data "aws_iam_policy_document" "github_deploy_platform" {
  statement {
    sid    = "TerraformStateBucketReadWrite"
    effect = "Allow"

    actions = [
      "s3:ListBucket",
      "s3:GetBucketLocation",
      "s3:GetBucketVersioning",
    ]

    resources = [aws_s3_bucket.state.arn]
  }

  statement {
    sid    = "TerraformStateObjectReadWrite"
    effect = "Allow"

    actions = [
      "s3:GetObject",
      "s3:PutObject",
      "s3:DeleteObject",
    ]

    resources = ["${aws_s3_bucket.state.arn}/${local.state_key_prefix}/*"]
  }

  statement {
    sid       = "CallerIdentity"
    effect    = "Allow"
    actions   = ["sts:GetCallerIdentity"]
    resources = ["*"]
  }

  statement {
    sid    = "VpcNetworking"
    effect = "Allow"

    actions = [
      "ec2:CreateVpc",
      "ec2:DeleteVpc",
      "ec2:DescribeVpcs",
      "ec2:DescribeVpcAttribute",
      "ec2:ModifyVpcAttribute",
      "ec2:CreateSubnet",
      "ec2:DeleteSubnet",
      "ec2:DescribeSubnets",
      "ec2:ModifySubnetAttribute",
      "ec2:CreateInternetGateway",
      "ec2:DeleteInternetGateway",
      "ec2:AttachInternetGateway",
      "ec2:DetachInternetGateway",
      "ec2:DescribeInternetGateways",
      "ec2:AllocateAddress",
      "ec2:ReleaseAddress",
      "ec2:DescribeAddresses",
      "ec2:CreateNatGateway",
      "ec2:DeleteNatGateway",
      "ec2:DescribeNatGateways",
      "ec2:CreateRouteTable",
      "ec2:DeleteRouteTable",
      "ec2:DescribeRouteTables",
      "ec2:CreateRoute",
      "ec2:DeleteRoute",
      "ec2:ReplaceRoute",
      "ec2:AssociateRouteTable",
      "ec2:DisassociateRouteTable",
      "ec2:CreateSecurityGroup",
      "ec2:DeleteSecurityGroup",
      "ec2:DescribeSecurityGroups",
      "ec2:DescribeSecurityGroupRules",
      "ec2:AuthorizeSecurityGroupIngress",
      "ec2:AuthorizeSecurityGroupEgress",
      "ec2:RevokeSecurityGroupIngress",
      "ec2:RevokeSecurityGroupEgress",
      "ec2:ModifySecurityGroupRules",
      "ec2:DescribeNetworkInterfaces",
      "ec2:DescribeAvailabilityZones",
      "ec2:DescribeTags",
      "ec2:CreateTags",
      "ec2:DeleteTags",
    ]

    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = [local.region]
    }
  }

  statement {
    sid    = "EksCluster"
    effect = "Allow"

    actions = [
      "eks:CreateCluster",
      "eks:DeleteCluster",
      "eks:DescribeCluster",
      "eks:UpdateClusterConfig",
      "eks:UpdateClusterVersion",
      "eks:DescribeUpdate",
      "eks:ListUpdates",
      "eks:TagResource",
      "eks:UntagResource",
      "eks:ListTagsForResource",
      "eks:AccessKubernetesApi",
    ]

    resources = [local.cluster_arn]
  }

  statement {
    sid       = "EksListClusters"
    effect    = "Allow"
    actions   = ["eks:ListClusters"]
    resources = ["*"]
  }

  statement {
    sid    = "EksNodeGroup"
    effect = "Allow"

    actions = [
      "eks:CreateNodegroup",
      "eks:DeleteNodegroup",
      "eks:DescribeNodegroup",
      "eks:UpdateNodegroupConfig",
      "eks:UpdateNodegroupVersion",
      "eks:ListNodegroups",
      "eks:TagResource",
      "eks:UntagResource",
      "eks:ListTagsForResource",
    ]

    resources = [local.eks_nodegroup_arn]
  }

  statement {
    sid       = "EcrAuthorizationToken"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid    = "EcrRepository"
    effect = "Allow"

    actions = [
      "ecr:CreateRepository",
      "ecr:DeleteRepository",
      "ecr:DescribeRepositories",
      "ecr:DescribeImages",
      "ecr:ListImages",
      "ecr:BatchGetImage",
      "ecr:BatchDeleteImage",
      "ecr:BatchCheckLayerAvailability",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload",
      "ecr:PutImage",
      "ecr:PutImageTagMutability",
      "ecr:PutImageScanningConfiguration",
      "ecr:GetLifecyclePolicy",
      "ecr:PutLifecyclePolicy",
      "ecr:DeleteLifecyclePolicy",
      "ecr:ListTagsForResource",
      "ecr:TagResource",
      "ecr:UntagResource",
    ]

    resources = [local.ecr_repository_arn]
  }
}

data "aws_iam_policy_document" "github_deploy_data" {
  statement {
    sid    = "RdsPostgresInstance"
    effect = "Allow"

    actions = [
      "rds:CreateDBInstance",
      "rds:DeleteDBInstance",
      "rds:DescribeDBInstances",
      "rds:ModifyDBInstance",
      "rds:AddTagsToResource",
      "rds:RemoveTagsFromResource",
      "rds:ListTagsForResource",
    ]

    resources = [local.rds_db_arn]
  }

  statement {
    sid    = "RdsPostgresSubnetGroup"
    effect = "Allow"

    actions = [
      "rds:CreateDBSubnetGroup",
      "rds:DeleteDBSubnetGroup",
      "rds:DescribeDBSubnetGroups",
    ]

    resources = [local.rds_subnet_arn]
  }

  statement {
    sid    = "ElastiCacheRedisReplicationGroup"
    effect = "Allow"

    actions = [
      "elasticache:CreateReplicationGroup",
      "elasticache:DeleteReplicationGroup",
      "elasticache:DescribeReplicationGroups",
      "elasticache:ModifyReplicationGroup",
      "elasticache:AddTagsToResource",
      "elasticache:RemoveTagsFromResource",
      "elasticache:ListTagsForResource",
    ]

    resources = [local.redis_group_arn]
  }

  statement {
    sid    = "ElastiCacheRedisSubnetGroup"
    effect = "Allow"

    actions = [
      "elasticache:CreateCacheSubnetGroup",
      "elasticache:DeleteCacheSubnetGroup",
      "elasticache:DescribeCacheSubnetGroups",
    ]

    resources = [local.redis_subnet_arn]
  }

  statement {
    sid    = "EfsFileSystem"
    effect = "Allow"

    actions = [
      "elasticfilesystem:CreateFileSystem",
      "elasticfilesystem:DeleteFileSystem",
      "elasticfilesystem:DescribeFileSystems",
      "elasticfilesystem:UpdateFileSystem",
      "elasticfilesystem:CreateTags",
      "elasticfilesystem:DeleteTags",
      "elasticfilesystem:ListTagsForResource",
    ]

    resources = [local.efs_filesystem_arn]
  }

  statement {
    sid    = "EfsMountTargets"
    effect = "Allow"

    actions = [
      "elasticfilesystem:CreateMountTarget",
      "elasticfilesystem:DeleteMountTarget",
      "elasticfilesystem:DescribeMountTargets",
      "elasticfilesystem:DescribeMountTargetSecurityGroups",
    ]

    resources = [
      local.efs_filesystem_arn,
      local.efs_mount_arn,
      "arn:${local.partition}:ec2:${local.region}:${local.account_id}:subnet/*",
      "arn:${local.partition}:ec2:${local.region}:${local.account_id}:security-group/*",
    ]
  }

  statement {
    sid    = "SecretsManagerAppSecret"
    effect = "Allow"

    actions = [
      "secretsmanager:CreateSecret",
      "secretsmanager:DeleteSecret",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetSecretValue",
      "secretsmanager:PutSecretValue",
      "secretsmanager:UpdateSecret",
      "secretsmanager:RestoreSecret",
      "secretsmanager:GetResourcePolicy",
      "secretsmanager:ListSecretVersionIds",
      "secretsmanager:TagResource",
      "secretsmanager:UntagResource",
    ]

    resources = [local.app_secret_arn]
  }
}

data "aws_iam_policy_document" "github_deploy_iam" {
  statement {
    sid    = "ManageStagingRoles"
    effect = "Allow"

    actions = [
      "iam:CreateRole",
      "iam:DeleteRole",
      "iam:GetRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:ListRoleTags",
      "iam:ListInstanceProfilesForRole",
      "iam:ListRolePolicies",
      "iam:GetRolePolicy",
      "iam:PutRolePolicy",
      "iam:DeleteRolePolicy",
      "iam:ListAttachedRolePolicies",
    ]

    resources = local.staging_role_arns
  }

  statement {
    sid    = "AttachApprovedManagedPolicies"
    effect = "Allow"

    actions = [
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
    ]

    resources = local.staging_role_arns

    condition {
      test     = "StringEquals"
      variable = "iam:PolicyARN"
      values   = local.approved_managed_policies
    }
  }

  statement {
    sid    = "PassStagingServiceRoles"
    effect = "Allow"

    actions   = ["iam:PassRole"]
    resources = [local.role_arns.cluster, local.role_arns.nodes]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["eks.amazonaws.com", "ec2.amazonaws.com"]
    }
  }

  statement {
    sid    = "ManageOidcProviders"
    effect = "Allow"

    actions = [
      "iam:CreateOpenIDConnectProvider",
      "iam:DeleteOpenIDConnectProvider",
      "iam:GetOpenIDConnectProvider",
      "iam:UpdateOpenIDConnectProviderThumbprint",
      "iam:TagOpenIDConnectProvider",
      "iam:UntagOpenIDConnectProvider",
      "iam:ListOpenIDConnectProviderTags",
    ]

    resources = ["arn:${local.partition}:iam::${local.account_id}:oidc-provider/*"]
  }

  statement {
    sid       = "ListOidcProviders"
    effect    = "Allow"
    actions   = ["iam:ListOpenIDConnectProviders"]
    resources = ["*"]
  }

  statement {
    sid       = "CreateServiceLinkedRoles"
    effect    = "Allow"
    actions   = ["iam:CreateServiceLinkedRole"]
    resources = ["arn:${local.partition}:iam::${local.account_id}:role/aws-service-role/*"]

    condition {
      test     = "StringEquals"
      variable = "iam:AWSServiceName"
      values = [
        "eks.amazonaws.com",
        "rds.amazonaws.com",
        "elasticache.amazonaws.com",
        "elasticfilesystem.amazonaws.com",
      ]
    }
  }
}

resource "aws_iam_policy" "github_deploy_platform" {
  name        = "${local.deploy_role_name}-platform"
  description = "Staging platform management for the GitHub Actions deploy role"
  policy      = data.aws_iam_policy_document.github_deploy_platform.json
  tags        = local.common_tags
}

resource "aws_iam_policy" "github_deploy_data" {
  name        = "${local.deploy_role_name}-data"
  description = "Staging RDS, ElastiCache, EFS and Secrets Manager management for the GitHub Actions deploy role"
  policy      = data.aws_iam_policy_document.github_deploy_data.json
  tags        = local.common_tags
}

resource "aws_iam_policy" "github_deploy_iam" {
  name        = "${local.deploy_role_name}-iam"
  description = "Scoped IAM role management for the GitHub Actions deploy role"
  policy      = data.aws_iam_policy_document.github_deploy_iam.json
  tags        = local.common_tags
}

resource "aws_iam_role_policy_attachment" "github_deploy_platform" {
  role       = aws_iam_role.github_deploy.name
  policy_arn = aws_iam_policy.github_deploy_platform.arn
}

resource "aws_iam_role_policy_attachment" "github_deploy_data" {
  role       = aws_iam_role.github_deploy.name
  policy_arn = aws_iam_policy.github_deploy_data.arn
}

resource "aws_iam_role_policy_attachment" "github_deploy_iam" {
  role       = aws_iam_role.github_deploy.name
  policy_arn = aws_iam_policy.github_deploy_iam.arn
}
