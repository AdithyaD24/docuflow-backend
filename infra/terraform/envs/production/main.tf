# DocuFlow production. State lives in S3 (bucket + lock table created once by hand, see
# docs/runbooks/deploy.md):  terraform init -backend-config=backend.hcl

terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.70" }
  }
  backend "s3" {
    key     = "docuflow/production/terraform.tfstate"
    encrypt = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "docuflow", Environment = "production", ManagedBy = "terraform" }
  }
}

variable "region" {
  type    = string
  default = "eu-west-1"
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
variable "alarm_email" {
  type    = string
  default = ""
}
variable "ai_enabled" {
  type    = bool
  default = false
}

module "docuflow" {
  source                   = "../../modules/stack"
  name                     = "docuflow-production"
  environment              = "production"
  github_repositories      = ["AdithyaD24/docuflow-backend", "AdithyaD24/docuflow-frontend"]
  api_certificate_arn      = var.api_certificate_arn
  app_url                  = var.app_url
  frontend_aliases         = var.frontend_aliases
  frontend_certificate_arn = var.frontend_certificate_arn
  alarm_email              = var.alarm_email
  ai_enabled               = var.ai_enabled
  high_availability        = true
  db_instance_class        = "db.r7g.large"
}

output "docuflow" { value = module.docuflow }
