import json
import os
from typing import Optional

import botocore.config
from aws_lambda_powertools import Logger
from mypy_boto3_s3 import S3Client
from mypy_boto3_ssm import SSMClient
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

import entities
from statement import Statement, GroupStatement


def get_logger(service: Optional[str] = None, level: Optional[str] = None) -> Logger:
    kwargs = {
        "json_default": entities.json_default,
        "level": level or os.environ.get("LOG_LEVEL", "INFO"),
    }
    if service:
        kwargs["service"] = service
    return Logger(**kwargs)


logger = get_logger(service="config")

# For the SnapStart restore hook only: hooks share Lambda's 10 s restore timeout, so a hung read
# fails the restore instead of eating it. Everywhere else keeps botocore's defaults.
FAST_FAIL_BOTO_CONFIG = botocore.config.Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 2})

# sso-admin and identitystore clients: botocore's 60 s read timeout let one hung call outlast the grant's deadline.
IDENTITY_CENTER_BOTO_CONFIG = botocore.config.Config(
    connect_timeout=3, read_timeout=10, retries={"mode": "standard", "total_max_attempts": 3}
)
# Create calls get one attempt: a retry after a lost response could not tell "created" from "conflict".
IDENTITY_CENTER_CREATE_BOTO_CONFIG = IDENTITY_CENTER_BOTO_CONFIG.merge(
    botocore.config.Config(retries={"mode": "standard", "total_max_attempts": 1})
)
# The CLI route answers within API Gateway's 29 s limit, so each call gets one short attempt.
CLI_IDENTITY_CENTER_BOTO_CONFIG = IDENTITY_CENTER_BOTO_CONFIG.merge(
    botocore.config.Config(read_timeout=5, retries={"mode": "standard", "total_max_attempts": 1})
)

SCHEDULER_BOTO_CONFIG = botocore.config.Config(connect_timeout=2, read_timeout=5, retries={"mode": "standard", "total_max_attempts": 3})
# One attempt: a retried CreateSchedule after a lost response fails as "already exists".
SCHEDULER_CREATE_BOTO_CONFIG = SCHEDULER_BOTO_CONFIG.merge(botocore.config.Config(retries={"mode": "standard", "total_max_attempts": 1}))


def is_snap_start_init() -> bool:
    # Lambda sets this both during snapshot init and after every restore.
    return os.environ.get("AWS_LAMBDA_INITIALIZATION_TYPE") == "snap-start"


def load_approval_config_from_s3(s3_client: S3Client, bucket_name: str, s3_key: str) -> dict:
    """
    Load approval configuration from S3.

    Args:
        s3_client: Boto3 S3 client
        bucket_name: Name of the S3 bucket
        s3_key: Key of the S3 object containing configuration

    Returns:
        Dictionary with 'statements' and 'group_statements' keys

    Raises:
        Exception: If S3 retrieval or JSON parsing fails
    """
    try:
        logger.info(f"Loading approval config from s3://{bucket_name}/{s3_key}")
        response = s3_client.get_object(Bucket=bucket_name, Key=s3_key)
        content = response["Body"].read().decode("utf-8")
        config_data = json.loads(content)

        if "statements" not in config_data or "group_statements" not in config_data:
            logger.warning(f"Missing required keys in S3 config. Found keys: {list(config_data.keys())}")
            # Default to empty lists if keys are missing
            config_data.setdefault("statements", [])
            config_data.setdefault("group_statements", [])

        logger.info("Successfully loaded approval config from S3")
        return config_data

    except s3_client.exceptions.NoSuchKey:
        logger.error(f"S3 object not found: s3://{bucket_name}/{s3_key}")
        raise
    except s3_client.exceptions.NoSuchBucket:
        logger.error(f"S3 bucket not found: {bucket_name}")
        raise
    except Exception as e:
        logger.error(
            f"Failed to load approval config from S3: {e}",
            exc_info=True,
        )
        raise


# Must match value_wo in slack_ssm_secrets.tf.
SLACK_SECRET_PLACEHOLDER = "REPLACE_ME"
SLACK_BOT_TOKEN_PARAMETER_ENV = "SLACK_BOT_TOKEN_SSM_PARAMETER_NAME"
SLACK_SIGNING_SECRET_PARAMETER_ENV = "SLACK_SIGNING_SECRET_SSM_PARAMETER_NAME"


def get_slack_secret(ssm_client: SSMClient, env_var_name: str, *, degrade_on_failure: bool) -> str:
    """Read the SecureString parameter named by env_var_name; the placeholder counts as unset.
    degrade_on_failure=True (revoker, attribute-syncer) logs and returns "" instead of raising."""
    try:
        return _read_slack_secret(ssm_client, env_var_name)
    except Exception as e:
        if not degrade_on_failure:
            raise
        logger.exception(f"Slack secret unavailable, continuing without Slack: {e}")
        return ""


def _read_slack_secret(ssm_client: SSMClient, env_var_name: str) -> str:
    parameter_name = os.environ.get(env_var_name)
    if not parameter_name:
        raise RuntimeError(f"Environment variable {env_var_name} is not set, so the Slack secret parameter name is unknown")
    try:
        value = ssm_client.get_parameter(Name=parameter_name, WithDecryption=True)["Parameter"]["Value"]
    except Exception as e:
        raise RuntimeError(f"Failed to read Slack secret parameter {parameter_name} from SSM: {e}") from e
    if value == SLACK_SECRET_PLACEHOLDER:
        raise RuntimeError(f"Slack secret parameter {parameter_name} still holds the placeholder; set the real value")
    return value


def parse_statement(_dict: dict) -> Statement:
    def to_set_if_list_or_str(v: list | str) -> frozenset[str]:
        if isinstance(v, list):
            return frozenset(v)
        return frozenset([v]) if isinstance(v, str) else v

    approvers = to_set_if_list_or_str(_dict.get("Approvers", set()))
    # An email in both lists counts as in Approvers, so it is still mentioned.
    approvers_normalized = {a.lower() for a in approvers}
    without_mention = to_set_if_list_or_str(_dict.get("ApproversWithoutMention", set()))
    approvers_without_mention = frozenset(a for a in without_mention if a.lower() not in approvers_normalized)
    return Statement.model_validate(
        {
            "permission_set": to_set_if_list_or_str(_dict["PermissionSet"]),
            "resource": to_set_if_list_or_str(_dict["Resource"]),
            "approvers": approvers | approvers_without_mention,
            "approvers_without_mention": approvers_without_mention,
            "resource_type": _dict.get("ResourceType"),
            "approval_is_not_required": _dict.get("ApprovalIsNotRequired"),
            "allow_self_approval": _dict.get("AllowSelfApproval"),
            "allowed_groups": to_set_if_list_or_str(_dict.get("AllowedGroups", set())),
            "allowed_users": to_set_if_list_or_str(_dict.get("AllowedUsers", set())),
        }
    )


def parse_group_statement(_dict: dict) -> GroupStatement:
    def to_set_if_list_or_str(v: list | str) -> frozenset[str]:
        if isinstance(v, list):
            return frozenset(v)
        return frozenset([v]) if isinstance(v, str) else v

    approvers = to_set_if_list_or_str(_dict.get("Approvers", set()))
    # An email in both lists counts as in Approvers, so it is still mentioned.
    approvers_normalized = {a.lower() for a in approvers}
    without_mention = to_set_if_list_or_str(_dict.get("ApproversWithoutMention", set()))
    approvers_without_mention = frozenset(a for a in without_mention if a.lower() not in approvers_normalized)
    return GroupStatement.model_validate(
        {
            "resource": to_set_if_list_or_str(_dict["Resource"]),
            "approvers": approvers | approvers_without_mention,
            "approvers_without_mention": approvers_without_mention,
            "approval_is_not_required": _dict.get("ApprovalIsNotRequired"),
            "allow_self_approval": _dict.get("AllowSelfApproval"),
            "allowed_groups": to_set_if_list_or_str(_dict.get("AllowedGroups", set())),
            "allowed_users": to_set_if_list_or_str(_dict.get("AllowedUsers", set())),
        }
    )


def get_groups_from_statements(statements: set[GroupStatement]) -> frozenset[str]:
    return frozenset(group for statement in statements for group in statement.resource)


class Config(BaseSettings):
    model_config = SettingsConfigDict(frozen=True)

    schedule_policy_arn: str
    revoker_function_arn: str
    revoker_function_name: str
    schedule_group_name: str

    post_update_to_slack: bool = False
    slack_channel_id: str

    approver_renotification_initial_wait_time: int
    approver_renotification_backoff_multiplier: int

    secondary_fallback_email_domains: list

    send_dm_if_user_not_in_channel: bool = True
    mention_approvers: bool = True

    sso_instance_arn: str

    # The account Elevator runs in. When it differs from the management account, Elevator runs in a
    # delegated administrator account and cannot grant access to the management account (organizations.py).
    deployment_account_id: str = ""
    # Shown when someone requests the management account from a delegated deployment. Only the requester sets it.
    management_account_request_hint: str = ""

    # Id of the REST API: the audience a CLI identity proof must name (cli_proof). "" means the CLI
    # route is disabled and main.py rejects every CLI event. Public, not a secret.
    cli_expected_api_id: str = ""

    # The requester and its alias: the revoker's nightly run deletes its old versions ("" disables
    # pruning), and the requester warms its own async invoke of the alias after a SnapStart restore.
    requester_function_name: str = ""
    requester_alias_name: str = ""

    # The requester's DynamoDB table (dynamodb.tf). The revoker reads only its click locks, for reminders.
    requester_table_name: str = ""
    # The requester's Lambda timeout (lambda_timeout), after which click_lock treats a claim as abandoned.
    # Python's Lambda context does not expose it. Unset errs long: Lambda's 900 s maximum.
    lambda_timeout: int = 900

    log_level: str = "INFO"
    statements: frozenset[Statement]
    group_statements: frozenset[GroupStatement]

    accounts: frozenset[str]
    permission_sets: frozenset[str]
    groups: frozenset[str]

    s3_bucket_for_audit_entry_name: str
    s3_bucket_prefix_for_partitions: str

    sso_elevator_scheduled_revocation_rule_name: str
    request_expiration_hours: int = 8

    max_permissions_duration_time: int
    permission_duration_list_override: list

    @field_validator("permission_duration_list_override")
    @classmethod
    def permission_duration_list_override_entries_must_be_hh_mm(cls, value: list) -> list:  # noqa: ANN101
        # main.py's _max_allowed_minutes parses every entry as
        # int(hours):int(minutes) on every single CLI request (it derives
        # the CLI's own duration ceiling from this same list) -- a
        # malformed entry ("8" with no colon, "1:00:00" with an extra one,
        # a non-numeric segment) raised ValueError there, reaching the
        # blanket exception handler as a 500 plus a Slack post for every
        # CLI request this deployment ever received, not just a
        # misconfigured one (found in a final pre-delivery review).
        # Validating the shape once, at config load, turns a bad Terraform
        # input into an immediate, loud failure instead of a landmine that
        # only detonates on live traffic.
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f"permission_duration_list_override entries must be strings, got {entry!r}")
            parts = entry.split(":")
            if len(parts) != 2 or not all(part.isdigit() for part in parts):  # noqa: PLR2004
                raise ValueError(f'permission_duration_list_override entries must look like "H:MM" (e.g. "01:30"), got {entry!r}')
        return value

    config_bucket_name: str = "sso-elevator-config"
    config_s3_key: str = ""
    cache_enabled: bool = True
    # Empty string, not None, when the operator hasn't set one -- same
    # "unset" sentinel this codebase already uses for cli_expected_api_id,
    # since Terraform can't pass a real null through a Lambda environment
    # variable. Lets the cache module use the operator's own KMS key for
    # the user/account/permission-set caches it writes into this same
    # bucket, instead of always hardcoding AES256 regardless of what
    # encryption this bucket's other object (approval-config.json) already
    # uses (#194 High #5, found by Andrey Devyatkin).
    config_bucket_kms_key_arn: str = ""

    @model_validator(mode="before")
    @classmethod
    def get_accounts_and_permission_sets(cls, values: dict) -> dict:  # noqa: ANN101
        import boto3

        config_s3_key = values.get("config_s3_key", "")

        # Load from S3 if config_s3_key is provided
        if config_s3_key:
            # Under SnapStart only the restore hook gets here: the snapshot's own Config reads no S3.
            s3_client = boto3.client("s3", config=FAST_FAIL_BOTO_CONFIG if is_snap_start_init() else None)
            config_bucket_name = values.get("config_bucket_name", "sso-elevator-config")
            config_data = load_approval_config_from_s3(s3_client, config_bucket_name, config_s3_key)
            statements_raw = config_data.get("statements")
            group_statements_raw = config_data.get("group_statements")
        else:
            # Fallback to environment variables
            statements_raw = values.get("statements")
            if statements_raw is not None and isinstance(statements_raw, str):
                statements_raw = json.loads(statements_raw)
            group_statements_raw = values.get("group_statements")
            if group_statements_raw is not None and isinstance(group_statements_raw, str):
                group_statements_raw = json.loads(group_statements_raw)

        # Parse statements
        if statements_raw is not None:
            statements = {parse_statement(st) for st in statements_raw}  # type: ignore # noqa: PGH003
        else:
            statements = set()

        # Parse group_statements
        if group_statements_raw is not None:
            group_statements = {parse_group_statement(st) for st in group_statements_raw}  # type: ignore # noqa: PGH003
        else:
            group_statements = set()

        if not group_statements and not statements:
            logger.warning("No statements and group statements found")
        groups = get_groups_from_statements(group_statements)
        permission_sets = set()
        accounts = set()
        s3_bucket_prefix_for_partitions = values.get("s3_bucket_prefix_for_partitions", "").rstrip("/")
        for statement in statements:
            permission_sets.update(statement.permission_set)
            if statement.resource_type == "Account":
                accounts.update(statement.resource)
        return values | {
            "accounts": accounts,
            "permission_sets": permission_sets,
            "statements": frozenset(statements),
            "group_statements": frozenset(group_statements),
            "groups": groups,
            "s3_bucket_prefix_for_partitions": s3_bucket_prefix_for_partitions,
        }


_config: Optional[Config] = None


def get_config() -> Config:
    global _config  # noqa: PLW0603
    if _config is None:
        # A snapshot must not capture approval rules: start with none, refresh_config loads them after restore.
        snapshot = {"config_s3_key": "", "statements": [], "group_statements": []} if is_snap_start_init() else {}
        _config = Config(**snapshot)  # type: ignore # noqa: PGH003
    return _config


def refresh_config() -> Config:
    """Reload config into the shared object in place, since modules bind `cfg = get_config()` at import."""
    fresh = Config()  # type: ignore # noqa: PGH003
    shared = get_config()
    shared.__dict__.update(fresh.__dict__)  # Config is frozen; in-place update is the point here.
    return shared
