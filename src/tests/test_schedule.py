import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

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
    assert all(len(name) == schedule.SCHEDULE_NAME_MAX_LENGTH and name.startswith("r" * 36) for name in names)


def test_revoke_schedule_name_keeps_a_short_function_name_whole():
    with patch.object(schedule, "cfg", MagicMock(revoker_function_name="revoker")):
        name = schedule.revoke_schedule_name()

    assert re.fullmatch(r"revoker\d{4}(-\d{2}){5}-[0-9a-f]{8}", name)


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
        replaced_by_first = schedule.replace_older_revokes(client, first, NOW)
        replaced_by_second = schedule.replace_older_revokes(client, second, NOW)

    assert list(client.schedules) == ["revoke-b"]
    assert replaced_by_first == []
    assert [e.schedule_name for e in replaced_by_second] == ["revoke-a"]


def test_a_later_revoke_survives_a_shorter_regrant():
    """The earlier revoke ends access; the later one finds nothing to revoke."""
    client = FakeScheduler()
    longer, shorter = _revoke_event("revoke-long"), _revoke_event("revoke-short")
    _scheduled(client, longer, NOW + timedelta(hours=2))
    _scheduled(client, shorter, NOW)

    with patch.object(schedule, "cfg", MagicMock(schedule_group_name="g")):
        assert schedule.replace_older_revokes(client, shorter, NOW) == []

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
        assert schedule.replace_older_revokes(client, new, NOW + timedelta(hours=1)) == []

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
