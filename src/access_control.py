import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, FrozenSet, Literal, Optional

import boto3

import config
import entities
import s3
import schedule
import sso
from entities import BaseModel
from events import GroupRevokeEvent, RevokeEvent
from statement import GroupStatement, Statement, get_affected_group_statements, get_affected_statements, requester_allowed

logger = config.get_logger("access_control")
cfg = config.get_config()

session = boto3._get_default_session()
org_client = session.client("organizations")
schedule_client = session.client("scheduler", config=config.SCHEDULER_BOTO_CONFIG)
schedule_create_client = session.client("scheduler", config=config.SCHEDULER_CREATE_BOTO_CONFIG)

# Identity Center clients per invocation route: sso-admin, identitystore, and their create-call twins.
SLACK_ROUTE_CLIENTS = (
    session.client("sso-admin", config=config.IDENTITY_CENTER_BOTO_CONFIG),
    session.client("identitystore", config=config.IDENTITY_CENTER_BOTO_CONFIG),
    session.client("sso-admin", config=config.IDENTITY_CENTER_CREATE_BOTO_CONFIG),
    session.client("identitystore", config=config.IDENTITY_CENTER_CREATE_BOTO_CONFIG),
)
_cli_sso = session.client("sso-admin", config=config.CLI_IDENTITY_CENTER_BOTO_CONFIG)
_cli_identitystore = session.client("identitystore", config=config.CLI_IDENTITY_CENTER_BOTO_CONFIG)
CLI_ROUTE_CLIENTS = (_cli_sso, _cli_identitystore, _cli_sso, _cli_identitystore)
sso_client, identitystore_client, sso_create_client, identitystore_create_client = SLACK_ROUTE_CLIENTS


def use_route_clients(cli: bool) -> None:
    """lambda_handler calls this per invocation, since a warm container serves both routes."""
    global sso_client, identitystore_client, sso_create_client, identitystore_create_client  # noqa: PLW0603
    sso_client, identitystore_client, sso_create_client, identitystore_create_client = CLI_ROUTE_CLIENTS if cli else SLACK_ROUTE_CLIENTS


class DecisionReason(Enum):
    RequiresApproval = "RequiresApproval"
    ApprovalNotRequired = "ApprovalNotRequired"
    SelfApproval = "SelfApproval"
    NoStatements = "NoStatements"
    NoApprovers = "NoApprovers"
    RequesterNotAllowed = "RequesterNotAllowed"


class AccessRequestDecision(BaseModel):
    grant: bool
    reason: DecisionReason
    based_on_statements: FrozenSet[Statement] | FrozenSet[GroupStatement]
    approvers: FrozenSet[str] = frozenset()
    #: Lowercased approvers not to mention in Slack.
    approvers_without_mention: FrozenSet[str] = frozenset()


def requester_email_variants(requester_email: str) -> FrozenSet[str]:
    """Lowercased requester address plus local-part + each ``secondary_fallback_email_domains`` entry.

    Mirrors the fallback used by :func:`sso.get_user_principal_id_by_email`, so ``allowed_users``
    matches whichever address variant an admin configured.
    """
    email = (requester_email or "").strip()
    if not email:
        return frozenset()
    variants: set[str] = {email.lower()}
    if "@" in email:
        first_part, _ = email.split("@", 1)
        for domain in cfg.secondary_fallback_email_domains or []:
            variants.add((first_part + domain).lower())
    return frozenset(variants)


def get_requester_group_ids(requester_email: str, verified_user_id: Optional[str] = None) -> FrozenSet[str]:
    """Resolve the SSO group IDs the requester belongs to.

    verified_user_id, when given, is a CLI request's already-verified
    Identity Store principal -- group membership is then looked up directly
    against it via sso.list_groups_for_user, skipping
    get_user_principal_id_by_email's own email-to-principal resolution
    entirely, secondary-domain fallback included (#194 B4 residual, found
    by Andrey Devyatkin). Without this, requester_email was re-resolved to a
    principal ID through that same fallback logic src/main.py's identity
    verification explicitly distrusts on the CLI path -- so eligibility
    groups could belong to a *different* Identity Store principal than
    verified_user_id, the one execute_decision actually grants against.
    requester_email is still used to resolve the principal when
    verified_user_id isn't available (the Slack modal path, which has no
    pre-verified identity of its own).

    Lookup errors are propagated so they cannot be confused with a successful lookup returning
    no memberships.
    """
    try:
        sso_instance = sso.describe_sso_instance(sso_client, cfg.sso_instance_arn)
        if verified_user_id:
            return sso.list_groups_for_user(sso_instance.identity_store_id, verified_user_id, identitystore_client)
        user_principal_id, _ = sso.get_user_principal_id_by_email(
            identity_store_client=identitystore_client,
            identity_store_id=sso_instance.identity_store_id,
            email=requester_email,
            cfg=cfg,
        )
        return sso.list_groups_for_user(sso_instance.identity_store_id, user_principal_id, identitystore_client)
    except Exception as error:  # noqa: BLE001
        logger.exception(f"Could not resolve requester group memberships: {error}")
        raise


def get_requester_group_ids_if_needed(
    statements: FrozenSet[Statement] | FrozenSet[GroupStatement],
    requester_email: str,
    verified_user_id: Optional[str] = None,
) -> FrozenSet[str]:
    """Resolve requester group memberships only when some statement restricts by ``allowed_groups``.

    See get_requester_group_ids for what verified_user_id changes.
    """
    if not any(statement.allowed_groups for statement in statements):
        return frozenset()
    return get_requester_group_ids(requester_email, verified_user_id)


def _filter_statements_for_requester(
    statements: FrozenSet[Statement] | FrozenSet[GroupStatement],
    requester_email: str,
    requester_group_ids: FrozenSet[str],
) -> FrozenSet[Statement] | FrozenSet[GroupStatement]:
    """Drop statements the requester isn't eligible for, based on ``allowed_groups``/``allowed_users``."""
    emails = requester_email_variants(requester_email)
    return frozenset(st for st in statements if requester_allowed(st, emails, requester_group_ids))  # type: ignore # noqa: PGH003


def eligible_group_ids(
    statements: FrozenSet[GroupStatement],
    requester_email: str,
    requester_group_ids: FrozenSet[str],
) -> FrozenSet[str]:
    """Group IDs the requester may request, per each statement's ``allowed_groups``/``allowed_users``.

    Used to filter the request modal so a requester only sees groups they can actually request.
    """
    emails = requester_email_variants(requester_email)
    return frozenset(
        group_id for statement in statements if requester_allowed(statement, emails, requester_group_ids) for group_id in statement.resource
    )


def eligible_accounts_and_permission_sets(
    statements: FrozenSet[Statement],
    requester_email: str,
    requester_group_ids: FrozenSet[str],
) -> tuple[FrozenSet[str] | None, FrozenSet[str] | None]:
    """Account IDs and permission-set names the requester may request, per ``allowed_groups``/``allowed_users``.

    ``None`` for either element means "unrestricted" — a ``*`` wildcard appeared in an eligible
    statement, so all accounts / permission sets should be shown.
    """
    emails = requester_email_variants(requester_email)
    accounts: set[str] = set()
    permission_sets: set[str] = set()
    accounts_wildcard = False
    permission_sets_wildcard = False
    for statement in statements:
        if not requester_allowed(statement, emails, requester_group_ids):
            continue
        if "*" in statement.permission_set:
            permission_sets_wildcard = True
        else:
            permission_sets.update(statement.permission_set)
        if statement.resource_type == "Account":
            if "*" in statement.resource:
                accounts_wildcard = True
            else:
                accounts.update(statement.resource)
    return (
        None if accounts_wildcard else frozenset(accounts),
        None if permission_sets_wildcard else frozenset(permission_sets),
    )


def filter_account_request_options(  # noqa: PLR0913
    accounts: list[entities.aws.Account],
    permission_sets: list[entities.aws.PermissionSet],
    statements: FrozenSet[Statement],
    requester_email: str,
    requester_group_ids: FrozenSet[str],
) -> tuple[list[entities.aws.Account], list[entities.aws.PermissionSet]]:
    """Filter the request modal's account/permission-set options to what the requester may request."""
    allowed_accounts, allowed_permission_sets = eligible_accounts_and_permission_sets(statements, requester_email, requester_group_ids)
    if allowed_accounts is not None:
        accounts = [account for account in accounts if account.id in allowed_accounts]
    if allowed_permission_sets is not None:
        permission_sets = [permission_set for permission_set in permission_sets if permission_set.name in allowed_permission_sets]
    return accounts, permission_sets


def determine_affected_statements(
    statements: FrozenSet[Statement] | FrozenSet[GroupStatement],
    account_id: str | None = None,
    permission_set_name: str | None = None,
    group_id: str | None = None,
) -> FrozenSet[Statement] | FrozenSet[GroupStatement]:
    if isinstance(statements, FrozenSet) and all(isinstance(item, Statement) for item in statements):
        return get_affected_statements(statements, account_id, permission_set_name)  # type: ignore # noqa: PGH003

    if isinstance(statements, FrozenSet) and all(isinstance(item, GroupStatement) for item in statements):
        return get_affected_group_statements(statements, group_id)  # type: ignore # noqa: PGH003

    # About type ignore:
    # For some reason, pylance is not able to understand that we already checked the type of the items in the set,
    # and shows a type error for "statements"
    raise TypeError("Statements contain mixed or unsupported types.")


def make_decision_on_access_request(  # noqa: PLR0911, PLR0913
    statements: FrozenSet[Statement] | FrozenSet[GroupStatement],
    requester_email: str,
    permission_set_name: str | None = None,
    account_id: str | None = None,
    group_id: str | None = None,
    requester_group_ids: FrozenSet[str] = frozenset(),
) -> AccessRequestDecision:
    affected_statements = determine_affected_statements(statements, account_id, permission_set_name, group_id)
    eligible_statements = _filter_statements_for_requester(affected_statements, requester_email, requester_group_ids)
    if affected_statements and not eligible_statements:
        return AccessRequestDecision(
            grant=False,
            reason=DecisionReason.RequesterNotAllowed,
            based_on_statements=frozenset(),
        )
    affected_statements = eligible_statements

    decision_based_on_statements: set[Statement] | set[GroupStatement] = set()
    potential_approvers = set()
    notified_approvers = set()

    # Case-insensitive, matching requester_allowed's own normalization
    # (statement.py) and make_decision_on_approve_request's identical fix
    # below (a real self-approval bypass found in a final pre-delivery
    # review): statement.approvers is a pydantic EmailStr set that
    # preserves whatever case an operator typed in config, and requester_email
    # can be a pinned, verified Identity Center email (for a CLI-sourced
    # request) that differs in case from that config entry even for the
    # exact same person. Left case-sensitive, a requester who IS a listed
    # approver on their own statement wasn't recognized as one here -- they
    # neither got auto-granted via SelfApproval when they should have, nor
    # excluded from potential_approvers, so the request fell through to
    # RequiresApproval with the requester themselves listed as its only
    # "approver" -- which the case-sensitive membership check in
    # make_decision_on_approve_request then *also* failed to match,
    # permanently blocking approval by anyone.
    requester_email_normalized = requester_email.lower()
    explicit_deny_self_approval = any(
        statement.allow_self_approval is False and requester_email_normalized in {a.lower() for a in statement.approvers}
        for statement in affected_statements
    )
    explicit_deny_approval_not_required = any(statement.approval_is_not_required is False for statement in affected_statements)

    for statement in affected_statements:
        statement_approvers_normalized = {a.lower() for a in statement.approvers}
        if statement.approval_is_not_required and not explicit_deny_approval_not_required:
            return AccessRequestDecision(
                grant=True,
                reason=DecisionReason.ApprovalNotRequired,
                based_on_statements=frozenset([statement]),  # type: ignore # noqa: PGH003
            )
        if (
            requester_email_normalized in statement_approvers_normalized
            and statement.allow_self_approval
            and not explicit_deny_self_approval
        ):
            return AccessRequestDecision(
                grant=True,
                reason=DecisionReason.SelfApproval,
                based_on_statements=frozenset([statement]),  # type: ignore # noqa: PGH003
            )

        decision_based_on_statements.add(statement)  # type: ignore # noqa: PGH003
        potential_approvers.update(approver for approver in statement.approvers if approver.lower() != requester_email_normalized)
        # Per statement, so an approver notified by any matching statement is still mentioned.
        not_notified = {a.lower() for a in statement.approvers_without_mention} | {requester_email_normalized}
        notified_approvers.update(a.lower() for a in statement.approvers if a.lower() not in not_notified)

    if not decision_based_on_statements:
        return AccessRequestDecision(
            grant=False,
            reason=DecisionReason.NoStatements,
            based_on_statements=frozenset(decision_based_on_statements),
        )

    if not potential_approvers:
        return AccessRequestDecision(
            grant=False,
            reason=DecisionReason.NoApprovers,
            based_on_statements=frozenset(decision_based_on_statements),
        )

    return AccessRequestDecision(
        grant=False,
        reason=DecisionReason.RequiresApproval,
        approvers=frozenset(potential_approvers),
        approvers_without_mention=frozenset({a.lower() for a in potential_approvers} - notified_approvers),
        based_on_statements=frozenset(decision_based_on_statements),
    )


class ApproveRequestDecision(BaseModel):
    """Decision on approver request

    grant: bool - Create account assignment, if grant is True
    permit: bool - Allow approver to make an action Approve if permit is True
    based_on_statements: FrozenSet[Statement]
    """

    grant: bool
    permit: bool
    based_on_statements: FrozenSet[Statement] | FrozenSet[GroupStatement]


def make_decision_on_approve_request(  # noqa: PLR0913
    action: entities.ApproverAction,
    statements: frozenset[Statement] | frozenset[GroupStatement],
    approver_email: str,
    requester_email: str,
    permission_set_name: str | None = None,
    account_id: str | None = None,
    group_id: str | None = None,
    requester_group_ids: FrozenSet[str] = frozenset(),
) -> ApproveRequestDecision:
    affected_statements = determine_affected_statements(statements, account_id, permission_set_name, group_id)
    affected_statements = _filter_statements_for_requester(affected_statements, requester_email, requester_group_ids)

    # Case-insensitive from here on (a real self-approval bypass, found in a
    # final pre-delivery review): statement.approvers is a pydantic EmailStr
    # set that preserves whatever case an operator typed in config, and for
    # a CLI-sourced request requester_email is the pinned, verified Identity
    # Center email while approver_email is the clicking approver's current
    # Slack profile email -- two genuinely different identity sources for
    # the *same physical person* when they approve their own request. A raw
    # `==`/`in` comparison here made a same-person click register as
    # is_self_approval=False on any case difference between those two
    # sources (or a configured approvers-list entry), which the boolean
    # below then treats as "a different, legitimate approver approved this"
    # -- silently granting even when the statement's own
    # allow_self_approval is false. requester_allowed (statement.py) already
    # normalizes this same way for allowed_users; approvers and this
    # self-approval check need the identical treatment for the identical
    # reason.
    approver_email_normalized = approver_email.lower()
    requester_email_normalized = requester_email.lower()
    is_self_approval = approver_email_normalized == requester_email_normalized
    # Apply the same explicit-deny precedence as request intake.
    explicit_deny_self_approval = any(
        statement.allow_self_approval is False and requester_email_normalized in {a.lower() for a in statement.approvers}
        for statement in affected_statements
    )
    for statement in affected_statements:
        statement_approvers_normalized = {a.lower() for a in statement.approvers}
        if approver_email_normalized in statement_approvers_normalized:
            if not is_self_approval or (statement.allow_self_approval and not explicit_deny_self_approval):
                return ApproveRequestDecision(
                    grant=action == entities.ApproverAction.Approve,
                    permit=True,
                    based_on_statements=frozenset([statement]),  # type: ignore # noqa: PGH003
                )

    return ApproveRequestDecision(
        grant=False,
        permit=False,
        based_on_statements=affected_statements,  # type: ignore # noqa: PGH003
    )


def _ends_request(decision: AccessRequestDecision | ApproveRequestDecision) -> bool:
    # Only these reasons end the request; RequiresApproval still waits for a human.
    # Button clicks never reach here with grant=False (Discard logs its own entry).
    return isinstance(decision, AccessRequestDecision) and decision.reason in (
        DecisionReason.NoStatements,
        DecisionReason.NoApprovers,
        DecisionReason.RequesterNotAllowed,
    )


@dataclass
class GrantResult:
    """How a grant ended; a refused grant raises sso.GrantRejected instead. The new revoke stays scheduled at ends_at.
    provisioning: Identity Center was still creating the assignment at the deadline; every revoke is kept.
    unconfirmed: why the grant's outcome is unknown, None when it is known; every revoke of the same access is kept.
    replaced: the earlier revokes of the same access this grant deleted, so their requests show Extended.
    warnings: what went wrong after a confirmed grant, for the requester's notification."""

    ends_at: datetime.datetime
    provisioning: bool = False
    unconfirmed: str | None = None
    replaced: list[RevokeEvent | GroupRevokeEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _grant_revoke_first(
    revoke_event: RevokeEvent | GroupRevokeEvent,
    grant: Callable[[], bool],
    audit: Callable[..., Exception | None],
    start_granting: Callable[[], None] | None,
) -> GrantResult:
    """Schedules the revoke, then grants: no failure can leave access live without a revoke. grant() returns
    False while still provisioning and raises sso.GrantRejected when nothing was granted; any other error
    leaves the outcome unknown. Only a confirmed grant replaces older revokes of the same access.
    start_granting, a click's lock, runs first; once it returns, no other click may take the request."""
    ends_at = schedule.revoke_ends_at(revoke_event.permission_duration)
    if start_granting is not None:
        start_granting()
    schedule.create_revoke_schedule(schedule_create_client, revoke_event, ends_at)
    try:
        done = grant()
    except sso.GrantRejected:
        try:
            schedule.delete_schedule(schedule_client, revoke_event.schedule_name)
        except Exception as e:
            # The revoker finds nothing to revoke and removes the schedule then.
            logger.exception(f"Failed to delete the revoke schedule of a refused grant: {e}")
        raise
    except Exception as e:
        reason = str(e) or type(e).__name__  # TimeoutError() has no message, and the outcome is still unknown
        logger.exception(f"Grant outcome unknown, keeping every revoke of this access: {reason}")
        audit("incomplete", f"grant outcome unknown: {reason}")
        return GrantResult(ends_at=ends_at, unconfirmed=reason)
    if not done:
        audit("incomplete", "provisioning still in progress at deadline")
        return GrantResult(ends_at=ends_at, provisioning=True)

    result = GrantResult(ends_at=ends_at)
    # A failed audit write must not cost the replacement (#238); CloudWatch keeps the entry.
    if audit_error := audit("grant"):
        audit("incomplete", f"granted but grant audit write failed: {audit_error}")
        result.warnings.append(f"the audit record could not be written: {audit_error}")
    try:
        result.replaced, failures = schedule.replace_older_revokes(schedule_client, revoke_event, ends_at)
    except Exception as e:
        logger.exception(f"Failed to replace older revokes of the same access: {e}")
        failures = [e]
    result.warnings.extend(
        f"an earlier revoke of this access could not be removed, so access may end at that earlier time: {e}" for e in failures
    )
    return result


def execute_decision(  # noqa: PLR0913
    decision: AccessRequestDecision | ApproveRequestDecision,
    permission_set_name: str,
    account_id: str,
    permission_duration: datetime.timedelta,
    approver: entities.slack.User,
    requester: entities.slack.User,
    reason: str,
    # No defaults (#194 duplication cleanup): both production call sites
    # (main.py's handle_button_click and process_access_request) always
    # pass all three explicitly, so a default here was pure unused surface
    # -- AGENTS.md says not to maintain backward-compatibility shims, and
    # this wasn't even that, just dead flexibility nothing exercised.
    request_source: Literal["slack", "cli"],
    verified_arn: str,
    verified_user_id: str,
    channel_id: str,
    message_ts: str,
    start_granting: Callable[[], None] | None,
) -> GrantResult | None:
    """Grants the access. Returns None when the decision grants nothing (auditing a
    denial that ends the request as "declined"), else how the grant ended. A failure,
    which leaves nothing granted, is audited as "incomplete" and re-raised.
    start_granting: the click lock's, run just before the revoke is scheduled; None without a click."""
    logger.info("Executing decision")
    if not decision.grant:
        if _ends_request(decision):
            logger.info("Access request denied")
            s3.log_operation_best_effort(
                s3.AuditEntry(
                    account_id=account_id,
                    role_name=permission_set_name,
                    reason=reason,
                    requester_slack_id=requester.id,
                    requester_email=requester.email,
                    # No human decided; callers pass the requester as approver here.
                    approver_slack_id="NA",
                    approver_email="NA",
                    operation_type="declined",
                    permission_duration=permission_duration,
                    sso_user_principal_id="NA",
                    audit_entry_type="account",
                    request_source=request_source,
                    verified_arn=verified_arn,
                    decision_reason=decision.reason.value,  # type: ignore # noqa: PGH003
                ),
            )
        return None

    # Any failure from here on logs an "incomplete" entry naming it.
    sso_user_principal_id = "NA"
    request_id = "NA"
    role_name = permission_set_name
    secondary_domain_was_used = False

    def audit(operation_type: Literal["grant", "incomplete"], error_message: str | None = None) -> Exception | None:
        return s3.log_operation_best_effort(
            s3.AuditEntry(
                account_id=account_id,
                role_name=role_name,
                reason=reason,
                requester_slack_id=requester.id,
                requester_email=requester.email,
                approver_slack_id=approver.id,
                approver_email=approver.email,
                request_id=request_id,
                operation_type=operation_type,
                permission_duration=permission_duration,
                sso_user_principal_id=sso_user_principal_id,
                audit_entry_type="account",
                secondary_domain_was_used=secondary_domain_was_used,
                request_source=request_source,
                verified_arn=verified_arn,
                error_message=error_message,
            )
        )

    try:
        sso_instance = sso.describe_sso_instance(sso_client, cfg.sso_instance_arn)
        permission_set = sso.get_permission_set_by_name(sso_client, sso_instance.arn, permission_set_name)
        role_name = permission_set.name
        if request_source == "cli":
            # Grant against the exact UserId the CLI's SigV4-verified session was
            # actually checked against at submission time (cli_auth.extract_identity,
            # cross-checked again by handle_cli_access_request's email round-trip),
            # not a fresh, independent lookup by requester.email -- re-resolving
            # here is a *second* identity resolution that could disagree with the
            # one actually verified (a directory change between submit and
            # approve, or a primary-email lookup that legitimately falls through
            # to a different person via the secondary-domain fallback), silently
            # granting to someone other than the verified caller. If
            # verified_user_id no longer names a real Identity Store user,
            # the create call below fails outright
            # rather than silently substituting a different, currently-resolvable
            # user -- fail closed instead of granting to the wrong person.
            # A "cli" request without one fails closed (#194 B6) rather than falling
            # back to the email lookup the CLI path exists to avoid trusting.
            if verified_user_id == "NA":
                raise ValueError(
                    "CLI-sourced request has no verified UserId to grant against -- refusing to fall back to email-based resolution."
                )
            sso_user_principal_id = verified_user_id
        else:
            sso_user_principal_id, secondary_domain_was_used = sso.get_user_principal_id_by_email(
                identity_store_client=identitystore_client, identity_store_id=sso_instance.identity_store_id, email=requester.email, cfg=cfg
            )

        account_assignment = sso.UserAccountAssignment(
            instance_arn=sso_instance.arn,
            account_id=account_id,
            permission_set_arn=permission_set.arn,
            user_principal_id=sso_user_principal_id,
        )
        revoke_event = RevokeEvent(
            schedule_name=schedule.revoke_schedule_name(),
            approver=approver,
            requester=requester,
            user_account_assignment=account_assignment,
            permission_duration=permission_duration,
            channel_id=channel_id,
            message_ts=message_ts,
            request_source=request_source,
        )

        def grant() -> bool:
            nonlocal request_id
            logger.info("Creating account assignment", extra={"account_assignment": account_assignment})
            status = sso.grant_account_assignment(sso_create_client, sso_client, account_assignment)
            request_id = status.request_id
            return sso.AccountAssignmentStatus.is_ready(status)

        return _grant_revoke_first(revoke_event, grant, audit, start_granting)
    except Exception as e:
        audit("incomplete", str(e))
        raise


def execute_decision_on_group_request(  # noqa: PLR0913
    decision: AccessRequestDecision | ApproveRequestDecision,
    group: entities.aws.SSOGroup,
    permission_duration: datetime.timedelta,
    approver: entities.slack.User,
    requester: entities.slack.User,
    reason: str,
    identity_store_id: str,
    channel_id: str,
    message_ts: str,
    start_granting: Callable[[], None] | None,
) -> GrantResult | None:
    """Same contract as execute_decision, for group membership."""
    logger.info("Executing decision")
    if not decision.grant:
        if _ends_request(decision):
            logger.info("Access request denied")
            s3.log_operation_best_effort(
                s3.AuditEntry(
                    group_name=group.name,
                    group_id=group.id,
                    reason=reason,
                    requester_slack_id=requester.id,
                    requester_email=requester.email,
                    # No human decided; callers pass the requester as approver here.
                    approver_slack_id="NA",
                    approver_email="NA",
                    operation_type="declined",
                    permission_duration=permission_duration,
                    sso_user_principal_id="NA",
                    audit_entry_type="group",
                    request_source="slack",  # group requests have no CLI path
                    decision_reason=decision.reason.value,  # type: ignore # noqa: PGH003
                ),
            )
        return None

    sso_user_principal_id = "NA"
    membership_id = "NA"
    secondary_domain_was_used = False

    def audit(operation_type: Literal["grant", "incomplete"], error_message: str | None = None) -> Exception | None:
        return s3.log_operation_best_effort(
            s3.AuditEntry(
                group_name=group.name,
                group_id=group.id,
                group_membership_id=membership_id,
                reason=reason,
                requester_slack_id=requester.id,
                requester_email=requester.email,
                approver_slack_id=approver.id,
                approver_email=approver.email,
                operation_type=operation_type,
                permission_duration=permission_duration,
                sso_user_principal_id=sso_user_principal_id,
                audit_entry_type="group",
                request_source="slack",  # group requests have no CLI path
                secondary_domain_was_used=secondary_domain_was_used,
                error_message=error_message,
            )
        )

    try:
        sso_user_principal_id, secondary_domain_was_used = sso.get_user_principal_id_by_email(
            identity_store_client=identitystore_client,
            identity_store_id=sso.describe_sso_instance(sso_client, cfg.sso_instance_arn).identity_store_id,
            email=requester.email,
            cfg=cfg,
        )
        group_assignment = sso.GroupAssignment(
            identity_store_id=identity_store_id,
            group_name=group.name,
            group_id=group.id,
            user_principal_id=sso_user_principal_id,
        )
        revoke_event = GroupRevokeEvent(
            schedule_name=schedule.revoke_schedule_name(),
            approver=approver,
            requester=requester,
            group_assignment=group_assignment,
            permission_duration=permission_duration,
            channel_id=channel_id,
            message_ts=message_ts,
        )

        def grant() -> bool:
            nonlocal membership_id
            membership_id = sso.grant_group_membership(identitystore_create_client, identitystore_client, group_assignment)
            return True

        return _grant_revoke_first(revoke_event, grant, audit, start_granting)
    except Exception as e:
        audit("incomplete", str(e))
        raise
