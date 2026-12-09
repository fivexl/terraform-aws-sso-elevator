import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest

import entities
import schedule
import sso
from events import Event, GroupRevokeEvent, RevokeEvent, ScheduledGroupRevokeEvent, ScheduledRevokeEvent

from .fake_scheduler import FakeScheduler


def test_revoke_schedule_names_are_unique_and_fit_the_scheduler_limit():
    """#212: grants scheduled in the same second must not share a name, even for the longest function name."""
    with patch.object(schedule, "cfg", MagicMock(revoker_function_name="r" * 64)):
        names = {schedule.revoke_schedule_name() for _ in range(100)}

    assert len(names) == 100
    assert all(len(name) == schedule.SCHEDULE_NAME_MAX_LENGTH and name.startswith("r" * 29) for name in names)


def test_revoke_schedule_name_keeps_a_short_function_name_whole():
    with patch.object(schedule, "cfg", MagicMock(revoker_function_name="revoker")):
        name = schedule.revoke_schedule_name()

    assert re.fullmatch(r"revoker\d{4}(-\d{2}){5}-\d{6}-[0-9a-f]{8}", name)


USER = entities.slack.User(id="U1", email="u@example.com", real_name="U")
ASSIGNMENT = sso.UserAccountAssignment(instance_arn="i", account_id="111111111111", permission_set_arn="ps", user_principal_id="u")
GROUP_ASSIGNMENT = sso.GroupAssignment(group_name="g", group_id="g-1", user_principal_id="u", identity_store_id="d-1")
NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)


def _revoke_event(name: str, assignment: sso.UserAccountAssignment | sso.GroupAssignment = ASSIGNMENT) -> RevokeEvent | GroupRevokeEvent:
    common = {"schedule_name": name, "approver": USER, "requester": USER, "permission_duration": timedelta(hours=1)}
    if isinstance(assignment, sso.GroupAssignment):
        return GroupRevokeEvent(group_assignment=assignment, **common)
    return RevokeEvent(user_account_assignment=assignment, channel_id="C1", message_ts="1.1", **common)


def _schedule_revoke(request_source: str) -> dict:
    """The Input of the revoke schedule created for one account grant."""
    client = MagicMock()
    event = _revoke_event("revoke-1").model_copy(update={"request_source": request_source})
    schedule.create_revoke_schedule(client, event, NOW)
    return json.loads(client.create_schedule.call_args.kwargs["Target"]["Input"])


def test_revoke_schedule_fires_at_the_absolute_end_time():
    client = MagicMock()
    schedule.create_revoke_schedule(client, _revoke_event("revoke-1"), NOW)
    assert client.create_schedule.call_args.kwargs["ScheduleExpression"] == "at(2026-11-19T12:00:00)"


def test_revoke_schedule_carries_the_request_source():
    event = Event.model_validate(_schedule_revoke("cli")).root

    assert isinstance(event, ScheduledRevokeEvent)
    assert event.revoke_event.request_source == "cli"


def test_revoke_schedule_created_before_the_request_source_still_parses():
    """Schedules already in flight at upgrade have no request_source; they parse as "NA"."""
    payload = _schedule_revoke("slack")
    revoke_event = json.loads(payload["revoke_event"])
    del revoke_event["request_source"]
    payload["revoke_event"] = json.dumps(revoke_event)

    assert Event.model_validate(payload).root.revoke_event.request_source == "NA"


def test_revoke_schedule_with_an_unknown_request_source_still_parses():
    """A rolled-back revoker must still see a newer schedule, or its sweep revokes that grant early."""
    payload = _schedule_revoke("slack")
    payload["revoke_event"] = json.dumps(json.loads(payload["revoke_event"]) | {"request_source": "api"})

    assert Event.model_validate(payload).root.revoke_event.request_source == "api"


def _scheduled(client: FakeScheduler, event: RevokeEvent | GroupRevokeEvent, ends_at: datetime) -> None:
    schedule.create_revoke_schedule(client, event, ends_at)


@pytest.mark.parametrize("assignment", [ASSIGNMENT, GROUP_ASSIGNMENT])
def test_two_racing_grants_leave_exactly_one_revoke(assignment):  # noqa: ANN001
    """Both confirm success and each replaces older revokes; the name breaks the tie on equal end times."""
    client = FakeScheduler()
    first, second = _revoke_event("revoke-a", assignment), _revoke_event("revoke-b", assignment)
    _scheduled(client, first, NOW)
    _scheduled(client, second, NOW)

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        replaced_by_first, _ = schedule.replace_older_revokes(client, first, NOW)
        replaced_by_second, _ = schedule.replace_older_revokes(client, second, NOW)

    assert list(client.schedules) == ["revoke-b"]
    assert replaced_by_first == []
    assert [e.schedule_name for e in replaced_by_second] == ["revoke-a"]


@pytest.mark.parametrize("assignment", [ASSIGNMENT, GROUP_ASSIGNMENT])
def test_of_two_sequential_grants_ending_in_the_same_second_the_later_keeps_its_revoke(assignment):  # noqa: ANN001
    """Real names, with the random part reversed: creation order, not chance, breaks the tie."""
    client = FakeScheduler()
    with (
        patch.object(schedule, "cfg", MagicMock(revoker_function_name="revoker", schedule_group_name="g")),
        patch.object(schedule.secrets, "token_hex", side_effect=["ffffffff", "00000000"]),
    ):
        first = _revoke_event(schedule.revoke_schedule_name(), assignment)
        _scheduled(client, first, NOW)
        assert schedule.replace_older_revokes(client, first, NOW) == ([], [])
        second = _revoke_event(schedule.revoke_schedule_name(), assignment)
        _scheduled(client, second, NOW)
        replaced, _ = schedule.replace_older_revokes(client, second, NOW)

    assert list(client.schedules) == [second.schedule_name]
    assert [e.schedule_name for e in replaced] == [first.schedule_name]


def test_a_failed_deletion_does_not_stop_the_others():
    """Deleted ones are reported as replaced; the one that failed stays and is reported as a failure."""
    client = FakeScheduler(fail_delete={"revoke-a"})
    for name in ("revoke-a", "revoke-b"):
        _scheduled(client, _revoke_event(name), NOW)
    new = _revoke_event("revoke-new")
    _scheduled(client, new, NOW)

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        replaced, failures = schedule.replace_older_revokes(client, new, NOW)

    assert [e.schedule_name for e in replaced] == ["revoke-b"]
    assert [e.response["Error"]["Code"] for e in failures] == ["InternalServerException"]
    assert set(client.schedules) == {"revoke-a", "revoke-new"}


def test_a_later_revoke_survives_a_shorter_regrant():
    """The earlier revoke ends access; the later one finds nothing to revoke."""
    client = FakeScheduler()
    longer, shorter = _revoke_event("revoke-long"), _revoke_event("revoke-short")
    _scheduled(client, longer, NOW + timedelta(hours=2))
    _scheduled(client, shorter, NOW)

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        assert schedule.replace_older_revokes(client, shorter, NOW) == ([], [])

    assert set(client.schedules) == {"revoke-long", "revoke-short"}


def test_replacement_leaves_other_access_alone():
    client = FakeScheduler()
    other = _revoke_event(
        "revoke-other",
        sso.UserAccountAssignment(instance_arn="i", account_id="222222222222", permission_set_arn="ps", user_principal_id="u"),
    )
    group = _revoke_event("revoke-group", GROUP_ASSIGNMENT)
    new = _revoke_event("revoke-new")
    for event in (other, group, new):
        _scheduled(client, event, NOW)

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        assert schedule.replace_older_revokes(client, new, NOW + timedelta(hours=1)) == ([], [])

    assert set(client.schedules) == {"revoke-other", "revoke-group", "revoke-new"}


def test_old_group_revoke_events_with_a_membership_id_still_parse():
    """Older events carry membership_id; the revoker resolves the membership itself."""
    payload = {
        "action": "event_bridge_group_revoke",
        "revoke_event": json.dumps(
            {
                "schedule_name": "old",
                "approver": USER.model_dump(),
                "requester": USER.model_dump(),
                "group_assignment": {
                    "group_name": "g",
                    "group_id": "g-1",
                    "user_principal_id": "u",
                    "membership_id": "m-1",
                    "identity_store_id": "d-1",
                },
                "permission_duration": 3600,
            }
        ),
    }

    event = Event.model_validate(payload).root

    assert isinstance(event, ScheduledGroupRevokeEvent)
    assert event.revoke_event.group_assignment == GROUP_ASSIGNMENT


@pytest.mark.parametrize("expression", ["rate(5 minutes)", "cron(0 12 * * ? *)", "at(not-a-time)", ""])
def test_schedule_expiry_is_none_for_anything_but_a_one_time_expression(expression):  # noqa: ANN001
    assert schedule._schedule_expiry({"ScheduleExpression": expression}) is None  # noqa: SLF001


def test_get_schedules_skips_a_schedule_deleted_after_it_was_listed():
    client = FakeScheduler()
    _scheduled(client, _revoke_event("revoke-gone"), NOW)
    _scheduled(client, _revoke_event("revoke-kept"), NOW)
    get_schedule = client.get_schedule

    def deleted_meanwhile(Name, **kwargs):  # noqa: ANN001, ANN003, ANN202, N803
        if Name == "revoke-gone":
            del client.schedules[Name]
        return get_schedule(Name=Name, **kwargs)

    client.get_schedule = deleted_meanwhile
    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        assert [s["Name"] for s in schedule.get_schedules(client)] == ["revoke-kept"]


def test_get_schedules_raises_other_errors():
    client = FakeScheduler()
    _scheduled(client, _revoke_event("revoke-1"), NOW)
    client.get_schedule = MagicMock(
        side_effect=botocore.exceptions.ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetSchedule")
    )

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")), pytest.raises(botocore.exceptions.ClientError):
        schedule.get_schedules(client)


def test_fake_scheduler_rejects_a_duplicate_name_like_the_real_one():
    client = FakeScheduler()
    _scheduled(client, _revoke_event("revoke-1"), NOW)

    with pytest.raises(botocore.exceptions.ClientError, match="ConflictException"):
        _scheduled(client, _revoke_event("revoke-1"), NOW)


def test_approver_reminders_are_not_scheduled_when_approvers_are_not_mentioned():
    client = MagicMock()
    with patch.object(schedule, "cfg", MagicMock(approver_renotification_initial_wait_time=15, mention_approvers=False)):
        schedule.schedule_approver_notification_event(client, message_ts="1.0", channel_id="C1", time_to_wait=timedelta(minutes=15))

    client.create_schedule.assert_not_called()


def test_approver_reminders_are_scheduled_when_approvers_are_mentioned():
    client = MagicMock()
    with patch.object(
        schedule,
        "cfg",
        MagicMock(approver_renotification_initial_wait_time=15, mention_approvers=True, revoker_function_name="revoker"),
    ):
        schedule.schedule_approver_notification_event(client, message_ts="1.0", channel_id="C1", time_to_wait=timedelta(minutes=15))

    client.create_schedule.assert_called_once()
