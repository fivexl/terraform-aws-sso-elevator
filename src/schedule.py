import json
import re
import secrets
from datetime import datetime, timedelta, timezone

import botocore.exceptions
import jmespath as jp
from croniter import croniter
from mypy_boto3_events import EventBridgeClient
from mypy_boto3_events import type_defs as events_type_defs
from mypy_boto3_scheduler import EventBridgeSchedulerClient
from mypy_boto3_scheduler import type_defs as scheduler_type_defs
from pydantic import ValidationError

import config
import sso
from events import (
    ApproverNotificationEvent,
    DiscardButtonsEvent,
    Event,
    GroupRevokeEvent,
    RevokeEvent,
    ScheduledRevokeEvent,
    ScheduledGroupRevokeEvent,
)

logger = config.get_logger(service="schedule")
cfg = config.get_config()


def get_event_bridge_rule(event_bridge_client: EventBridgeClient, rule_name: str) -> events_type_defs.DescribeRuleResponseTypeDef:
    return event_bridge_client.describe_rule(Name=rule_name)


def get_next_cron_run_time(cron_expression: str, base_time: datetime) -> datetime:
    # Replace ? with * to comply with croniter
    cron_expression = cron_expression.replace("?", "*")
    cron_iter = croniter(cron_expression, base_time)
    next_run_time = cron_iter.get_next(datetime)
    logger.debug(f"Next run time: {next_run_time}")
    return next_run_time


def check_rule_expression_and_get_next_run(rule: events_type_defs.DescribeRuleResponseTypeDef) -> datetime | str:
    schedule_expression = rule["ScheduleExpression"]
    current_time = datetime.now(timezone.utc)
    logger.debug(f"Current time: {current_time}")
    logger.debug(f"Schedule expression: {schedule_expression}")

    if schedule_expression.startswith("rate"):
        return schedule_expression
    elif schedule_expression.startswith("cron"):
        clean_expression = schedule_expression.replace("cron(", "").replace(")", "")
        try:
            return get_next_cron_run_time(clean_expression, current_time)
        except Exception as e:
            logger.warning(f"Unable to parse cron expression: {clean_expression}", extra={"error": e})
            return schedule_expression
    else:
        raise ValueError("Unknown schedule expression format!")


def get_schedules(client: EventBridgeSchedulerClient) -> list[scheduler_type_defs.GetScheduleOutputTypeDef]:
    paginator = client.get_paginator("list_schedules")
    scheduled_events = []
    for page in paginator.paginate(GroupName=cfg.schedule_group_name):
        schedules_names = jp.search("Schedules[*].Name", page)
        for schedule_name in schedules_names:
            if not schedule_name:
                continue
            try:
                full_schedule = client.get_schedule(GroupName=cfg.schedule_group_name, Name=schedule_name)
            except botocore.exceptions.ClientError as e:
                # Deleted since it was listed, e.g. by a racing grant that replaced it.
                if jp.search("Error.Code", e.response) != "ResourceNotFoundException":
                    raise
                continue
            scheduled_events.append(full_schedule)
    return scheduled_events


def _parse_revoke_schedule(
    full_schedule: scheduler_type_defs.GetScheduleOutputTypeDef,
) -> ScheduledRevokeEvent | ScheduledGroupRevokeEvent | None:
    if full_schedule["Name"].startswith("discard-buttons"):
        return None
    event = json.loads(jp.search("Target.Input", full_schedule))
    try:
        event = Event.model_validate(event)
    except ValidationError as e:
        logger.warning("Got unexpected event", extra={"event": event, "error": e})
        return None
    return event.root if isinstance(event.root, (ScheduledRevokeEvent, ScheduledGroupRevokeEvent)) else None


def get_scheduled_events(client: EventBridgeSchedulerClient) -> list[ScheduledRevokeEvent | ScheduledGroupRevokeEvent]:
    scheduled_revoke_events = [event for full_schedule in get_schedules(client) if (event := _parse_revoke_schedule(full_schedule))]
    logger.debug("Scheduled revoke events", extra={"scheduled_revoke_events": scheduled_revoke_events})
    return scheduled_revoke_events


def delete_schedule(client: EventBridgeSchedulerClient, schedule_name: str) -> None:
    try:
        client.delete_schedule(GroupName=cfg.schedule_group_name, Name=schedule_name)
        logger.info("Schedule deleted", extra={"schedule_name": schedule_name})
    except botocore.exceptions.ClientError as e:
        if jp.search("Error.Code", e.response) == "ResourceNotFoundException":
            logger.info("Schedule for deletion was not found", extra={"schedule_name": schedule_name})
        else:
            raise e


def revoke_target(event: RevokeEvent | GroupRevokeEvent) -> sso.UserAccountAssignment | sso.GroupAssignment:
    return event.group_assignment if isinstance(event, GroupRevokeEvent) else event.user_account_assignment


def _schedule_expiry(full_schedule: scheduler_type_defs.GetScheduleOutputTypeDef) -> datetime | None:
    # Revoke schedules are one-time "at(...)" expressions in UTC, the default when no timezone is set.
    match = re.fullmatch(r"at\((.+)\)", full_schedule.get("ScheduleExpression", ""))
    try:
        return datetime.fromisoformat(match.group(1)).replace(tzinfo=timezone.utc) if match else None
    except ValueError:
        return None


def replace_older_revokes(
    client: EventBridgeSchedulerClient, revoke_event: RevokeEvent | GroupRevokeEvent, ends_at: datetime
) -> tuple[list[RevokeEvent | GroupRevokeEvent], list[Exception]]:
    """After a confirmed grant: deletes the other revokes of the same access that fire at or before ends_at.
    Returns the events it deleted and the errors of those it could not. The name breaks ties (see
    revoke_schedule_name), so the later of two grants wins and exactly one schedule survives."""
    replaced: list[RevokeEvent | GroupRevokeEvent] = []
    failures: list[Exception] = []
    for full_schedule in get_schedules(client):
        scheduled = _parse_revoke_schedule(full_schedule)
        expiry = _schedule_expiry(full_schedule)
        if scheduled is None or expiry is None:
            continue
        event = scheduled.revoke_event
        same_access = sso.access_key(revoke_target(event)) == sso.access_key(revoke_target(revoke_event))
        if event.schedule_name == revoke_event.schedule_name or not same_access:
            continue
        if (expiry, event.schedule_name) <= (ends_at, revoke_event.schedule_name):
            logger.info("Replacing an earlier revoke of the same access", extra={"schedule_name": event.schedule_name})
            try:
                delete_schedule(client, event.schedule_name)
            except Exception as e:
                logger.exception(f"Failed to delete an earlier revoke of the same access: {e}")
                failures.append(e)
                continue
            replaced.append(event)
    return replaced, failures


def _at_expression(when: datetime) -> str:
    """A one-time schedule expression, in UTC (the default when no timezone is set), to the second."""
    return f"at({when.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0).isoformat()})"


def event_bridge_schedule_after(td: timedelta) -> str:
    return _at_expression(datetime.now(timezone.utc) + td)


SCHEDULE_NAME_MAX_LENGTH = 64  # EventBridge Scheduler's limit


def revoke_schedule_name() -> str:
    """Unique per grant, so two grants scheduled in the same second don't collide (#212). The microseconds
    sort the names by creation, so of two grants ending in the same second the later one keeps its revoke."""
    suffix = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S-%f") + "-" + secrets.token_hex(4)
    return cfg.revoker_function_name[: SCHEDULE_NAME_MAX_LENGTH - len(suffix)] + suffix


def revoke_ends_at(permission_duration: timedelta) -> datetime:
    """Whole seconds, the precision a schedule expression keeps, so replacement compares like with like."""
    return (datetime.now(timezone.utc) + permission_duration).replace(microsecond=0)


def create_revoke_schedule(client: EventBridgeSchedulerClient, revoke_event: RevokeEvent | GroupRevokeEvent, ends_at: datetime) -> None:
    """Leaves other revokes of the same access in place: replace_older_revokes removes them once the grant is confirmed."""
    action = "event_bridge_group_revoke" if isinstance(revoke_event, GroupRevokeEvent) else "event_bridge_revoke"
    logger.info("Scheduling revoke event", extra={"schedule_name": revoke_event.schedule_name, "ends_at": ends_at})
    client.create_schedule(
        ActionAfterCompletion="DELETE",
        FlexibleTimeWindow={"Mode": "OFF"},
        Name=revoke_event.schedule_name,
        GroupName=cfg.schedule_group_name,
        ScheduleExpression=_at_expression(ends_at),
        State="ENABLED",
        Target=scheduler_type_defs.TargetTypeDef(
            Arn=cfg.revoker_function_arn,
            RoleArn=cfg.schedule_policy_arn,
            Input=json.dumps({"action": action, "revoke_event": revoke_event.json()}),
        ),
    )


def reschedule_revoke(client: EventBridgeSchedulerClient, revoke_event: RevokeEvent, after: timedelta) -> RevokeEvent:
    """Schedules the same revoke again under a new name; returns the rescheduled event."""
    again = revoke_event.model_copy(update={"schedule_name": revoke_schedule_name()})
    create_revoke_schedule(client, again, (datetime.now(timezone.utc) + after).replace(microsecond=0))
    return again


def schedule_discard_buttons_event(
    schedule_client: EventBridgeSchedulerClient,
    time_stamp: str,
    channel_id: str,
) -> scheduler_type_defs.CreateScheduleOutputTypeDef | None:
    if cfg.request_expiration_hours == 0:
        logger.info("Request expiration is disabled, not scheduling discard buttons event")
        return
    permission_duration = timedelta(hours=cfg.request_expiration_hours)

    logger.info("Scheduling discard buttons event")
    schedule_name = "discard-buttons" + datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S")
    logger.debug(
        "Creating schedule",
        extra={
            "schedule_name": schedule_name,
            "permission_duration": permission_duration,
            "time_stamp": time_stamp,
            "channel_id": channel_id,
        },
    )
    return schedule_client.create_schedule(
        ActionAfterCompletion="DELETE",
        FlexibleTimeWindow={"Mode": "OFF"},
        Name=schedule_name,
        GroupName=cfg.schedule_group_name,
        ScheduleExpression=event_bridge_schedule_after(permission_duration),
        State="ENABLED",
        Target=scheduler_type_defs.TargetTypeDef(
            Arn=cfg.revoker_function_arn,
            RoleArn=cfg.schedule_policy_arn,
            Input=json.dumps(
                DiscardButtonsEvent(
                    action="discard_buttons_event",
                    schedule_name=schedule_name,
                    time_stamp=time_stamp,
                    channel_id=channel_id,
                ).dict()
            ),
        ),
    )


def schedule_approver_notification_event(
    schedule_client: EventBridgeSchedulerClient,
    message_ts: str,
    channel_id: str,
    time_to_wait: timedelta,
) -> scheduler_type_defs.CreateScheduleOutputTypeDef | None:
    # Reminders only make sense when approvers were notified in the first place
    if cfg.approver_renotification_initial_wait_time == 0 or not cfg.mention_approvers:
        logger.info("Approver renotification is disabled, not scheduling approver notification event")
        return

    logger.info("Scheduling approver notification event")
    schedule_name = "approvers-renotification" + datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S")
    logger.debug(
        "Creating schedule",
        extra={
            "schedule_name": schedule_name,
            "time_to_wait": time_to_wait,
            "time_stamp": message_ts,
            "channel_id": channel_id,
        },
    )
    return schedule_client.create_schedule(
        ActionAfterCompletion="DELETE",
        FlexibleTimeWindow={"Mode": "OFF"},
        Name=schedule_name,
        GroupName=cfg.schedule_group_name,
        ScheduleExpression=event_bridge_schedule_after(time_to_wait),
        State="ENABLED",
        Target=scheduler_type_defs.TargetTypeDef(
            Arn=cfg.revoker_function_arn,
            RoleArn=cfg.schedule_policy_arn,
            Input=json.dumps(
                ApproverNotificationEvent(
                    action="approvers_renotification",
                    schedule_name=schedule_name,
                    time_stamp=message_ts,
                    channel_id=channel_id,
                    time_to_wait_in_seconds=time_to_wait.total_seconds(),
                ).dict()
            ),
        ),
    )
