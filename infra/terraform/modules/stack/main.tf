# One DocuFlow environment: network, data stores, ECS services, SPA hosting, alarms, and the
# IAM role GitHub Actions assumes (OIDC, no long-lived keys) to deploy it.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.70" }
  }
}

variable "name" { type = string }
variable "environment" { type = string }
variable "github_repositories" {
  description = "owner/repo allowed to deploy (backend and frontend)."
  type        = list(string)
}
variable "deploy_branch" {
  type    = string
  default = "main"
}
variable "api_certificate_arn" { type = string }
variable "app_url" { type = string }
variable "frontend_aliases" {
  type    = list(string)
  default = []
}
variable "frontend_certificate_arn" {
  type    = string
  default = ""
}
variable "high_availability" {
  description = "Multi-AZ database/Redis and one NAT per AZ (production)."
  type        = bool
  default     = false
}
variable "db_instance_class" {
  type    = string
  default = "db.t4g.medium"
}
variable "ai_enabled" {
  type    = bool
  default = false
}
variable "alarm_email" {
  type    = string
  default = ""
}
variable "otel_endpoint" {
  type    = string
  default = ""
}

module "network" {
  source             = "../network"
  name               = var.name
  single_nat_gateway = !var.high_availability
}

# Shared by every ECS task; RDS and Redis accept connections only from it.
resource "aws_security_group" "app" {
  name        = "${var.name}-app"
  description = "DocuFlow ECS tasks"
  vpc_id      = module.network.vpc_id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

module "data" {
  source                = "../data"
  name                  = var.name
  vpc_id                = module.network.vpc_id
  private_subnet_ids    = module.network.private_subnet_ids
  app_security_group_id = aws_security_group.app.id
  db_instance_class     = var.db_instance_class
  db_multi_az           = var.high_availability
  deletion_protection   = var.high_availability
  frontend_origins      = [var.app_url]
}

module "app" {
  source                = "../app"
  name                  = var.name
  environment           = var.environment
  vpc_id                = module.network.vpc_id
  vpc_cidr              = module.network.vpc_cidr
  public_subnet_ids     = module.network.public_subnet_ids
  private_subnet_ids    = module.network.private_subnet_ids
  app_security_group_id = aws_security_group.app.id
  certificate_arn       = var.api_certificate_arn
  app_url               = var.app_url
  documents_bucket      = module.data.documents_bucket
  documents_bucket_arn  = module.data.documents_bucket_arn
  db_address            = module.data.db_address
  redis_address         = module.data.redis_address
  ai_enabled            = var.ai_enabled
  otel_endpoint         = var.otel_endpoint
}

module "frontend" {
  source           = "../frontend"
  name             = var.name
  aliases          = var.frontend_aliases
  certificate_arn  = var.frontend_certificate_arn
  alb_dns_name     = module.app.alb_dns_name
  documents_origin = module.data.documents_origin
}

module "alarms" {
  source                      = "../alarms"
  name                        = var.name
  alarm_email                 = var.alarm_email
  alb_arn_suffix              = module.app.alb_arn_suffix
  api_target_group_arn_suffix = module.app.target_group_arn_suffixes["api"]
  db_identifier               = module.data.db_identifier
  cluster_name                = module.app.cluster_name
}

# ------------------------------------------------------- GitHub Actions deploy role

data "aws_caller_identity" "current" {}

data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
}

data "aws_iam_policy_document" "deploy_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [data.aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values = flatten([for repo in var.github_repositories : [
        "repo:${repo}:ref:refs/heads/${var.deploy_branch}",
        "repo:${repo}:environment:${var.environment}",
      ]])
    }
  }
}

resource "aws_iam_role" "deploy" {
  name               = "${var.name}-github-deploy"
  assume_role_policy = data.aws_iam_policy_document.deploy_assume.json
}

data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPush"
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload",
      "ecr:DescribeImages", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart",
    ]
    resources = ["arn:aws:ecr:*:${data.aws_caller_identity.current.account_id}:repository/${var.name}"]
  }
  statement {
    sid = "EcsDeploy"
    actions = [
      "ecs:DescribeServices", "ecs:DescribeTaskDefinition", "ecs:DescribeTasks",
      "ecs:RegisterTaskDefinition", "ecs:RunTask", "ecs:UpdateService", "ecs:ListTasks",
    ]
    resources = ["*"]
  }
  statement {
    sid       = "PassTaskRoles"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${var.name}-*"]
  }
  statement {
    sid       = "Frontend"
    actions   = ["s3:ListBucket", "s3:PutObject", "s3:DeleteObject", "s3:GetObject"]
    resources = ["arn:aws:s3:::${module.frontend.bucket}", "arn:aws:s3:::${module.frontend.bucket}/*"]
  }
  statement {
    sid       = "Invalidate"
    actions   = ["cloudfront:CreateInvalidation"]
    resources = ["arn:aws:cloudfront::${data.aws_caller_identity.current.account_id}:distribution/${module.frontend.distribution_id}"]
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

# These go into the GitHub environment's variables (see docs/runbooks/deploy.md).
output "deploy_role_arn" { value = aws_iam_role.deploy.arn }
output "ecr_repository_url" { value = module.app.ecr_repository_url }
output "ecs_cluster" { value = module.app.cluster_name }
output "ecs_services" { value = module.app.service_names }
output "migrate_task_definition" { value = module.app.migrate_task_definition }
output "private_subnet_ids" { value = module.network.private_subnet_ids }
output "app_security_group_id" { value = aws_security_group.app.id }
output "app_secret_arn" { value = module.app.app_secret_arn }
output "frontend_bucket" { value = module.frontend.bucket }
output "cloudfront_distribution_id" { value = module.frontend.distribution_id }
output "cloudfront_domain" { value = module.frontend.domain_name }
output "alb_dns_name" { value = module.app.alb_dns_name }
output "documents_bucket" { value = module.data.documents_bucket }
output "db_master_secret_arn" { value = module.data.db_master_secret_arn }
