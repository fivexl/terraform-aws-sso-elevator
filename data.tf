data "aws_region" "current" {}

data "aws_caller_identity" "current" {}

# Organizations permissions the principal running Terraform needs: docs/cli.md "Requirements".
data "aws_organizations_organization" "current" {}

data "aws_ssoadmin_instances" "all" {
  count = var.sso_instance_arn == "" ? 1 : 0
}

data "aws_partition" "current" {}
