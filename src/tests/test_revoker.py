"""Revoker tests: per-invocation Slack token read, loop paths surviving Slack failures,
and how revocations and expiry show on the request message."""

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import botocore.exceptions
import pytest

import config
import entities
import events
import sso

from .fake_dynamodb import FakeTable

PERMALINK = "https://x.slack.com/archives/C1/p1001"


def _slack(history: dict | None = None) -> MagicMock:
    client = MagicMock()
    client.chat_getPermalink.return_value = {"permalink": PERMALINK}
    if history is not None:
        client.conversations_history.return_value = history
    return client


def _ended_dm(text: str) -> dict:
    return {"channel": "U_REQ", "text": f"{text}\n<{PERMALINK}|View request>"}


def _posts(client: MagicMock) -> list[dict]:
    return [c.kwargs for c in client.chat_postMessage.call_args_list]


@pytest.fixture
def revoker():
    sys.modules.pop("revoker", None)
    with patch("boto3.client", return_value=MagicMock()):
        import revoker

        yield revoker
    sys.modules.pop("revoker", None)


GROUPS = [sso.GroupAssignment(group_name="g", group_id="g-1", user_principal_id=u, identity_store_id="d-1") for u in ("u-1", "u-2")]


def _membership_ids(_client, _store, _group, user):  # noqa: ANN001, ANN202
    return {"u-1": "m-1", "u-2": "m-2"}[user]


def _discard_event() -> dict:
    return {"action": "discard_buttons_event", "schedule_name": "s", "time_stamp": "1", "channel_id": "C1"}


def test_lambda_handler_reads_slack_bot_token_per_invocation_in_degrade_mode(revoker):
    with (
        patch.object(revoker.config, "get_slack_secret", side_effect=["xoxb-first", "xoxb-rotated"]) as mock_get_secret,
        patch.object(revoker.slack_sdk, "WebClient") as mock_web_client,
        patch.object(revoker, "handle_discard_buttons_event") as mock_handle,
    ):
        revoker.lambda_handler(_discard_event(), None)
        revoker.lambda_handler(_discard_event(), None)

    assert mock_get_secret.call_count == 2
    mock_get_secret.assert_called_with(revoker.ssm_client, config.SLACK_BOT_TOKEN_PARAMETER_ENV, degrade_on_failure=True)
    assert [c.kwargs["token"] for c in mock_web_client.call_args_list] == ["xoxb-first", "xoxb-rotated"]
    assert mock_handle.call_args.kwargs["slack_client"] is mock_web_client.return_value


def test_account_revocation_loop_continues_after_slack_failure(revoker):
    assignments = [
        sso.AccountAssignment(account_id=account_id, permission_set_arn="ps", principal_id="u", principal_type="USER")
        for account_id in ("111111111111", "222222222222")
    ]
    slack_client = MagicMock()
    slack_client.chat_postMessage.side_effect = [RuntimeError("invalid_auth"), MagicMock()]
    with (
        patch.object(revoker.sso, "get_account_assignment_information", return_value=assignments),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[]),
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(arn="arn:instance")),
        patch.object(revoker.sso, "delete_account_assignment_and_wait_for_result") as mock_delete,
        patch.object(revoker.sso, "describe_permission_set"),
        patch.object(revoker.s3, "log_operation"),
        patch.object(revoker.organizations, "describe_account"),
        patch.object(revoker.slack_helpers, "create_slack_mention_by_principal_id", return_value="@u"),
    ):
        revoker.handle_sso_elevator_scheduled_revocation(
            sso_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=True),
            scheduler_client=MagicMock(),
            org_client=MagicMock(),
            slack_client=slack_client,
            identitystore_client=MagicMock(),
            sweep_audit=revoker.SweepAudit(),
        )

    assert [c.args[1].account_id for c in mock_delete.call_args_list] == ["111111111111", "222222222222"]
    assert slack_client.chat_postMessage.call_count == 2


def test_group_revocation_loop_continues_after_slack_failure(revoker):
    assignments = GROUPS
    slack_client = MagicMock()
    slack_client.chat_postMessage.side_effect = [RuntimeError("invalid_auth"), MagicMock()]
    with (
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[]),
        patch.object(revoker.sso, "get_group_assignments", return_value=assignments),
        patch.object(revoker.sso, "get_group_membership_id", side_effect=_membership_ids),
        patch.object(revoker.sso, "remove_user_from_group") as mock_remove,
        patch.object(revoker.s3, "log_operation"),
        patch.object(revoker.slack_helpers, "create_slack_mention_by_principal_id", return_value="@u"),
    ):
        revoker.handle_sso_elevator_group_scheduled_revocation(
            identitystore_client=MagicMock(),
            sso_client=MagicMock(),
            scheduler_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=True),
            slack_client=slack_client,
            sweep_audit=revoker.SweepAudit(),
        )

    assert [c.args[1] for c in mock_remove.call_args_list] == ["m-1", "m-2"]
    assert slack_client.chat_postMessage.call_count == 2


def test_group_sweep_uses_the_identitystore_client_it_is_passed(revoker):
    """#224: the parameter used to be named apart from the module global, which silently won."""
    assignment = GROUPS[0]
    passed_client = MagicMock()
    passed_client.get_group_membership_id.return_value = {"MembershipId": "m-1"}
    with (
        patch.object(revoker, "identitystore_client", MagicMock()) as global_client,
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[]),
        patch.object(revoker.sso, "get_group_assignments", return_value=[assignment]) as mock_enumerate,
        patch.object(revoker.s3, "log_operation"),
        patch.object(revoker, "slack_notify_user_on_group_access_revoke") as mock_notify,
    ):
        revoker.handle_sso_elevator_group_scheduled_revocation(
            identitystore_client=passed_client,
            sso_client=MagicMock(),
            scheduler_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=True),
            slack_client=MagicMock(),
            sweep_audit=revoker.SweepAudit(),
        )

    assert mock_enumerate.call_args.args[1] is passed_client
    passed_client.delete_group_membership.assert_called_once_with(IdentityStoreId="d-1", MembershipId="m-1")
    assert mock_notify.call_args.kwargs["identitystore_client"] is passed_client
    assert global_client.mock_calls == []


def _sweep(revoker, log_operation, slack_client=None, remove_side_effect=None):  # noqa: ANN001, ANN202
    """Runs one SSOElevatorScheduledRevocation invocation over two group and two account assignments."""
    groups = GROUPS
    accounts = [
        sso.AccountAssignment(account_id=account_id, permission_set_arn="ps", principal_id="u", principal_type="USER")
        for account_id in ("111111111111", "222222222222")
    ]
    with (
        patch.object(revoker.config, "get_slack_secret", return_value="xoxb"),
        patch.object(revoker.slack_sdk, "WebClient", return_value=slack_client or MagicMock()),
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1", arn="arn:instance")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[]),
        patch.object(revoker.sso, "get_group_assignments", return_value=groups),
        patch.object(revoker.sso, "get_group_membership_id", side_effect=_membership_ids),
        patch.object(revoker.sso, "get_account_assignment_information", return_value=accounts),
        patch.object(revoker.sso, "remove_user_from_group", side_effect=remove_side_effect) as mock_remove,
        patch.object(revoker.sso, "delete_account_assignment_and_wait_for_result") as mock_delete,
        patch.object(revoker.sso, "describe_permission_set"),
        patch.object(revoker.s3, "log_operation", log_operation),
        patch.object(revoker, "cfg", MagicMock(post_update_to_slack=False)),
        patch.object(revoker, "logger") as mock_logger,
    ):
        revoker.lambda_handler({"action": "sso_elevator_scheduled_revocation"}, None)
    return MagicMock(remove=mock_remove, delete=mock_delete, logger=mock_logger)


def test_sweep_stops_writing_to_s3_after_the_first_audit_failure_and_still_revokes_everything(revoker):
    """#238: one failed write, then the rest of the run (group then account pass) logs its entries instead."""
    log_operation = MagicMock(side_effect=RuntimeError("s3 down"))

    mocks = _sweep(revoker, log_operation)

    assert [c.args[1] for c in mocks.remove.call_args_list] == ["m-1", "m-2"]
    assert [c.args[1].account_id for c in mocks.delete.call_args_list] == ["111111111111", "222222222222"]
    assert log_operation.call_count == 1
    skipped = [c.kwargs["extra"]["audit_entry"] for c in mocks.logger.warning.call_args_list if "audit_entry" in c.kwargs.get("extra", {})]
    assert [(e["audit_entry_type"], e["operation_type"]) for e in skipped] == [
        ("group", "revoke"),
        ("account", "revoke"),
        ("account", "revoke"),
    ]

    # The breaker lasts one invocation: the next sweep tries S3 again.
    log_operation.reset_mock(side_effect=True)
    _sweep(revoker, log_operation)
    assert log_operation.call_count == 4  # noqa: PLR2004


def test_sweep_stops_writing_to_s3_after_a_slow_write(revoker):
    """A write that succeeds but is slow trips the breaker too, so slow S3 cannot starve the account pass."""
    log_operation = MagicMock()

    with patch.object(revoker, "monotonic", side_effect=[0.0, 2.0]):
        mocks = _sweep(revoker, log_operation)

    assert log_operation.call_count == 1
    assert [c.args[1].account_id for c in mocks.delete.call_args_list] == ["111111111111", "222222222222"]


def test_sweep_skips_a_group_membership_that_is_already_gone(revoker):
    """#244: a membership removed since it was listed is not revoked again and does not skip the account pass."""
    gone = botocore.exceptions.ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DeleteGroupMembership")
    log_operation = MagicMock()

    mocks = _sweep(revoker, log_operation, remove_side_effect=[gone, None])

    assert [c.args[1] for c in mocks.remove.call_args_list] == ["m-1", "m-2"]
    assert [c.args[1].account_id for c in mocks.delete.call_args_list] == ["111111111111", "222222222222"]
    assert [c.kwargs["audit_entry"].audit_entry_type for c in log_operation.call_args_list] == ["group", "account", "account"]


def test_sweep_entries_name_the_revoker_as_their_source(revoker):
    """No request stands behind access the sweep removes, so its entries say "revoker" rather than "NA"."""
    log_operation = MagicMock()

    _sweep(revoker, log_operation)

    assert [c.kwargs["audit_entry"].request_source for c in log_operation.call_args_list] == ["revoker"] * 4


def test_sweep_still_raises_a_real_removal_failure(revoker):
    """Only the audit write is guarded: a failed removal must not read as done."""
    with (
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[]),
        patch.object(
            revoker.sso,
            "get_group_assignments",
            return_value=GROUPS[:1],
        ),
        patch.object(revoker.sso, "get_group_membership_id", return_value="m-1"),
        patch.object(revoker.sso, "remove_user_from_group", side_effect=RuntimeError("AccessDenied")),
        patch.object(revoker.s3, "log_operation") as mock_log,
        pytest.raises(RuntimeError, match="AccessDenied"),
    ):
        revoker.handle_sso_elevator_group_scheduled_revocation(
            identitystore_client=MagicMock(),
            sso_client=MagicMock(),
            scheduler_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=False),
            slack_client=MagicMock(),
            sweep_audit=revoker.SweepAudit(),
        )
    mock_log.assert_not_called()


def _users():  # noqa: ANN202
    return {
        "approver": entities.slack.User(id="U_APP", email="a@x.com", real_name="A"),
        "requester": entities.slack.User(id="U_REQ", email="r@x.com", real_name="R"),
    }


def _revoke_event(**overrides) -> events.RevokeEvent:  # noqa: ANN003
    fields = {
        "schedule_name": "s",
        "user_account_assignment": sso.UserAccountAssignment(
            instance_arn="i", account_id="222222222222", permission_set_arn="ps", user_principal_id="u"
        ),
        "permission_duration": timedelta(minutes=30),
        "channel_id": "C1",
        "message_ts": "100.1",
    }
    return events.RevokeEvent(**(_users() | fields | overrides))


def _group_revoke_event(**overrides) -> events.GroupRevokeEvent:  # noqa: ANN003
    fields = {
        "schedule_name": "s",
        "group_assignment": sso.GroupAssignment(group_name="admins", group_id="g-1", user_principal_id="u", identity_store_id="d-1"),
        "permission_duration": timedelta(hours=1),
        "channel_id": "C1",
        "message_ts": "100.1",
    }
    return events.GroupRevokeEvent(**(_users() | fields | overrides))


APPROVED_MESSAGE = {
    "ts": "100.1",
    "blocks": [
        {"block_id": "title", "type": "section", "text": {"type": "mrkdwn", "text": "old title"}},
        {"block_id": "reason", "type": "section", "text": {"type": "mrkdwn", "text": ">testing revoker"}},
        {"block_id": "status", "type": "context", "elements": [{"type": "mrkdwn", "text": "old status"}]},
        {"block_id": "source", "type": "context", "elements": [{"type": "mrkdwn", "text": "Requested via Slack"}]},
    ],
}


def _revoke_account(revoker, slack_client, revoke_event, post_update_to_slack=True, audit_error=None, exists=True):  # noqa: ANN001, ANN202, PLR0913
    with (
        # A list gives each existence check its own answer.
        patch.object(revoker.sso, "account_assignment_exists", side_effect=exists if isinstance(exists, list) else lambda *_: exists),
        patch.object(revoker.sso, "account_assignment_creation_in_flight", return_value=False),
        patch.object(revoker.sso, "delete_account_assignment_and_wait_for_result", return_value=MagicMock(request_id="r")) as mock_delete,
        patch.object(revoker.sso, "describe_permission_set", return_value=MagicMock()) as mock_ps,
        patch.object(revoker.s3, "log_operation", side_effect=audit_error),
        patch.object(revoker.schedule, "delete_schedule") as mock_delete_schedule,
        patch.object(revoker.organizations, "describe_account", return_value=entities.aws.Account(id="222222222222", name="aft")),
    ):
        mock_ps.return_value.name = "ReadOnly"
        revoker.handle_scheduled_account_assignment_deletion(
            revoke_event=revoke_event,
            sso_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=post_update_to_slack, slack_channel_id="C1"),
            scheduler_client=MagicMock(),
            schedule_create_client=MagicMock(),
            org_client=MagicMock(),
            slack_client=slack_client,
        )
    return SimpleNamespace(delete_schedule=mock_delete_schedule, delete=mock_delete)


# #238: access is already gone when the audit write fails, so the rest of the revocation still runs.
@pytest.mark.parametrize("audit_error", [None, RuntimeError("s3 down")])
def test_scheduled_revocation_ends_its_request_message_and_dms_the_requester(revoker, audit_error):
    """#279: nothing goes in the thread, so its approvers are not notified."""
    slack_client = _slack({"messages": [APPROVED_MESSAGE]})

    mocks = _revoke_account(revoker, slack_client, _revoke_event(), post_update_to_slack=False, audit_error=audit_error)

    mocks.delete_schedule.assert_called_once_with(ANY, "s")
    update = slack_client.chat_update.call_args.kwargs
    assert update["ts"] == "100.1"
    assert update["text"] == ":lock: *Ended · ReadOnly → aft #222222222222 for* <@U_REQ>"
    assert [b["block_id"] for b in update["blocks"]] == ["title", "reason", "status", "source"]
    status = update["blocks"][2]["elements"][0]["text"]
    assert status.startswith("Approved by <@U_APP> · access ended at <!date^")
    assert _posts(slack_client) == [_ended_dm("Access ended: ReadOnly removed from aft #222222222222")]


def test_scheduled_revocation_falls_back_to_a_thread_reply_when_the_dm_fails(revoker):
    slack_client = _slack({"messages": [APPROVED_MESSAGE]})

    def _post(**kwargs) -> None:  # noqa: ANN003
        if kwargs["channel"] == "U_REQ":
            raise RuntimeError("user_disabled")

    slack_client.chat_postMessage.side_effect = _post

    _revoke_account(revoker, slack_client, _revoke_event(), post_update_to_slack=False)

    assert _posts(slack_client)[1:] == [
        {"channel": "C1", "thread_ts": "100.1", "text": "<@U_REQ> Access ended: ReadOnly removed from aft #222222222222"}
    ]


def test_scheduled_revocation_dms_the_requester_when_the_card_update_fails(revoker):
    slack_client = _slack({"messages": [APPROVED_MESSAGE]})
    slack_client.chat_update.side_effect = RuntimeError("ratelimited")

    _revoke_account(revoker, slack_client, _revoke_event())

    assert _posts(slack_client) == [
        _ended_dm("Access ended: ReadOnly removed from aft #222222222222"),
        {"channel": "C1", "text": ":broom: Revoked untracked access · ReadOnly → aft #222222222222 for <@U_REQ>"},
    ]


@pytest.mark.parametrize(
    ("revoke_event", "history"),
    [
        (_revoke_event(channel_id=None, message_ts=None), {"messages": []}),  # scheduled before events carried the request
        (_revoke_event(), {"messages": []}),  # request message deleted
    ],
)
def test_scheduled_revocation_falls_back_to_a_standalone_notice(revoker, revoke_event, history):
    """A deleted request message still gets the requester their DM; an event without one has no request to link."""
    slack_client = _slack(history)

    _revoke_account(revoker, slack_client, revoke_event)

    slack_client.chat_update.assert_not_called()
    dms = [_ended_dm("Access ended: ReadOnly removed from aft #222222222222")] if revoke_event.message_ts else []
    assert _posts(slack_client) == [
        *dms,
        {"channel": "C1", "text": ":broom: Revoked untracked access · ReadOnly → aft #222222222222 for <@U_REQ>"},
    ]


@pytest.mark.parametrize(
    ("revoke_event", "request_source"),
    [
        (_revoke_event(request_source="cli"), "cli"),
        (_revoke_event(request_source="slack"), "slack"),
        (_revoke_event(), "NA"),  # scheduled before events carried the source
    ],
)
def test_scheduled_revocation_audits_the_source_of_its_request(revoker, revoke_event, request_source):
    with patch.object(revoker.s3, "log_operation_best_effort") as mock_log:
        _revoke_account(revoker, MagicMock(), revoke_event, post_update_to_slack=False)

    assert mock_log.call_args.args[0].request_source == request_source


def test_scheduled_revocation_of_a_cli_grant_audits_cli_from_the_schedule_payload(revoker):
    """End to end: the payload create_revoke_schedule writes is what the revoker records."""
    client = MagicMock()
    revoker.schedule.create_revoke_schedule(client, _revoke_event(request_source="cli"), revoker.schedule.revoke_ends_at(timedelta(0)))
    payload = json.loads(client.create_schedule.call_args.kwargs["Target"]["Input"])
    parsed = revoker.Event.model_validate(payload).root

    with patch.object(revoker.s3, "log_operation_best_effort") as mock_log:
        _revoke_account(revoker, MagicMock(), parsed.revoke_event, post_update_to_slack=False)

    assert mock_log.call_args.args[0].request_source == "cli"


def test_scheduled_revocation_never_fails_on_slack_errors(revoker):
    slack_client = MagicMock()
    slack_client.conversations_history.side_effect = RuntimeError("invalid_auth")
    slack_client.chat_postMessage.side_effect = RuntimeError("invalid_auth")

    _revoke_account(revoker, slack_client, _revoke_event())  # must not raise


@pytest.mark.parametrize("audit_error", [None, RuntimeError("s3 down")])
def test_scheduled_group_revocation_ends_its_request_message(revoker, audit_error):
    slack_client = _slack({"messages": [APPROVED_MESSAGE]})
    with (
        patch.object(revoker.sso, "get_group_membership_id", return_value="m-1"),
        patch.object(revoker.sso, "remove_user_from_group") as mock_remove,
        patch.object(revoker.s3, "log_operation", side_effect=audit_error) as mock_log_operation,
        patch.object(revoker.schedule, "delete_schedule") as mock_delete_schedule,
    ):
        revoker.handle_scheduled_group_assignment_deletion(
            group_revoke_event=_group_revoke_event(),
            cfg=MagicMock(post_update_to_slack=True, slack_channel_id="C1"),
            scheduler_client=MagicMock(),
            slack_client=slack_client,
            identitystore_client=MagicMock(),
        )

    mock_delete_schedule.assert_called_once_with(ANY, "s")
    assert mock_remove.call_args.args[1] == "m-1"
    assert mock_log_operation.call_args.kwargs["audit_entry"].request_source == "slack"
    assert slack_client.chat_update.call_args.kwargs["text"] == ":lock: *Ended · group admins for* <@U_REQ>"
    assert _posts(slack_client) == [_ended_dm("Access ended: removed from group admins")]


def test_scheduled_group_revocation_reraises_other_membership_errors(revoker):
    denied = botocore.exceptions.ClientError({"Error": {"Code": "AccessDeniedException"}}, "DeleteGroupMembership")
    with (
        patch.object(revoker.sso, "get_group_membership_id", return_value="m-1"),
        patch.object(revoker.sso, "remove_user_from_group", side_effect=denied),
        patch.object(revoker.schedule, "delete_schedule") as mock_delete,
        pytest.raises(botocore.exceptions.ClientError),
    ):
        revoker.handle_scheduled_group_assignment_deletion(
            group_revoke_event=_group_revoke_event(),
            cfg=MagicMock(),
            scheduler_client=MagicMock(),
            slack_client=MagicMock(),
            identitystore_client=MagicMock(),
        )

    mock_delete.assert_not_called()


def test_discard_buttons_event_expires_a_pending_request(revoker):
    import slack_helpers

    request = slack_helpers.RequestForAccess(
        permission_set_name="ReadOnly",
        account_id="222222222222",
        account_name="aft",
        reason="testing",
        requester_slack_id="U_REQ",
        permission_duration=timedelta(minutes=30),
    )
    _, blocks = slack_helpers.build_request_message(slack_helpers.RequestCard.for_request(request), slack_helpers.RequestState.pending())
    slack_client = MagicMock()
    slack_client.conversations_history.return_value = {"messages": [{"ts": "1", "blocks": blocks}]}

    with patch.object(revoker.schedule, "delete_schedule"), patch.object(revoker.s3, "log_operation"):
        revoker.handle_discard_buttons_event(
            event=events.DiscardButtonsEvent(**_discard_event()), slack_client=slack_client, scheduler_client=MagicMock()
        )

    update = slack_client.chat_update.call_args.kwargs
    assert update["text"] == ":hourglass: *Expired · ReadOnly → aft #222222222222 for* <@U_REQ>"
    assert [b["block_id"] for b in update["blocks"]] == ["title", "reason", "status", "source"]
    assert update["blocks"][2]["elements"][0]["text"] == "No decision within 8 hours"


def test_discard_buttons_event_strips_a_pre_upgrade_request(revoker):
    old_blocks = [{"block_id": "content", "fields": []}, {"block_id": "buttons", "elements": [{"value": "approve"}]}]
    slack_client = MagicMock()
    slack_client.conversations_history.return_value = {"messages": [{"ts": "1", "text": "old", "blocks": old_blocks}]}

    with patch.object(revoker.schedule, "delete_schedule"):
        revoker.handle_discard_buttons_event(
            event=events.DiscardButtonsEvent(**_discard_event()), slack_client=slack_client, scheduler_client=MagicMock()
        )

    assert [b["block_id"] for b in slack_client.chat_update.call_args.kwargs["blocks"]] == ["content"]


def test_approvers_renotification_skips_a_message_without_blocks(revoker):
    slack_client = MagicMock()
    slack_client.conversations_history.return_value = {"messages": [{"ts": "1", "text": "plain"}]}
    event = events.ApproverNotificationEvent(
        action="approvers_renotification", schedule_name="s", time_stamp="1", channel_id="C1", time_to_wait_in_seconds=60
    )

    with (
        patch.object(revoker.click_lock, "is_decided", return_value=False),
        patch.object(revoker.schedule, "delete_schedule"),
        patch.object(revoker.schedule, "schedule_approver_notification_event") as mock_next,
    ):
        revoker.handle_approvers_renotification_event(event=event, slack_client=slack_client, scheduler_client=MagicMock())

    slack_client.chat_postMessage.assert_not_called()
    mock_next.assert_not_called()


def _remind(revoker, slack_client: MagicMock, table: FakeTable) -> SimpleNamespace:  # noqa: ANN001
    event = events.ApproverNotificationEvent(
        action="approvers_renotification", schedule_name="s", time_stamp="1", channel_id="C1", time_to_wait_in_seconds=60
    )
    with (
        patch.object(revoker.click_lock, "dynamodb", table),
        patch.object(revoker.schedule, "delete_schedule") as mock_delete,
        patch.object(revoker.schedule, "schedule_approver_notification_event") as mock_next,
    ):
        revoker.handle_approvers_renotification_event(event=event, slack_client=slack_client, scheduler_client=MagicMock())
    return SimpleNamespace(delete_schedule=mock_delete, next=mock_next)


@pytest.mark.parametrize(("phase", "reminds"), [(None, True), ("claimed", True), ("granting", False), ("done", False)])
def test_approvers_renotification_checks_the_click_lock(revoker, phase, reminds):
    """#279: a card whose update failed after a decision still shows its buttons; the lock stops the reminder.
    A claim alone can be abandoned and taken again, so it still reminds."""
    table = FakeTable()
    if phase:
        table.items["request#C1#1"] = {"pk": {"S": "request#C1#1"}, "phase": {"S": phase}}
    slack_client = _slack({"messages": [_pending_request_message(revoker, group=False)]})

    run = _remind(revoker, slack_client, table)

    assert table.gets[0]["ConsistentRead"] is True
    run.delete_schedule.assert_called_once_with(ANY, "s")
    if reminds:
        (post,) = _posts(slack_client)
        assert post["thread_ts"] == "1"
        assert post["text"].startswith("The request is still awaiting approval.")
        run.next.assert_called_once()
    else:
        slack_client.chat_postMessage.assert_not_called()
        run.next.assert_not_called()


def test_approvers_renotification_keeps_its_schedule_when_the_click_lock_cannot_be_read(revoker):
    """The error is raised for the async retry, so the schedule must still be there."""
    table = FakeTable()
    table.get_item = MagicMock(side_effect=botocore.exceptions.ClientError({"Error": {"Code": "InternalServerError"}}, "GetItem"))
    slack_client = _slack({"messages": [_pending_request_message(revoker, group=False)]})

    with (
        patch.object(revoker.schedule, "delete_schedule") as mock_delete,
        patch.object(revoker.logger, "exception") as log,
        pytest.raises(botocore.exceptions.ClientError),
    ):
        _remind(revoker, slack_client, table)

    log.assert_called_once()
    mock_delete.assert_not_called()
    slack_client.chat_postMessage.assert_not_called()


def _pending_request_message(revoker, group: bool) -> dict:  # noqa: ANN001
    sh = revoker.slack_helpers
    if group:
        request = sh.RequestForGroupAccess(
            group_id="g-1234", group_name="Admins", reason="need access", requester_slack_id="U_REQ", permission_duration=timedelta(hours=2)
        )
    else:
        request = sh.RequestForAccess(
            permission_set_name="Admin",
            account_id="111111111111",
            account_name="Prod",
            reason="need access",
            requester_slack_id="U_REQ",
            permission_duration=timedelta(hours=2),
            request_source="cli",
            verified_arn="arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin/req",
        )
    _, blocks = sh.build_request_message(sh.RequestCard.for_request(request), sh.RequestState.pending())
    return {"ts": "1", "blocks": blocks}


def _expire(revoker, message: dict, slack_client: MagicMock) -> None:  # noqa: ANN001
    event = revoker.DiscardButtonsEvent.model_validate(_discard_event())
    with (
        patch.object(revoker.slack_helpers, "get_message_from_timestamp", return_value=message),
        patch.object(revoker.schedule, "delete_schedule"),
    ):
        revoker.handle_discard_buttons_event(event=event, slack_client=slack_client, scheduler_client=MagicMock())


@pytest.mark.parametrize("group", [False, True])
def test_expired_request_writes_one_declined_expired_entry(revoker, group):
    slack_client = MagicMock()
    slack_client.users_info.return_value = MagicMock(
        data={"user": {"id": "U_REQ", "real_name": "Req", "profile": {"email": "req@example.com"}}}
    )
    with patch.object(revoker.s3, "log_operation") as mock_log_operation:
        _expire(revoker, _pending_request_message(revoker, group), slack_client)

    slack_client.chat_update.assert_called_once()
    mock_log_operation.assert_called_once()
    entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert (entry.operation_type, entry.decision_reason) == ("declined", "Expired")
    assert (entry.approver_slack_id, entry.approver_email) == ("NA", "NA")
    assert (entry.requester_slack_id, entry.requester_email) == ("U_REQ", "req@example.com")
    assert entry.permission_duration == timedelta(hours=2)
    if group:
        assert (entry.audit_entry_type, entry.group_id, entry.group_name) == ("group", "g-1234", "Admins")
        assert entry.request_source == "slack"
    else:
        assert (entry.audit_entry_type, entry.account_id, entry.role_name) == ("account", "111111111111", "Admin")
        assert entry.request_source == "cli"
        assert entry.verified_arn == "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin/req"


def test_expired_request_audit_uses_na_email_when_requester_lookup_fails(revoker):
    slack_client = MagicMock()
    slack_client.users_info.side_effect = RuntimeError("user_not_found")
    with patch.object(revoker.s3, "log_operation") as mock_log_operation:
        _expire(revoker, _pending_request_message(revoker, group=False), slack_client)

    assert mock_log_operation.call_args.kwargs["audit_entry"].requester_email == "NA"


def test_expired_request_audit_failure_does_not_block_button_removal(revoker):
    slack_client = MagicMock()
    with patch.object(revoker.s3, "log_operation", side_effect=RuntimeError("s3 down")):
        _expire(revoker, _pending_request_message(revoker, group=False), slack_client)

    slack_client.chat_update.assert_called_once()


def test_already_decided_request_writes_no_expired_entry(revoker):
    message = _pending_request_message(revoker, group=False)
    message["blocks"] = [b for b in message["blocks"] if b["block_id"] != "buttons"]
    slack_client = MagicMock()
    with patch.object(revoker.s3, "log_operation") as mock_log_operation:
        _expire(revoker, message, slack_client)

    slack_client.chat_update.assert_not_called()
    mock_log_operation.assert_not_called()


def test_pre_upgrade_request_writes_no_expired_entry(revoker):
    """Its buttons carry no request to audit; they are only stripped."""
    message = {"ts": "1", "text": "old", "blocks": [{"block_id": "buttons", "elements": [{"value": "approve"}]}]}
    slack_client = MagicMock()
    with patch.object(revoker.s3, "log_operation") as mock_log_operation:
        _expire(revoker, message, slack_client)

    slack_client.chat_update.assert_called_once()
    mock_log_operation.assert_not_called()


# ---------------------------------------------------------------------------
# Nightly pruning of old requester versions (SnapStart bills each one)
# ---------------------------------------------------------------------------


class _ResourceConflict(Exception):
    pass


class _ResourceNotFound(Exception):
    pass


def _lambda_client(live: int, states: dict[int, str], delete_errors: dict[int, Exception] | None = None) -> MagicMock:
    """A Lambda client whose alias points at live and whose versions have the given states."""
    client = MagicMock()
    client.exceptions.ResourceConflictException = _ResourceConflict
    client.exceptions.ResourceNotFoundException = _ResourceNotFound
    client.get_alias.return_value = {"FunctionVersion": str(live)}
    versions = [{"Version": "$LATEST"}] + [{"Version": str(v)} for v in sorted(states)]
    client.get_paginator.return_value.paginate.return_value = [{"Versions": versions[:3]}, {"Versions": versions[3:]}]
    client.get_function_configuration.side_effect = lambda FunctionName, Qualifier: {"State": states[int(Qualifier)]}  # noqa: ARG005, N803

    def _delete(FunctionName, Qualifier):  # noqa: ARG001, N803
        if error := (delete_errors or {}).get(int(Qualifier)):
            raise error

    client.delete_function.side_effect = _delete
    return client


def _deleted(client: MagicMock) -> list[int]:
    return [int(c.kwargs["Qualifier"]) for c in client.delete_function.call_args_list]


def test_prune_keeps_live_and_the_previous_version_and_nothing_above_live(revoker):
    client = _lambda_client(live=5, states=dict.fromkeys(range(1, 8), "Active"))
    revoker.prune_requester_versions(client, "requester", "live")
    client.get_alias.assert_called_once_with(FunctionName="requester", Name="live")
    assert sorted(_deleted(client)) == [1, 2, 3]


def test_prune_skips_a_failed_version_when_choosing_the_rollback(revoker):
    # live 10 -> failed publish 11 -> live 12: 10 is still the rollback target.
    states = dict.fromkeys(range(1, 13), "Active") | {11: "Failed"}
    client = _lambda_client(live=12, states=states)
    revoker.prune_requester_versions(client, "requester", "live")
    assert sorted(_deleted(client)) == list(range(1, 10))


def test_prune_deletes_nothing_without_an_active_version_below_live(revoker):
    client = _lambda_client(live=3, states={1: "Failed", 2: "Failed", 3: "Active"})
    revoker.prune_requester_versions(client, "requester", "live")
    client.delete_function.assert_not_called()


def test_prune_deletes_nothing_when_live_is_the_only_version(revoker):
    client = _lambda_client(live=1, states={1: "Active"})
    revoker.prune_requester_versions(client, "requester", "live")
    client.delete_function.assert_not_called()


def test_prune_skips_conflicting_and_missing_versions(revoker):
    errors = {1: _ResourceConflict("alias points here"), 2: _ResourceNotFound("gone")}
    client = _lambda_client(live=5, states=dict.fromkeys(range(1, 6), "Active"), delete_errors=errors)
    revoker.prune_requester_versions(client, "requester", "live")
    assert _deleted(client) == [3, 2, 1]


@pytest.mark.parametrize(("function_name", "alias_name"), [("", "live"), ("requester", "")])
def test_prune_is_off_without_a_requester_name_or_alias(revoker, function_name, alias_name):
    client = MagicMock()
    revoker.prune_requester_versions(client, function_name, alias_name)
    client.get_alias.assert_not_called()


def test_nightly_run_prunes_after_both_revocation_passes(revoker):
    calls = MagicMock()
    with (
        patch.object(revoker.config, "get_slack_secret", return_value="xoxb"),
        patch.object(revoker, "handle_sso_elevator_group_scheduled_revocation", calls.groups),
        patch.object(revoker, "handle_sso_elevator_scheduled_revocation", calls.accounts),
        patch.object(revoker, "prune_requester_versions", calls.prune),
    ):
        revoker.lambda_handler({"action": "sso_elevator_scheduled_revocation"}, None)
    assert [c[0] for c in calls.mock_calls] == ["groups", "accounts", "prune"]
    assert calls.prune.call_args.args == (revoker.lambda_client, revoker.cfg.requester_function_name, revoker.cfg.requester_alias_name)


def test_nightly_run_survives_a_pruning_failure(revoker):
    with (
        patch.object(revoker.config, "get_slack_secret", return_value="xoxb"),
        patch.object(revoker, "handle_sso_elevator_group_scheduled_revocation"),
        patch.object(revoker, "handle_sso_elevator_scheduled_revocation") as accounts,
        patch.object(revoker, "prune_requester_versions", side_effect=RuntimeError("AccessDenied")),
        patch.object(revoker.logger, "exception") as log_exception,
    ):
        assert revoker.lambda_handler({"action": "sso_elevator_scheduled_revocation"}, None) is None
    accounts.assert_called_once()
    assert "AccessDenied" in log_exception.call_args.args[0]


# ---------------------------------------------------------------------------
# Revoking access that is not there, or not finished
# ---------------------------------------------------------------------------


def _request_message(state_word: str) -> dict:
    """A request message in one state, as build_request_message renders it."""
    import slack_helpers

    request = slack_helpers.RequestForAccess(
        permission_set_name="ReadOnly",
        account_id="222222222222",
        account_name="aft",
        reason="testing revoker",
        requester_slack_id="U_REQ",
        permission_duration=timedelta(minutes=30),
    )
    card = slack_helpers.RequestCard.for_request(request)
    state = {
        "Approved": slack_helpers.RequestState.approved("Approved by <@U_APP>", slack_helpers.datetime.datetime.now(), auto=False),
        "Failed": slack_helpers.RequestState.failed_with("Granting access failed"),
        "Unconfirmed": slack_helpers.RequestState.unconfirmed("Approved by <@U_APP>", slack_helpers.datetime.datetime.now()),
    }[state_word]
    _, blocks = slack_helpers.build_request_message(card, state)
    return {"ts": "100.1", "blocks": blocks}


def test_revoke_rechecks_for_a_creation_that_finished_between_the_two_checks(revoker):
    """Not found, then nothing in flight: the creation may have just finished, so the access is looked up again."""
    slack_client = MagicMock()
    slack_client.conversations_history.return_value = {"messages": [APPROVED_MESSAGE]}
    mocks = _revoke_account(revoker, slack_client, _revoke_event(), post_update_to_slack=False, exists=[False, True])

    mocks.delete.assert_called_once()
    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":lock: *Ended")


def _run_revoke(revoker, revoke_event, slack_client, exists, in_flight):  # noqa: ANN001, ANN202
    """One revoker run against live state: exists and in_flight answer the existence and in-flight checks."""
    slack_client.conversations_history.return_value = {"messages": [APPROVED_MESSAGE]}
    with (
        patch.object(revoker.sso, "account_assignment_exists", return_value=exists),
        patch.object(revoker.sso, "account_assignment_creation_in_flight", return_value=in_flight),
        patch.object(revoker.sso, "delete_account_assignment_and_wait_for_result", return_value=MagicMock(request_id="r")) as mock_delete,
        patch.object(revoker.sso, "describe_permission_set", return_value=MagicMock()) as mock_ps,
        patch.object(revoker.s3, "log_operation_best_effort") as mock_log,
        patch.object(revoker.schedule, "delete_schedule") as mock_delete_schedule,
        patch.object(revoker.organizations, "describe_account", return_value=entities.aws.Account(id="222222222222", name="aft")),
    ):
        mock_ps.return_value.name = "ReadOnly"
        create_client = MagicMock()
        revoker.handle_scheduled_account_assignment_deletion(
            revoke_event=revoke_event,
            sso_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=False),
            scheduler_client=MagicMock(),
            schedule_create_client=create_client,
            org_client=MagicMock(),
            slack_client=slack_client,
        )
    return SimpleNamespace(create=create_client.create_schedule, delete=mock_delete, delete_schedule=mock_delete_schedule, log=mock_log)


def _rescheduled_event(create_schedule: MagicMock) -> events.RevokeEvent:
    (call,) = create_schedule.call_args_list
    target = json.loads(call.kwargs["Target"]["Input"])
    assert target["action"] == "event_bridge_revoke"
    return events.RevokeEvent.model_validate_json(target["revoke_event"])


def test_revoke_reschedules_while_a_creation_is_still_in_flight(revoker):
    """Provisioning can outlast the async retries, so the revoke checks again in 5 minutes instead of raising."""
    slack_client = MagicMock()
    before = datetime.now(timezone.utc)

    run = _run_revoke(revoker, _revoke_event(), slack_client, exists=False, in_flight=True)

    kwargs = run.create.call_args.kwargs
    at = datetime.fromisoformat(kwargs["ScheduleExpression"][3:-1]).replace(tzinfo=timezone.utc)
    assert before + timedelta(minutes=5) - timedelta(seconds=1) <= at <= datetime.now(timezone.utc) + timedelta(minutes=5)
    again = _rescheduled_event(run.create)
    assert again.schedule_name == kwargs["Name"] != "s"
    assert again.model_dump(exclude={"schedule_name"}) == _revoke_event().model_dump(exclude={"schedule_name"})
    run.delete.assert_not_called()
    run.delete_schedule.assert_not_called()
    run.log.assert_not_called()
    slack_client.chat_update.assert_not_called()
    slack_client.chat_postMessage.assert_not_called()


def test_rescheduled_revoke_deletes_the_access_once_the_creation_succeeded(revoker):
    first = _run_revoke(revoker, _revoke_event(), MagicMock(), exists=False, in_flight=True)
    again = _rescheduled_event(first.create)

    slack_client = MagicMock()
    second = _run_revoke(revoker, again, slack_client, exists=True, in_flight=False)

    second.delete.assert_called_once()
    second.create.assert_not_called()
    second.delete_schedule.assert_called_once_with(ANY, again.schedule_name)
    assert second.log.call_args.args[0].error_message is None
    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":lock: *Ended")


def test_rescheduled_revoke_finds_nothing_once_the_creation_failed(revoker):
    first = _run_revoke(revoker, _revoke_event(), MagicMock(), exists=False, in_flight=True)
    again = _rescheduled_event(first.create)

    second = _run_revoke(revoker, again, MagicMock(), exists=False, in_flight=False)

    second.delete.assert_not_called()
    second.create.assert_not_called()
    second.delete_schedule.assert_called_once_with(ANY, again.schedule_name)
    assert second.log.call_args.args[0].error_message == "assignment not found at revoke time"


@pytest.mark.parametrize(("state_word", "ends"), [("Approved", True), ("Failed", False), ("Unconfirmed", False)])
def test_revoke_of_absent_access_audits_it_and_ends_only_an_approved_request(revoker, state_word, ends):
    slack_client = _slack({"messages": [_request_message(state_word)]})

    with patch.object(revoker.s3, "log_operation_best_effort") as mock_log:
        mocks = _revoke_account(revoker, slack_client, _revoke_event(), exists=False)

    mocks.delete.assert_not_called()
    mocks.delete_schedule.assert_called_once_with(ANY, "s")
    entry = mock_log.call_args.args[0]
    assert (entry.operation_type, entry.error_message, entry.request_id) == ("revoke", "assignment not found at revoke time", "NA")
    if ends:
        assert slack_client.chat_update.call_args.kwargs["text"].startswith(":lock: *Ended")
        assert _posts(slack_client) == [
            _ended_dm("Access ended: ReadOnly removed from aft #222222222222 (it was already gone at revoke time)")
        ]
    else:
        slack_client.chat_update.assert_not_called()
        assert _posts(slack_client) == [
            {"channel": "C1", "thread_ts": "100.1", "text": "Nothing to revoke: the access was not found at revoke time."}
        ]


def test_group_revoke_of_absent_membership_audits_it_and_deletes_its_schedule(revoker):
    """The membership is resolved at revoke time; a failed request keeps its state and gets a thread reply."""
    slack_client = MagicMock()
    slack_client.conversations_history.return_value = {"messages": [_request_message("Failed")]}
    with (
        patch.object(revoker.sso, "get_group_membership_id", return_value=None),
        patch.object(revoker.sso, "remove_user_from_group") as mock_remove,
        patch.object(revoker.s3, "log_operation") as mock_log,
        patch.object(revoker.schedule, "delete_schedule") as mock_delete,
    ):
        revoker.handle_scheduled_group_assignment_deletion(
            group_revoke_event=_group_revoke_event(),
            cfg=MagicMock(post_update_to_slack=True, slack_channel_id="C1"),
            scheduler_client=MagicMock(),
            slack_client=slack_client,
            identitystore_client=MagicMock(),
        )

    mock_remove.assert_not_called()
    mock_delete.assert_called_once_with(ANY, "s")
    assert mock_log.call_args.kwargs["audit_entry"].error_message == "assignment not found at revoke time"
    slack_client.chat_update.assert_not_called()
    slack_client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts="100.1", text="Nothing to revoke: the access was not found at revoke time."
    )


def test_revoke_whose_deletion_is_still_in_progress_at_the_deadline_raises(revoker, monkeypatch):
    """The schedule stays and the card does not say Access ended; the async retries run the event again."""
    monkeypatch.setattr(revoker.sso.time, "sleep", lambda _: None)
    revoker.sso.start_deadline(None)
    sso_client = MagicMock()
    in_progress = {"Status": "IN_PROGRESS", "RequestId": "r", "TargetId": "222222222222", "TargetType": "AWS_ACCOUNT"}
    in_progress |= {"PermissionSetArn": "ps", "PrincipalType": "USER", "PrincipalId": "u"}
    sso_client.delete_account_assignment.return_value = {"AccountAssignmentDeletionStatus": in_progress}
    sso_client.describe_account_assignment_deletion_status.return_value = {"AccountAssignmentDeletionStatus": in_progress}
    slack_client = MagicMock()
    with (
        patch.object(revoker.sso, "account_assignment_exists", return_value=True),
        patch.object(revoker.schedule, "delete_schedule") as mock_delete_schedule,
        patch.object(revoker.s3, "log_operation") as mock_log,
        pytest.raises(revoker.sso.errors.AccountAssignmentError),
    ):
        revoker.handle_scheduled_account_assignment_deletion(
            revoke_event=_revoke_event(),
            sso_client=sso_client,
            cfg=MagicMock(),
            scheduler_client=MagicMock(),
            schedule_create_client=MagicMock(),
            org_client=MagicMock(),
            slack_client=slack_client,
        )

    mock_delete_schedule.assert_not_called()
    mock_log.assert_not_called()
    slack_client.chat_update.assert_not_called()


def test_lambda_handler_sets_the_deadline_from_its_context(revoker):
    with (
        patch.object(revoker.config, "get_slack_secret", return_value="xoxb"),
        patch.object(revoker.slack_sdk, "WebClient"),
        patch.object(
            revoker, "handle_discard_buttons_event", side_effect=lambda **_: setattr(revoker, "_seen", revoker.sso.seconds_left())
        ),
    ):
        revoker.lambda_handler(_discard_event(), MagicMock(get_remaining_time_in_millis=lambda: 600_000))

    assert 539 < revoker._seen <= 540  # noqa: PLR2004


def _scheduled_group_revoke(user: str) -> events.ScheduledGroupRevokeEvent:
    assignment = sso.GroupAssignment(group_name="renamed since", group_id="g-1", user_principal_id=user, identity_store_id="d-1")
    return events.ScheduledGroupRevokeEvent(
        action="event_bridge_group_revoke", revoke_event=_group_revoke_event(group_assignment=assignment)
    )


def test_sweep_keeps_a_membership_a_new_style_event_covers(revoker):
    """Matching is group + user: the event carries no membership_id, and the group may have been renamed."""
    with (
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[_scheduled_group_revoke("u-1")]),
        patch.object(revoker.sso, "get_group_assignments", return_value=GROUPS),
        patch.object(revoker.sso, "get_group_membership_id", side_effect=_membership_ids),
        patch.object(revoker.sso, "remove_user_from_group") as mock_remove,
        patch.object(revoker.s3, "log_operation"),
    ):
        revoker.handle_sso_elevator_group_scheduled_revocation(
            identitystore_client=MagicMock(),
            sso_client=MagicMock(),
            scheduler_client=MagicMock(),
            cfg=MagicMock(post_update_to_slack=False),
            slack_client=MagicMock(),
            sweep_audit=revoker.SweepAudit(),
        )

    assert [c.args[1] for c in mock_remove.call_args_list] == ["m-2"]


def test_inconsistency_check_flags_only_memberships_no_new_style_event_covers(revoker):
    slack_client = MagicMock()
    with (
        patch.object(revoker.sso, "describe_sso_instance", return_value=MagicMock(identity_store_id="d-1")),
        patch.object(revoker.schedule, "get_scheduled_events", return_value=[_scheduled_group_revoke("u-1")]),
        patch.object(revoker.sso, "get_group_assignments", return_value=GROUPS),
        patch.object(revoker.slack_helpers, "create_slack_mention_by_principal_id", side_effect=lambda sso_user_id, **_: sso_user_id),
        patch.object(revoker.schedule, "get_event_bridge_rule"),
        patch.object(revoker.schedule, "check_rule_expression_and_get_next_run", return_value="rate(1 day)"),
    ):
        revoker.check_on_groups_inconsistency(
            identitystore_client=MagicMock(),
            sso_client=MagicMock(),
            scheduler_client=MagicMock(),
            events_client=MagicMock(),
            cfg=MagicMock(slack_channel_id="C1"),
            slack_client=slack_client,
        )

    (posted,) = [c.kwargs["text"] for c in slack_client.chat_postMessage.call_args_list]
    assert "for user u-2" in posted
