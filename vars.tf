variable "ecr_repo_name" {
  description = "The name of the ECR repository."
  type        = string
  default     = "aws-sso-elevator"
}

variable "ecr_repo_tag" {
  description = "The tag of the image in the ECR repository."
  type        = string
  # Repository releases use one version for the module, Elevator CLI, and
  # pre-built images. Keep this default aligned with the release tag.
  default = "5.1.0"
}

variable "use_pre_created_image" {
  description = "If true, the image will be pulled from the ECR repository. If false, the image will be built using Docker from the source code."
  type        = bool
  default     = true
}

variable "ecr_owner_account_id" {
  description = "In what account is the ECR repository located."
  type        = string
  default     = "222341826240"
}

variable "tags" {
  description = "A map of tags to assign to resources."
  type        = map(string)
  default     = {}
}

variable "aws_sns_topic_subscription_email" {
  description = "value for the email address to subscribe to the SNS topic"
  type        = string
  default     = ""
}

variable "slack_bot_token_ssm_parameter_name" {
  description = "Name of the SSM SecureString parameter holding the Slack bot token, read by every Lambda. The module creates it with a placeholder; set the real value with `aws ssm put-parameter --overwrite` (see https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/slack.md)."
  type        = string
  default     = "/sso-elevator/slack-bot-token"
}

variable "slack_signing_secret_ssm_parameter_name" {
  description = "Name of the SSM SecureString parameter holding the Slack signing secret, read by the access-requester Lambda. The module creates it with a placeholder; set the real value with `aws ssm put-parameter --overwrite` (see https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/slack.md)."
  type        = string
  default     = "/sso-elevator/slack-signing-secret"
}

variable "log_level" {
  description = "value for the log level"
  type        = string
  default     = "INFO"
}

variable "slack_channel_id" {
  description = "value for the Slack channel ID"
  type        = string
}

variable "schedule_expression" {
  description = "recovation schedule expression (will revoke all user-level assignments unknown to the Elevator)"
  type        = string
  default     = "cron(0 23 * * ? *)"
}

variable "schedule_expression_for_check_on_inconsistency" {
  description = "how often revoker should check for inconsistency (warn if found unknown user-level assignments)"
  type        = string
  default     = "rate(2 hours)"
}

variable "sso_instance_arn" {
  description = "value for the SSO instance ARN"
  type        = string
  default     = ""
}

variable "config" {
  description = "value for the SSO Elevator config"
  type        = any
  default     = []
}

variable "group_config" {
  description = "value for the SSO Elevator group config"
  type        = any
  default     = []
}

variable "revoker_lambda_name" {
  description = "value for the revoker lambda name"
  type        = string
  default     = "access-revoker"
}

variable "requester_lambda_name" {
  description = "value for the requester lambda name"
  type        = string
  default     = "access-requester"
}

variable "event_bridge_check_on_inconsistency_rule_name" {
  description = "value for the event bridge check on inconsistency rule name"
  type        = string
  default     = "sso-elevator-check-on-inconsistency"
}

variable "event_bridge_scheduled_revocation_rule_name" {
  description = "value for the event bridge scheduled revocation rule name"
  type        = string
  default     = "sso-elevator-scheduled-revocation"
}

variable "schedule_group_name" {
  description = "value for the schedule group name"
  type        = string
  default     = "sso-elevator-scheduled-revocation"
}

variable "schedule_role_name" {
  description = "value for the schedule role name"
  type        = string
  default     = "sso-elevator-event-bridge-role"
}

variable "revoker_post_update_to_slack" {
  description = "Should revoker send a confirmation of the revocation to Slack?"
  type        = bool
  default     = true
}

variable "s3_bucket_name_for_audit_entry" {
  description = <<EOT
  The name of the S3 bucket that will be used by the module to store logs about every access request.
  If s3_name_of_the_existing_bucket is not provided, the module will create a new bucket with this name.
  EOT
  type        = string
  default     = "sso-elevator-audit-entry"
}

variable "s3_bucket_policy_for_audit_entry" {
  description = <<EOT
  Custom bucket policy JSON for the audit entry bucket created by this module.
  Merged into the s3_baseline bucket policy. Use this to grant extra principals read access on the bucket policy.
  Applied only when the module creates the bucket. Ignored when s3_name_of_the_existing_bucket is set.
  EOT
  type        = string
  default     = null
}

variable "s3_bucket_partition_prefix" {
  description = <<EOT
  The prefix for the S3 audit bucket object partitions.
  Don't use slashes (/) in the prefix, as it will be added automatically, e.g. "logs" will be transformed to "logs/".
  If you want to use the root of the bucket, leave this empty.
  EOT
  type        = string
  default     = "logs"
}

variable "s3_name_of_the_existing_bucket" {
  description = <<EOT
  Name of an existing S3 bucket to use for storing SSO Elevator audit logs.
  An audit log bucket is mandatory.
  If you specify this variable, the module will use your existing bucket.
  Otherwise, if you don't provide this variable, the module will create a new bucket named according to the "s3_bucket_name_for_audit_entry" variable.
  Either way, s3_logging is required (see its description).
  EOT
  type        = string
  default     = ""
}

variable "s3_mfa_delete" {
  description = "Whether to enable MFA delete for the S3 bucket"
  type        = bool
  default     = false
}

variable "s3_object_lock" {
  description = "Enable object lock"
  type        = bool
  default     = false
}

variable "s3_object_lock_configuration" {
  description = "Object lock configuration"
  type        = any
  default = { rule = {
    default_retention = {
      mode  = "GOVERNANCE"
      years = 2
    }
  } }
}

variable "s3_logging" {
  description = <<EOT
  Map containing access bucket logging configuration.
  Required, with at least the target_bucket key: the module always creates the config bucket with access logging,
  and also uses it for the audit bucket when it creates that one (s3_name_of_the_existing_bucket unset).
  EOT
  type        = map(string)
  default     = {}
}

variable "request_expiration_hours" {
  description = "After how many hours should the request expire? If set to 0, the request will never expire."
  type        = number
  default     = 8
}

variable "approver_renotification_initial_wait_time" {
  description = "The initial wait time before the first re-notification to the approver is sent. This is measured in minutes. If set to 0, no re-notifications will be sent."
  type        = number
  default     = 15
}

variable "approver_renotification_backoff_multiplier" {
  description = "The multiplier applied to the wait time for each subsequent notification sent to the approver. Default is 2, which means the wait time will double for each attempt."
  type        = number
  default     = 2
}

variable "max_permissions_duration_time" {
  description = <<EOT
  Maximum duration (in hours) for permissions granted by Elevator. Max number - 48 hours.
  Due to Slack's dropdown limit of 100 items, anything above 48 hours will cause issues when generating half-hour increments
  and Elevator will not display more then 48 hours in the dropdown.
  EOT
  type        = number
  default     = 24
  validation {
    # 0 (or negative) makes get_max_duration_block's computed range empty
    # whenever permission_duration_list_override isn't set -- src/slack_helpers.py's
    # duration dropdown then indexes into that empty list and crashes the
    # request-access modal for every Slack user, and src/main.py's CLI
    # duration check hits the same empty sequence. Both used to reach their
    # generic exception handler (a 500, plus a Slack post) rather than fail
    # here, at the one place a deployer could actually see why.
    condition     = var.max_permissions_duration_time > 0
    error_message = "max_permissions_duration_time must be greater than 0."
  }
}

variable "permission_duration_list_override" {
  description = <<EOT
  An explicit list of duration values to appear in the drop-down menu users use to select how long to request permissions for.
  Each entry in the list should be formatted as "hh:mm", e.g. "01:30" for an hour and a half. Note that while the number of minutes
  must be between 0-59, the number of hours can be any number.
  If this variable is set, the max_permission_duration_time is ignored.
  Note for the CLI (enable_access_requester_cli): the CLI is not restricted to these specific entries the way the Slack dropdown
  is -- it accepts any whole number of minutes up to the highest value in this list, treating the list as a ceiling rather than
  an exact set of allowed durations. For example, an override of ["00:30", "08:00"] lets the CLI request any duration from 1
  minute up to 8 hours, not just those two values.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for d in var.permission_duration_list_override : can(regex("^\\d+:[0-5]\\d$", d))])
    error_message = "Each entry in the permission_duration_list_override must be in the format hh:mm, that is, a number of hours, followed by a colon, followed by a number of minutes."
  }
}

variable "logs_retention_in_days" {
  description = "The number of days you want to retain log events in the log group for both Lambda functions and API Gateway."
  type        = number
  default     = 365
}

variable "management_account_request_hint" {
  description = <<EOT
Shown in Slack and the CLI when someone requests the management account from an elevator deployed in a delegated
administrator account, which cannot grant access there. See https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/deployment.md#sso-delegation.
EOT
  type        = string
  default     = "SSO Elevator runs in the delegated administrator account and cannot create assignments in the management account. Use the group-access shortcut to request a group with access to it (see the docs), or ask your administrators if none is configured."

  validation {
    condition     = length(trim(var.management_account_request_hint, " ")) > 0
    error_message = "management_account_request_hint must not be empty."
  }
}

variable "secondary_fallback_email_domains" {
  type        = list(string)
  default     = []
  description = <<EOT

Value example: ["@new.domain", "@second.domain"]. Every entry MUST start with "@": SSO Elevator appends the entry
directly to the local part of the Slack email ("john.doe" + "@new.domain"), so a bare "new.domain" never matches.
WARNING: 
This feature is STRONGLY DISCOURAGED because it can introduce security risks and open up potential avenues for abuse.

SSO Elevator uses Slack email addresses to find users in AWS SSO. In some cases, the domain of a Slack user's email 
(e.g., "john.doe@old.domain") differs from the domain defined in AWS SSO (e.g., "john.doe@new.domain"). By setting 
these fallback domains, SSO Elevator will attempt to replace the original domain from Slack with each secondary domain 
in order to locate a matching AWS SSO user. 
 
Use Cases:
- This mechanism should only be used in rare or critical situations where you cannot align Slack and AWS SSO domains.

Use Case Example:
- Slack email: john.doe@old.domain
- AWS SSO email: john.doe@new.domain

Without fallback domains, SSO Elevator cannot find the SSO user due to the domain mismatch. By setting 
secondary_fallback_email_domains = ["@new.domain"], SSO Elevator will swap out "@old.domain" for "@new.domain"
(and any other domain in the list) and attempt to locate "john.doe@new.domain" in AWS SSO.

Security Risks & Recommendations:
- If multiple SSO users share the same local-part (before the "@") across different domains, SSO Elevator may 
  grant permissions to the wrong user.
- Disable or remove entries in this variable as soon as you no longer need domain fallback functionality 
  to restore a more secure configuration.

IN SUMMARY:
Use "secondary_fallback_email_domains" ONLY if absolutely necessary. It is best practice to maintain 
consistent, verified email domains in Slack and AWS SSO. Remove these fallback entries as soon as you 
resolve the underlying domain mismatch to minimize security exposure.

Notes:
- SSO Elevator always prioritizes the primary domain from Slack (the Slack user's email) when searching for a user in AWS SSO.
- SSO Elevator adds a one-line :warning: to the request message in Slack if it uses a secondary fallback domain to find a user in AWS SSO.
- The secondary domain feature works **ONLY** for the requester, approvers in the configuration must have the same email domain as in Slack.
EOT

  validation {
    # src/sso.py builds the candidate as local_part + entry, so an entry without the
    # leading "@" ("new.domain") yields "john.doenew.domain" and silently never matches.
    condition     = alltrue([for d in var.secondary_fallback_email_domains : can(regex("^@[^@\\s]+\\.[^@\\s]+$", d))])
    error_message = "Each entry in secondary_fallback_email_domains must be a domain prefixed with \"@\", for example \"@new.domain\", not \"new.domain\"."
  }
}

variable "api_gateway_throttling_burst_limit" {
  description = "The maximum number of requests that API Gateway allows in a burst."
  type        = number
  default     = 5
}

variable "api_gateway_throttling_rate_limit" {
  description = "The maximum number of requests that API Gateway allows per second."
  type        = number
  default     = 1
}

variable "api_gateway_name" {
  description = "The name of the API Gateway for SSO Elevator's access-requester Lambda"
  type        = string
  default     = "sso-elevator-access-requster"
}

variable "send_dm_if_user_not_in_channel" {
  type        = bool
  default     = true
  description = <<EOT
If the user is not in the SSO Elevator channel, Elevator will send them a direct message with the request status
(waiting for approval, discarded, failed, etc.).
Granted and ended access is always sent to the requester by direct message, whatever this setting.
Using this feature requires the following Slack app permissions: "channels:read", "groups:read", and "im:write". 
Please ensure these permissions are enabled in the Slack app configuration.
EOT
}

variable "mention_approvers" {
  description = "Mention eligible approvers in the request thread. Set to false to post requests without mentioning approvers; Elevator still checks that they exist in Slack and sends no approver reminders; approval authorization is unchanged."
  type        = bool
  default     = true
}

variable "lambda_timeout" {
  description = <<EOT
Timeout in seconds for the requester and revoker Lambdas. They wait for IAM Identity Center until 60 seconds
before it: a grant still provisioning then is reported as such, and a revoke still running fails and is retried.
EOT
  type        = number
  default     = 600

  validation {
    condition     = var.lambda_timeout >= 120
    error_message = "lambda_timeout must be at least 120 seconds: Elevator stops waiting for IAM Identity Center 60 seconds before the timeout and needs the rest to report the outcome."
  }
}

variable "lambda_architecture" {
  description = "The instruction set architecture for Lambda functions. Valid values are 'x86_64' or 'arm64'. The pre-built images are x86_64 only: 'arm64' needs use_pre_created_image = false or your own images (ecr_owner_account_id)."
  type        = string
  default     = "x86_64"

  validation {
    condition     = contains(["x86_64", "arm64"], var.lambda_architecture)
    error_message = "lambda_architecture must be either 'x86_64' or 'arm64'"
  }

  # 222341826240 is ecr_owner_account_id's default: FivexL's pre-built images, published for x86_64 only.
  validation {
    condition     = !(var.lambda_architecture == "arm64" && var.use_pre_created_image && var.ecr_owner_account_id == "222341826240")
    error_message = "The pre-built images are x86_64 only. With lambda_architecture = \"arm64\", set use_pre_created_image = false or point ecr_owner_account_id at your own arm64 images: https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/deployment.md#lambda-images"
  }
}

variable "lambda_memory_size" {
  description = "Amount of memory in MB your Lambda Function can use at runtime. Valid value between 128 MB to 10,240 MB (10 GB), in 64 MB increments."
  type        = number
  default     = 256
}

variable "snap_start" {
  description = "Enable Lambda SnapStart on the requester Lambda (see https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/api-gateway.md#snapstart). Set false where Lambda doesn't offer SnapStart for this runtime and package type; apply fails there."
  type        = bool
  default     = true
}

variable "config_bucket_name" {
  description = "Name of the S3 bucket for storing configuration and cache data (accounts, permission sets, and future config files)"
  type        = string
  default     = "sso-elevator-config"
}

variable "cache_enabled" {
  description = "Enable caching of AWS accounts, permission sets, and Identity Store users (names, usernames, emails) in S3, as a fallback if the live AWS API call fails. If set to false, caching is disabled but the S3 bucket will still be created for future config storage."
  type        = bool
  default     = true
}

variable "config_bucket_kms_key_arn" {
  description = "ARN of the KMS key to use for config S3 bucket encryption. If not provided, uses AES256 encryption."
  type        = string
  default     = null
}


# ==========================================
# Attribute Sync Variables
# ==========================================

variable "attribute_sync_enabled" {
  description = "Enable attribute-based group sync feature. When enabled, users will be automatically added to groups based on their Identity Store attributes."
  type        = bool
  default     = false
}

variable "attribute_sync_managed_groups" {
  description = "List of group names to manage via attribute sync. Only these groups will be monitored and modified by the sync process."
  type        = list(string)
  default     = []
}

variable "attribute_sync_rules" {
  description = <<EOT
Attribute mapping rules for group sync. Each rule specifies a group name and the attribute conditions that must be met for a user to be added to that group.
Example:
[
  {
    group_name = "Engineering"
    attributes = {
      department = "Engineering"
      userType = "Employee"
    }
  }
]
EOT
  type = list(object({
    group_name = string
    attributes = map(string)
  }))
  default = []
}

variable "attribute_sync_manual_assignment_policy" {
  description = "Policy for handling manual assignments (users in managed groups who don't match any rules): 'warn' only logs and notifies, 'remove' automatically removes them."
  type        = string
  default     = "remove"

  validation {
    condition     = contains(["warn", "remove"], var.attribute_sync_manual_assignment_policy)
    error_message = "attribute_sync_manual_assignment_policy must be either 'warn' or 'remove'"
  }
}

variable "attribute_sync_schedule" {
  description = "Schedule expression for attribute sync (e.g., 'rate(1 hour)' or 'cron(0 * * * ? *)'). Determines how often the sync runs."
  type        = string
  default     = "rate(1 hour)"
}

variable "attribute_sync_lambda_memory" {
  description = "Memory allocation for attribute syncer Lambda (MB). Increase for large user/group sets."
  type        = number
  default     = 512
}

variable "attribute_sync_lambda_timeout" {
  description = "Timeout for attribute syncer Lambda (seconds). Increase for large user/group sets."
  type        = number
  default     = 300
}

variable "attribute_syncer_lambda_name" {
  description = "Name for the attribute syncer Lambda function."
  type        = string
  default     = "attribute-syncer"
}

variable "attribute_sync_event_rule_name" {
  description = "Name for the EventBridge rule that triggers the attribute syncer."
  type        = string
  default     = "sso-elevator-attribute-sync"
}

variable "identity_store_id" {
  description = "The Identity Store ID. If not provided and sso_instance_arn is also not provided, it will be automatically discovered."
  type        = string
  default     = ""
}

# ==========================================
# CLI access-request path
# ==========================================

variable "enable_access_requester_cli" {
  description = "If true, adds a POST /access-requester-cli route to the requester REST API so the elevator CLI can submit requests directly, signed with the caller's own AWS credentials, instead of only through Slack. Only principals in this AWS Organization can call it. Requires the deployment account to be in an AWS Organization and organizations:DescribeOrganization for the principal running Terraform, plus more Organizations read permissions in the management account or a delegated administrator (see https://github.com/fivexl/terraform-aws-sso-elevator/blob/main/docs/cli.md#requirements). Set to false if you only use Slack."
  type        = bool
  default     = true
}

# ==========================================
# API Gateway protection
# ==========================================

variable "waf_enabled" {
  description = "If true, the module creates a REGIONAL AWS WAF web ACL (per-IP rate limit plus the AWS managed Common, Known Bad Inputs and Amazon IP Reputation rule sets), associates it with the requester API stage, and logs to the CloudWatch log group aws-waf-logs-<api_gateway_name>. Cannot be combined with waf_web_acl_arn. Leave both unset when AWS Firewall Manager associates a web ACL for you."
  type        = bool
  default     = false
}

variable "waf_web_acl_arn" {
  description = "ARN of an existing REGIONAL AWS WAF web ACL to associate with the requester API stage, for organizations that manage a central web ACL. Cannot be combined with waf_enabled."
  type        = string
  default     = null
}

variable "waf_rate_limit" {
  description = "Requests per 5 minutes a single IP may send before the module-created web ACL blocks it. All Slack traffic comes from Slack's shared IPs and one access request is about 5 calls, so keep it well above your peak request rate. Used only when waf_enabled is true."
  type        = number
  default     = 1000

  validation {
    condition     = var.waf_rate_limit >= 10 && floor(var.waf_rate_limit) == var.waf_rate_limit
    error_message = "waf_rate_limit must be a whole number of at least 10 (the AWS WAF minimum)."
  }
}

variable "api_gateway_access_logs_enabled" {
  description = "If true, the module creates a CloudWatch log group and enables access logging on the requester API stage. Requires the account's API Gateway CloudWatch Logs role (aws_api_gateway_account) to be set already; the module does not manage it."
  type        = bool
  default     = false
}
