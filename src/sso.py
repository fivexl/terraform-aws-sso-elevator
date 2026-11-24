from __future__ import annotations

import datetime
from datetime import timezone
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, Generator, Optional, TypeAlias, TypeVar

import botocore.exceptions

import cache as cache_module
import config
import entities
import errors
import organizations

if TYPE_CHECKING:
    from mypy_boto3_identitystore import IdentityStoreClient
    from mypy_boto3_organizations import OrganizationsClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_sso_admin import SSOAdminClient, type_defs

    from entities.aws import PermissionSet

# ruff: noqa: PGH003
T = TypeVar("T")

logger = config.get_logger(service="sso")


@dataclass
class AccountAssignmentStatus:
    status: str
    request_id: str
    failure_reason: Optional[str]
    target_id: str
    target_type: str
    permission_set_arn: str
    principal_type: str
    principal_id: str
    created_date: Optional[str]

    @staticmethod
    def from_type_def(d: type_defs.AccountAssignmentOperationStatusTypeDef) -> AccountAssignmentStatus:
        return AccountAssignmentStatus(
            status=d["Status"],  # type: ignore
            request_id=d["RequestId"],  # type: ignore
            failure_reason=d.get("FailureReason"),  # type: ignore
            target_id=d["TargetId"],  # type: ignore
            target_type=d["TargetType"],  # type: ignore
            permission_set_arn=d["PermissionSetArn"],  # type: ignore
            principal_type=d["PrincipalType"],  # type: ignore
            principal_id=d["PrincipalId"],  # type: ignore
            created_date=d.get("CreatedDate"),  # type: ignore
        )

    @staticmethod
    def is_in_progress(status: AccountAssignmentStatus) -> bool:
        return status.status == "IN_PROGRESS"

    @staticmethod
    def is_ready(status: AccountAssignmentStatus) -> bool:
        return status.status == "SUCCEEDED"

    @staticmethod
    def is_failed(status: AccountAssignmentStatus) -> bool:
        return status.status == "FAILED"


@dataclass
class UserAccountAssignment:
    instance_arn: str
    account_id: str
    permission_set_arn: str
    user_principal_id: str

    def as_dict(self: UserAccountAssignment) -> dict:
        return {
            "InstanceArn": self.instance_arn,
            "TargetId": self.account_id,
            "PermissionSetArn": self.permission_set_arn,
            "PrincipalId": self.user_principal_id,
            "TargetType": "AWS_ACCOUNT",
            "PrincipalType": "USER",
        }


@dataclass
class GroupAssignment:
    group_name: str
    group_id: str
    user_principal_id: str
    identity_store_id: str


Access: TypeAlias = "UserAccountAssignment | GroupAssignment | AccountAssignment"


def access_key(a: Access) -> tuple:
    """Equal for the same access: group + user, or account + permission set + user."""
    if isinstance(a, GroupAssignment):
        return ("group", a.group_id, a.user_principal_id)
    user = a.principal_id if isinstance(a, AccountAssignment) else a.user_principal_id
    return ("account", a.account_id, a.permission_set_arn, user)


# A monotonic time; lambda_handler sets it per invocation. Until then nothing waits, so a path
# that never set it reports "still in progress" instead of hanging until the Lambda timeout.
_deadline = 0.0
DEADLINE_MARGIN_SECONDS = 60


def start_deadline(context: Any, budget_seconds: float | None = None) -> None:  # noqa: ANN401
    """Waits for Identity Center end DEADLINE_MARGIN_SECONDS before the Lambda timeout, or budget_seconds
    from now if that is sooner. Without a context (tests, scripts) nothing waits."""
    global _deadline  # noqa: PLW0603
    remaining = float(context.get_remaining_time_in_millis()) / 1000 if context else DEADLINE_MARGIN_SECONDS
    seconds = remaining - DEADLINE_MARGIN_SECONDS
    if budget_seconds is not None:
        seconds = min(seconds, budget_seconds)
    _deadline = time.monotonic() + seconds


def seconds_left() -> float:
    return max(_deadline - time.monotonic(), 0.0)


class GrantRejected(Exception):
    """Identity Center refused the grant, so nothing was granted."""


def is_refusal(error: Exception) -> bool:
    """True when a create call's error proves the request was refused: a 4xx other than ConflictException.
    A timeout, a 5xx or a conflict leaves the outcome unknown, since the create may have gone through."""
    if not isinstance(error, botocore.exceptions.ClientError):
        return False
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    return error.response.get("Error", {}).get("Code") != "ConflictException" and 400 <= status < 500  # noqa: PLR2004


def create_account_assignment(client: SSOAdminClient, assignment: UserAccountAssignment) -> AccountAssignmentStatus:
    response = client.create_account_assignment(**assignment.as_dict())
    return AccountAssignmentStatus.from_type_def(response["AccountAssignmentCreationStatus"])


def delete_account_assignment(client: SSOAdminClient, assignment: UserAccountAssignment) -> AccountAssignmentStatus:
    response = client.delete_account_assignment(**assignment.as_dict())
    return AccountAssignmentStatus.from_type_def(response["AccountAssignmentDeletionStatus"])


def describe_account_assignment_creation_status(
    client: SSOAdminClient, assignment: UserAccountAssignment, request_id: str
) -> AccountAssignmentStatus:
    response = client.describe_account_assignment_creation_status(
        InstanceArn=assignment.instance_arn,
        AccountAssignmentCreationRequestId=request_id,
    )
    return AccountAssignmentStatus.from_type_def(response["AccountAssignmentCreationStatus"])


def describe_account_assignment_deletion_status(
    client: SSOAdminClient, assignment: UserAccountAssignment, request_id: str
) -> AccountAssignmentStatus:
    response = client.describe_account_assignment_deletion_status(
        InstanceArn=assignment.instance_arn,
        AccountAssignmentDeletionRequestId=request_id,
    )
    return AccountAssignmentStatus.from_type_def(response["AccountAssignmentDeletionStatus"])


def retry_while(
    fn: Callable[[], T],
    condition: Callable[[T], bool],
    *,
    timeout_seconds: float,
    retry_period_seconds: int = 1,
) -> T:
    start = datetime.datetime.now(timezone.utc)
    while True:
        response = fn()
        if datetime.datetime.now(timezone.utc) - start >= datetime.timedelta(seconds=timeout_seconds):
            return response
        if not condition(response):
            return response
        time.sleep(retry_period_seconds)


def grant_account_assignment(
    create_client: SSOAdminClient, client: SSOAdminClient, assignment: UserAccountAssignment
) -> AccountAssignmentStatus:
    """Creates the assignment and waits until seconds_left() runs out. Returns SUCCEEDED or, at the deadline,
    IN_PROGRESS. Raises GrantRejected for a refusal or FAILED; any other error leaves the outcome unknown."""
    try:
        result = create_account_assignment(create_client, assignment)
    except botocore.exceptions.ClientError as e:
        if is_refusal(e):
            raise GrantRejected(str(e)) from e
        raise
    # No time left (the CLI's budget is spent): one more describe call would only delay the answer.
    if AccountAssignmentStatus.is_in_progress(result) and seconds_left() > 0:
        request_id = result.request_id
        result = retry_while(
            lambda: describe_account_assignment_creation_status(client, assignment, request_id),
            condition=AccountAssignmentStatus.is_in_progress,
            timeout_seconds=seconds_left(),
        )
    if AccountAssignmentStatus.is_failed(result):
        # logger.error: the failure is a status, not an exception with a traceback to attach.
        logger.error("Account assignment creation failed", extra={"status": result})
        raise GrantRejected(f"Identity Center failed to create the account assignment: {result.failure_reason}")
    logger.info("Account assignment creation finished", extra={"status": result.status})
    return result


def delete_account_assignment_and_wait_for_result(client: SSOAdminClient, assignment: UserAccountAssignment) -> AccountAssignmentStatus:
    """Raises unless the deletion finished by seconds_left(), so the revoker's async retries run it again."""
    result = delete_account_assignment(client, assignment)
    # Logged before any wait can raise: a retry that finds the access gone can be traced to this deletion.
    logger.info("Account assignment deletion requested", extra={"request_id": result.request_id})
    if AccountAssignmentStatus.is_in_progress(result):
        request_id = result.request_id
        result = retry_while(
            lambda: describe_account_assignment_deletion_status(client, assignment, request_id),
            condition=AccountAssignmentStatus.is_in_progress,
            timeout_seconds=seconds_left(),
        )
    if not AccountAssignmentStatus.is_ready(result):
        e = errors.AccountAssignmentError(f"Account assignment deletion did not finish: {result.status} {result.failure_reason or ''}")
        # logger.error: e is built here, with no active exception to attach a traceback from.
        logger.error(f"Failed to delete account assignment: {e}", extra={"status": result})
        raise e
    logger.info("Account assignment deletion finished successfully.")
    return result


def account_assignment_exists(client: SSOAdminClient, assignment: UserAccountAssignment) -> bool:
    found = list_user_account_assignments(client, assignment.instance_arn, [assignment.account_id], [assignment.permission_set_arn])
    return any(access_key(a) == access_key(assignment) for a in found)


def account_assignment_creation_in_flight(client: SSOAdminClient, assignment: UserAccountAssignment) -> bool:
    """Whether Identity Center is still creating this assignment, e.g. for a grant that hit its deadline.
    Reads fields with .get(): an operation missing one cannot be this assignment's."""
    wanted = ("IN_PROGRESS", assignment.account_id, assignment.permission_set_arn, assignment.user_principal_id)
    paginator = client.get_paginator("list_account_assignment_creation_status")
    for page in paginator.paginate(InstanceArn=assignment.instance_arn, Filter={"Status": "IN_PROGRESS"}):
        for operation in page.get("AccountAssignmentsCreationStatus", []):
            if not (request_id := operation.get("RequestId")):
                continue
            status = client.describe_account_assignment_creation_status(
                InstanceArn=assignment.instance_arn, AccountAssignmentCreationRequestId=request_id
            ).get("AccountAssignmentCreationStatus", {})
            if (status.get("Status"), status.get("TargetId"), status.get("PermissionSetArn"), status.get("PrincipalId")) == wanted:
                return True
    return False


@dataclass
class IAMIdentityCenterInstance:
    """IAM Identity Center Instance

    Attributes:
        arn (str): ARN of the IAM Identity Center Instance
        identity_store_id (str): ID of the Identity Store
    """

    arn: str
    identity_store_id: str

    @staticmethod
    def from_instance_metadata_type_def(td: type_defs.InstanceMetadataTypeDef) -> "IAMIdentityCenterInstance":
        return IAMIdentityCenterInstance(
            arn=td["InstanceArn"],  # type: ignore
            identity_store_id=td["IdentityStoreId"],  # type: ignore
        )


def list_sso_instances(client: SSOAdminClient) -> list[IAMIdentityCenterInstance]:
    """List all IAM Identity Center Instances

    Returns:
        list[IAMIdentityCenterInstance]: List of IAM Identity Center Instances
    """
    instances: list[IAMIdentityCenterInstance] = []
    paginator = client.get_paginator("list_instances")
    for page in paginator.paginate():
        instances.extend(IAMIdentityCenterInstance.from_instance_metadata_type_def(instance) for instance in page["Instances"])
    return instances


def describe_sso_instance(client: SSOAdminClient, instance_arn: str) -> IAMIdentityCenterInstance:
    """Describe IAM Identity Center Instance

    Args:
        instance_arn (str): ARN of the IAM Identity Center Instance

    Returns:
        IAMIdentityCenterInstance: IAM Identity Center Instance
    """
    sso_instances = list_sso_instances(client)
    return next(instance for instance in sso_instances if instance.arn == instance_arn)


@dataclass
class AccountAssignment:
    account_id: str
    permission_set_arn: str
    principal_id: str
    principal_type: str

    @staticmethod
    def from_type_def(td: type_defs.AccountAssignmentTypeDef) -> AccountAssignment:
        return AccountAssignment(
            account_id=td["AccountId"],  # type: ignore
            permission_set_arn=td["PermissionSetArn"],  # type: ignore
            principal_id=td["PrincipalId"],  # type: ignore
            principal_type=td["PrincipalType"],  # type: ignore
        )


def list_user_account_assignments(
    client: SSOAdminClient,
    instance_arn: str,
    account_ids: list[str],
    permission_set_arns: list[str],
) -> list["AccountAssignment"]:
    paginator = client.get_paginator("list_account_assignments")
    account_assignments: list[AccountAssignment] = []

    for account_id in account_ids:
        for permission_set_arn in permission_set_arns:
            for page in paginator.paginate(
                InstanceArn=instance_arn,
                AccountId=account_id,
                PermissionSetArn=permission_set_arn,
            ):
                for account_assignment in page["AccountAssignments"]:
                    aa = AccountAssignment.from_type_def(account_assignment)
                    if aa.principal_type == "USER":
                        account_assignments.append(aa)
    return account_assignments


def is_transient_aws_error(error: Exception) -> bool:
    """True for a botocore error that says nothing about whether the request was valid:
    throttling, a 5xx, or a connectivity failure. These codes mean "try again" in every service."""
    if isinstance(error, botocore.exceptions.ClientError):
        code = error.response.get("Error", {}).get("Code", "")
        if code in {"Throttling", "ThrottlingException", "RequestLimitExceeded", "ServiceUnavailable", "InternalError", "InternalFailure"}:
            return True
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        return status >= 500  # noqa: PLR2004
    return isinstance(error, botocore.exceptions.BotoCoreError)


def parse_permission_set(td: type_defs.DescribePermissionSetResponseTypeDef) -> entities.aws.PermissionSet:
    ps = td.get("PermissionSet", {})
    return entities.aws.PermissionSet.model_validate(
        {
            "name": ps.get("Name"),
            "arn": ps.get("PermissionSetArn"),
            "description": ps.get("Description"),
        }
    )


def describe_permission_set(client: SSOAdminClient, sso_instance_arn: str, permission_set_arn: str) -> entities.aws.PermissionSet:
    td = client.describe_permission_set(InstanceArn=sso_instance_arn, PermissionSetArn=permission_set_arn)
    return parse_permission_set(td)


def get_permission_set_by_name(client: SSOAdminClient, sso_instance_arn: str, permission_set_name: str) -> entities.aws.PermissionSet:
    if ps := next(
        (permission_set for permission_set in list_permission_sets(client, sso_instance_arn) if permission_set.name == permission_set_name),
        None,
    ):
        return ps
    raise errors.NotFound(f"Permission set with name {permission_set_name} not found")


def list_permission_sets_arns(client: SSOAdminClient, sso_instance_arn: str) -> Generator[str, None, None]:
    paginator = client.get_paginator("list_permission_sets")
    for page in paginator.paginate(InstanceArn=sso_instance_arn):
        yield from page["PermissionSets"]


def list_permission_sets(client: SSOAdminClient, sso_instance_arn: str) -> Generator[entities.aws.PermissionSet, None, None]:
    for permission_set_arn in list_permission_sets_arns(client, sso_instance_arn):
        yield describe_permission_set(client, sso_instance_arn, permission_set_arn)


def list_permission_sets_with_cache(
    sso_client: SSOAdminClient,
    s3_client: S3Client,
    sso_instance_arn: str,
    cfg: config.Config,
) -> list[entities.aws.PermissionSet]:
    """List all permission sets with cache resilience.

    This function calls both the SSO Admin API and S3 cache in parallel.
    If the API call succeeds, it compares with cached data and updates if different.
    If the API call fails, it falls back to cached data.

    Args:
        sso_client: SSO Admin client
        s3_client: S3 client for cache
        sso_instance_arn: SSO instance ARN
        cfg: Application configuration

    Returns:
        List of all permission sets
    """
    cache_config = cache_module.CacheConfig.from_config(cfg)

    return cache_module.with_cache_resilience(
        cache_getter=lambda: cache_module.get_cached_permission_sets(s3_client, cache_config, sso_instance_arn),
        api_getter=lambda: list(list_permission_sets(sso_client, sso_instance_arn)),
        cache_setter=lambda permission_sets: cache_module.set_cached_permission_sets(
            s3_client, cache_config, sso_instance_arn, permission_sets
        ),
        resource_name="permission_sets",
    )


def list_users(client: IdentityStoreClient, identity_store_id: str) -> dict:
    paginator = client.get_paginator("list_users")
    r = {"Users": []}
    for page in paginator.paginate(IdentityStoreId=identity_store_id):
        r["Users"].extend(page["Users"])
    return r


def list_users_with_cache(
    client: IdentityStoreClient,
    identity_store_id: str,
    s3_client: S3Client,
    cfg: config.Config,
) -> dict:
    """List all Identity Store users with cache resilience, same contract as
    list_permission_sets_with_cache above. Cached because list_users is a full
    paginated scan, the call on the CLI path most likely to throttle (#193 item 2).

    Args:
        client: Identity Store client
        identity_store_id: Identity Store ID
        s3_client: S3 client for cache
        cfg: Application configuration

    Returns:
        {"Users": [...]} like list_users, but each user holds only UserId,
        UserName and Emails, sorted by UserId: the projection keeps the cache
        JSON-serializable and stable. A caller needing another field adds it here.
    """
    cache_config = cache_module.CacheConfig.from_config(cfg)

    def api_getter() -> list[dict]:
        users = [{k: u[k] for k in ("UserId", "UserName", "Emails") if k in u} for u in list_users(client, identity_store_id)["Users"]]
        return sorted(users, key=lambda u: u.get("UserId", ""))

    users = cache_module.with_cache_resilience(
        cache_getter=lambda: cache_module.get_cached_users(s3_client, cache_config, identity_store_id),
        api_getter=api_getter,
        cache_setter=lambda users: cache_module.set_cached_users(s3_client, cache_config, identity_store_id, users),
        resource_name="users",
    )
    return {"Users": users}


def find_email_by_username(list_of_users: dict, username: str) -> tuple[str, str] | None:
    """Look up a user's real, registered email (and their UserId) by their exact
    IAM Identity Center username (the UserName attribute — what IAM Identity
    Center actually sets an SSO session's RoleSessionName to, which is not
    always an email address itself: it can be an AD sAMAccountName, or a long
    email truncated to RoleSessionName's 64-character limit). Returns None if
    no user has that exact username — this does not attempt a prefix or fuzzy
    match on a possibly-truncated username, since that could resolve to the
    wrong person.

    The UserId is returned alongside the email (not just the email alone, as
    this originally did) so a caller that already trusts *this specific
    lookup* -- e.g. cli_auth.extract_identity, which matched it by an
    IAM-authenticated session's own session name -- can carry that UserId
    forward as the identity it verified, rather than re-deriving a UserId
    later via an independent, unauthenticated-by-comparison email lookup
    that could in principle resolve to someone else.

    Takes an already-fetched list_users() result rather than fetching its own,
    mirroring find_user_principal_id_by_email_strict's shape below — list_users does a
    full paginated scan of the identity store, so a caller making more than one
    lookup against it in the same request (e.g. this plus
    get_user_principal_id_by_email for group-statement resolution) should fetch
    once and reuse it instead of each lookup re-fetching independently.

    Was an open, unconfirmed caveat (#194 B9): a possible Identity Center
    truncation/character-substitution collision on RoleSessionName's
    64-char limit could in principle collide two different real usernames
    onto the same generated session name, and this function had no way to
    detect that -- it just returned whichever matching user happened to
    appear first in list_of_users, possibly not the actual caller. Rendered
    moot rather than confirmed or disproven: mirrors
    find_user_principal_id_by_email_strict's own collect-and-refuse shape
    below -- if more than one user's UserName matches (collision or not),
    this raises instead of guessing, the same way that function already
    does for a duplicate email. Whether the underlying AWS collision
    question is real no longer matters, since either way this function no
    longer picks one silently."""
    matching_users = [user for user in list_of_users["Users"] if user.get("UserName", "") == username]
    if len(matching_users) > 1:
        matching_user_ids = sorted(user.get("UserId", "") for user in matching_users)
        logger.error(
            "Multiple SSO users share this username -- refusing to pick one",
            extra={"username": username, "candidate_user_ids": matching_user_ids},
        )
        raise errors.AmbiguousSSOUser(f"Multiple SSO users share the username {username!r}; refusing to pick one")
    if not matching_users:
        return None
    user = matching_users[0]
    emails = user.get("Emails", [])
    primary = next((e["Value"] for e in emails if e.get("Primary")), None)
    email = primary if primary else (emails[0]["Value"] if emails else None)
    return (email, user["UserId"]) if email else None


def find_user_principal_id_by_email_strict(email: str, list_of_users: dict) -> str | None:
    # Matched case-insensitively (AWS SSO email lookups aren't
    # case-sensitive), so two different identity store users whose emails
    # differ only by case are a real possibility, not just a theoretical
    # one -- e.g. a directory sync writing an alternate email in a
    # different case than another user's primary. Picking whichever one
    # happens to come first in list_users' pagination order would grant
    # access based on iteration order rather than identity, so collect
    # every match and refuse to guess if there's more than one.
    matching_user_ids = {
        user["UserId"]
        for user in list_of_users["Users"]
        for user_email in user.get("Emails", [])
        if user_email.get("Value", "").lower() == email.lower()
    }
    if len(matching_user_ids) > 1:
        logger.error(
            "Multiple SSO users share this email case-insensitively -- refusing to pick one",
            extra={"email": email, "candidate_user_ids": sorted(matching_user_ids)},
        )
        # Raising here (rather than returning None, as the "not found"
        # case below does) is deliberate: get_user_principal_id_by_email
        # treats a None return as "try the next secondary fallback
        # domain", which for a collision would mean resolving to a
        # third, unrelated user's email instead of stopping at the
        # ambiguity -- vars.tf already calls that fallback "STRONGLY
        # DISCOURAGED", so an ambiguous primary-email lookup must
        # terminate the whole lookup, not hand it to the fallback.
        #
        # AmbiguousSSOUser, not SSOUserNotFound: this is a genuinely
        # different situation ("more than one user has this email", not
        # "nobody does"), and errors.py's error_handler gives each its
        # own, accurate user-facing message -- SSOUserNotFound's
        # "your AWS SSO email differs from your Slack email" told a user
        # hitting a collision the opposite of what actually happened
        # (they *are* in SSO, twice).
        #
        # Not wrapped in a try/except that catches this same exception just
        # to re-log and re-raise it (#194 AGENTS.md convention pass): that
        # pattern used to sit here, logging this identical event a second
        # time under a generic, wrong message ("Error while getting user
        # principal id by email" -- the name of a different function
        # entirely) and losing the original traceback via `raise e` instead
        # of a bare `raise`, for no benefit over just letting this
        # logger.error call above be the one and only record of it.
        raise errors.AmbiguousSSOUser(f"Multiple SSO users share the email {email!r} case-insensitively; refusing to pick one")
    if matching_user_ids:
        user_id = next(iter(matching_user_ids))
        logger.info("Found SSO user", extra={"user_id": user_id})
        return user_id
    logger.info("User not found", extra={"email": email})
    return None


def get_user_principal_id_by_email(
    identity_store_client: IdentityStoreClient,
    identity_store_id: str,
    email: str,
    cfg: config.Config,
) -> tuple[str, bool]:
    # sourcery skip: extract-method, use-named-expression
    """
    Attempts to fetch the UserId (Principal ID) from an identity store, using the primary
    email first. If not found and one or more secondary domains are provided, tries each
    secondary domain in turn.
    """
    secondary_fallback_email_domains = cfg.secondary_fallback_email_domains or []
    list_of_users = list_users(identity_store_client, identity_store_id)

    # Not wrapped in a try/except Exception that just re-logs and re-raises
    # (#194 AGENTS.md convention pass): every raise below already has its
    # own, specific logging right next to it -- SSOUserNotFound's warning
    # here, AmbiguousSSOUser's error inside find_user_principal_id_by_email_strict
    # -- so a blanket handler here only double-logged those two under one
    # generic message, and added nothing for any other exception (e.g. a
    # real AWS ClientError from list_users above), which propagates to
    # this function's own callers and is logged there instead.
    logger.debug("Attempting to find user by primary email", extra={"email": email})
    if user_id := find_user_principal_id_by_email_strict(email, list_of_users):
        return user_id, False

    logger.debug(
        "User not found with primary email, trying secondary domains",
        extra={"primary_email": email, "secondary_fallback_email_domains": secondary_fallback_email_domains},
    )
    first_part, _ = email.split("@", 1)
    for domain in secondary_fallback_email_domains:
        secondary_domain_email = first_part + domain

        if user_id := find_user_principal_id_by_email_strict(secondary_domain_email, list_of_users):
            logger.info("Found user using secondary domain", extra={"candidate_email": secondary_domain_email, "original_email": email})
            logger.debug("User found", extra={"user_id": user_id})
            return user_id, True

    logger.warning(
        "User was not found in SSO",
        extra={"original_email": email, "secondary_fallback_email_domains": secondary_fallback_email_domains},
    )

    raise errors.SSOUserNotFound(
        f"User with email {email} not found in SSO, secondary_fallback_email_domains: {secondary_fallback_email_domains}"
    )


def get_user_emails(client: IdentityStoreClient, identity_store_id: str, user_id: str) -> list[str]:
    user = client.describe_user(
        IdentityStoreId=identity_store_id,
        UserId=user_id,
    )
    return [email["Value"] for email in user["Emails"] if "Value" in email]


def get_permission_sets_from_config(client: SSOAdminClient, cfg: config.Config) -> list[PermissionSet]:
    if "*" in cfg.permission_sets:
        permission_sets = list(list_permission_sets(client, cfg.sso_instance_arn))
    else:
        permission_sets = [ps for ps in list_permission_sets(client, cfg.sso_instance_arn) if ps.name in cfg.permission_sets]
    return permission_sets


def get_permission_sets_from_config_with_cache(
    sso_client: SSOAdminClient,
    s3_client: S3Client,
    cfg: config.Config,
) -> list[PermissionSet]:
    """Get permission sets from config with cache resilience.

    This function calls both the SSO Admin API and S3 cache in parallel.
    If the API call succeeds, it compares with cached data and updates if different.
    If the API call fails, it falls back to cached data.

    Args:
        sso_client: SSO Admin client
        s3_client: S3 client for cache
        cfg: Application configuration

    Returns:
        List of permission sets based on config
    """
    all_permission_sets = list_permission_sets_with_cache(sso_client, s3_client, cfg.sso_instance_arn, cfg)

    if "*" in cfg.permission_sets:
        return all_permission_sets
    else:
        return [ps for ps in all_permission_sets if ps.name in cfg.permission_sets]


def get_account_assignment_information(
    sso_client: SSOAdminClient, cfg: config.Config, org_client: OrganizationsClient
) -> list[AccountAssignment]:
    accounts = organizations.get_accounts_from_config(org_client, cfg)
    permission_sets = get_permission_sets_from_config(sso_client, cfg)
    return list_user_account_assignments(
        sso_client,
        cfg.sso_instance_arn,
        [a.id for a in accounts],
        [ps.arn for ps in permission_sets],
    )


def get_account_assignment_information_with_cache(
    sso_client: SSOAdminClient,
    cfg: config.Config,
    org_client: OrganizationsClient,
    s3_client: S3Client,
) -> list[AccountAssignment]:
    """Get account assignment information with cache fallback.

    Args:
        sso_client: SSO Admin client
        cfg: Application configuration
        org_client: Organizations client
        s3_client: S3 client for cache

    Returns:
        List of account assignments
    """
    accounts = organizations.get_accounts_from_config_with_cache(org_client, s3_client, cfg)
    permission_sets = get_permission_sets_from_config_with_cache(sso_client, s3_client, cfg)
    return list_user_account_assignments(
        sso_client,
        cfg.sso_instance_arn,
        [a.id for a in accounts],
        [ps.arn for ps in permission_sets],
    )


# -----------------Group Assignments-----------------#


def get_groups_from_config(
    identity_store_id: str, identity_store_client: IdentityStoreClient, cfg: config.Config
) -> list[entities.aws.SSOGroup]:
    logger.info("Getting groups from config")
    try:
        groups = []
        for page in identity_store_client.get_paginator("list_groups").paginate(IdentityStoreId=identity_store_id):
            groups.extend(
                entities.aws.SSOGroup(
                    id=group.get("GroupId"),
                    identity_store_id=group.get("IdentityStoreId"),
                    name=group.get("DisplayName"),  # type: ignore # noqa: PGH003
                    description=group.get("Description"),
                )
                for group in page["Groups"]
                if group.get("DisplayName") and group.get("GroupId") in cfg.groups
            )
        groups = sorted(groups, key=lambda g: g.name)
        logger.debug("Groups", extra={"groups": groups})
        return groups
    except Exception as e:
        # logger.exception, not logger.error(..., extra={"error": e}) --
        # AGENTS.md requires the exception object actually be logged, not
        # just its str() in an extra field, and a bare `raise` here (not
        # `raise e`) preserves the original traceback instead of resetting
        # it to point at this except block (#194 AGENTS.md convention pass).
        logger.exception(f"Error while getting groups from config: {e}")
        raise


def get_group_membership_id(client: IdentityStoreClient, identity_store_id: str, group_id: str, user_id: str) -> str | None:
    try:
        response = client.get_group_membership_id(IdentityStoreId=identity_store_id, GroupId=group_id, MemberId={"UserId": user_id})
    except botocore.exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return None
        raise
    return response["MembershipId"]


def grant_group_membership(create_client: IdentityStoreClient, client: IdentityStoreClient, assignment: GroupAssignment) -> str:
    """Same contract as grant_account_assignment, but a membership is live once created. A user already
    in the group, found by the pre-check or by the create call's uniqueness conflict, counts as granted.
    Returns the membership id, or "NA" when a concurrent create added it."""
    try:
        membership_id = get_group_membership_id(client, assignment.identity_store_id, assignment.group_id, assignment.user_principal_id)
    except Exception as e:
        raise GrantRejected(f"Could not check group membership before adding the user: {e}") from e
    if membership_id:
        logger.info("User is already in the group", extra={"assignment": assignment, "membership_id": membership_id})
        return membership_id
    try:
        response = create_client.create_group_membership(
            IdentityStoreId=assignment.identity_store_id, GroupId=assignment.group_id, MemberId={"UserId": assignment.user_principal_id}
        )
    except botocore.exceptions.ClientError as e:
        conflict = e.response.get("Error", {}).get("Code") == "ConflictException"
        if conflict and e.response.get("Reason") == "UNIQUENESS_CONSTRAINT_VIOLATION":
            logger.info("User was added to the group concurrently", extra={"assignment": assignment})
            return "NA"
        if is_refusal(e):
            raise GrantRejected(str(e)) from e
        raise
    logger.info("User added to the group", extra={"assignment": assignment})
    return response["MembershipId"]


def remove_user_from_group(identity_store_id: str, membership_id: str, identity_store_client: IdentityStoreClient) -> Dict[str, Any]:
    response = identity_store_client.delete_group_membership(IdentityStoreId=identity_store_id, MembershipId=membership_id)
    logger.info("User removed from the group", extra={"membership_id": membership_id})
    logger.debug("User removed from the group", extra={"response": response})
    return response


def list_group_memberships(
    identity_store_id: str, group_id: str, identity_store_client: IdentityStoreClient
) -> list[entities.aws.GroupMembership]:
    logger.info("Listing group memberships")
    paginator = identity_store_client.get_paginator("list_group_memberships")
    group_memberships = []
    for page in paginator.paginate(IdentityStoreId=identity_store_id, GroupId=group_id):
        memberships = page["GroupMemberships"]
        group_memberships.extend(
            entities.aws.GroupMembership(
                user_principal_id=membership["MemberId"]["UserId"],  # type: ignore # noqa: PGH003
                group_id=membership["GroupId"],  # type: ignore # noqa: PGH003
                identity_store_id=membership["IdentityStoreId"],  # type: ignore # noqa: PGH003
            )
            for membership in memberships
        )
    logger.debug("Group memberships", extra={"group_memberships": group_memberships})
    return group_memberships


def list_groups_for_user(identity_store_id: str, sso_user_id: str, identity_store_client: IdentityStoreClient) -> frozenset[str]:
    """Return the set of SSO group IDs the given user is a member of."""
    paginator = identity_store_client.get_paginator("list_group_memberships_for_member")
    group_ids: set[str] = set()
    for page in paginator.paginate(IdentityStoreId=identity_store_id, MemberId={"UserId": sso_user_id}):
        for membership in page["GroupMemberships"]:
            if group_id := membership.get("GroupId"):
                group_ids.add(group_id)
    logger.debug("Groups for user", extra={"sso_user_id": sso_user_id, "group_ids": group_ids})
    return frozenset(group_ids)


def describe_group(identity_store_id: str, group_id: str, identity_store_client: IdentityStoreClient) -> entities.aws.SSOGroup:
    group = identity_store_client.describe_group(IdentityStoreId=identity_store_id, GroupId=group_id)
    logger.info("Group described", extra={"group": group})
    return entities.aws.SSOGroup(
        id=group.get("GroupId"),
        identity_store_id=group.get("IdentityStoreId"),
        name=group.get("DisplayName"),  # type: ignore # noqa: PGH003
        description=group.get("Description"),
    )


def get_group_assignments(identity_store_id: str, identity_store_client: IdentityStoreClient, cfg: config.Config) -> list[GroupAssignment]:
    logger.info("Getting group assignments")
    groups = get_groups_from_config(identity_store_id, identity_store_client, cfg)
    group_assignments = []
    for group in groups:
        group_memberships = list_group_memberships(identity_store_id, group.id, identity_store_client)
        group_assignments.extend(
            GroupAssignment(
                group_name=group.name,
                group_id=group.id,
                user_principal_id=membership.user_principal_id,
                identity_store_id=membership.identity_store_id,
            )
            for membership in group_memberships
        )
    logger.debug("Group assignments", extra={"group_assignments": group_assignments})
    return group_assignments
