"""Tests for group requests: submission (group.handle_request_for_group_access_submittion)
and the Approve/Discard click main.handle_button_click routes here by the request's kind."""

import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import access_control
import entities

from .fake_dynamodb import FakeTable
from .slack_calls import dms_to, ephemerals, thread_replies

REQUESTER = entities.slack.User(id="U_REQ", email="requester@example.com", real_name="Requester")
APPROVER_1 = entities.slack.User(id="U_APP1", email="approver1@example.com", real_name="Approver One")
APPROVER_2 = entities.slack.User(id="U_APP2", email="approver2@example.com", real_name="Approver Two")
GROUP = entities.aws.SSOGroup(name="TestGroup", id="g-1234", description="test", identity_store_id="d-1234")


def _granted(**_kwargs) -> access_control.GrantResult:  # noqa: ANN003
    return access_control.GrantResult(ends_at=datetime.now(timezone.utc) + timedelta(hours=1))


def _decision(reason: access_control.DecisionReason, grant: bool = False, approvers=frozenset()):  # noqa: ANN001, ANN202
    return access_control.AccessRequestDecision(grant=grant, reason=reason, based_on_statements=frozenset(), approvers=approvers)


@pytest.fixture
def slack_client():
    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "1234567890.123456"}
    client.conversations_members.return_value = MagicMock(data={"members": [REQUESTER.id]})
    # The clicked request message as Slack has it, still pending; a click that holds the request reads it.
    client.conversations_history.return_value = {
        "messages": [{"ts": "1234567890.123456", "blocks": [{"block_id": "buttons", "type": "actions", "elements": []}]}]
    }
    return client


@pytest.fixture
def group_module():
    sys.modules.pop("group", None)
    sys.modules.pop("click_lock", None)
    with (
        patch.dict("sys.modules", {}),
        patch("boto3._get_default_session") as mock_session,
        patch("sso.describe_sso_instance", return_value=MagicMock(identity_store_id="d-1234")),
    ):
        mock_session.return_value.client.return_value = MagicMock()
        import group

        # Every click takes the lock; a MagicMock table would let any click win.
        with patch.object(group.click_lock, "dynamodb", FakeTable()):
            yield group
    sys.modules.pop("group", None)


# The unpatched function, for tests that need its audit writes rather than a stand-in.
REAL_EXECUTE = access_control.execute_decision_on_group_request


def _submit(group_module, client, decision, approvers=([], []), execute=None, reason="need access", group=GROUP):  # noqa: ANN001, ANN202, PLR0913
    sh = group_module.slack_helpers
    request = sh.RequestForGroupAccess(
        group_id=GROUP.id, reason=reason, requester_slack_id=REQUESTER.id, permission_duration=timedelta(hours=1)
    )
    with (
        patch.object(sh.RequestForGroupAccessView, "parse", return_value=request),
        patch.object(sh, "get_user", return_value=REQUESTER),
        patch.object(sh, "find_approvers_in_slack", return_value=approvers) as mock_find,
        patch.object(group_module.sso, "describe_group", return_value=group) as mock_describe_group,
        patch.object(group_module.sso, "get_user_principal_id_by_email", return_value=("p-1", False)),
        patch.object(group_module.access_control, "make_decision_on_access_request", return_value=decision) as mock_decide,
        patch.object(group_module.access_control, "get_requester_group_ids_if_needed", return_value=frozenset()),
        patch.object(group_module.access_control, "execute_decision_on_group_request", side_effect=execute or _granted) as mock_exec,
        patch.object(group_module, "schedule") as mock_schedule,
    ):
        group_module.handle_request_for_group_access_submittion(body={}, ack=MagicMock(), client=client, context=MagicMock())
    return MagicMock(find=mock_find, describe_group=mock_describe_group, decide=mock_decide, execute=mock_exec, schedule=mock_schedule)


def test_requires_approval_all_approvers_found(group_module, slack_client):
    decision = _decision(
        access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "approver2@example.com"])
    )

    mocks = _submit(group_module, slack_client, decision, approvers=([APPROVER_1, APPROVER_2], []))

    mocks.find.assert_called_once_with(slack_client, decision.approvers)
    posted = slack_client.chat_postMessage.call_args_list[0].kwargs
    assert posted["text"] == ":closed_lock_with_key: *Pending · group TestGroup for* <@U_REQ> *for 1 hour*"
    assert any(b["block_id"] == "buttons" for b in posted["blocks"])
    assert thread_replies(slack_client) == ["<@U_APP1> <@U_APP2>: waiting for your approval"]
    mocks.schedule.schedule_discard_buttons_event.assert_called_once()


def test_requires_approval_without_approver_mentions(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com"]))
    sh = group_module.slack_helpers

    with patch.object(sh, "cfg", sh.cfg.model_copy(update={"mention_approvers": False})):
        mocks = _submit(group_module, slack_client, decision, approvers=([APPROVER_1], []))

    mocks.find.assert_called_once_with(slack_client, decision.approvers)
    posted = slack_client.chat_postMessage.call_args_list[0].kwargs
    assert posted["text"].startswith(":closed_lock_with_key: *Pending · group TestGroup")
    assert any(b["block_id"] == "buttons" for b in posted["blocks"])
    assert thread_replies(slack_client) == []
    mocks.schedule.schedule_discard_buttons_event.assert_called_once()


def test_requires_approval_without_approver_mentions_notes_missing_approvers(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "gone@example.com"]))
    sh = group_module.slack_helpers

    with patch.object(sh, "cfg", sh.cfg.model_copy(update={"mention_approvers": False})):
        _submit(group_module, slack_client, decision, approvers=([APPROVER_1], ["gone@example.com"]))

    reply = thread_replies(slack_client)[0]
    assert reply.startswith("Note: some approvers (gone@example.com) could not be found in Slack.")
    assert "<@" not in reply


def test_requires_approval_without_approver_mentions_still_fails_when_no_approvers_found(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["gone@example.com"]))
    sh = group_module.slack_helpers

    with patch.object(sh, "cfg", sh.cfg.model_copy(update={"mention_approvers": False})):
        mocks = _submit(group_module, slack_client, decision, approvers=([], ["gone@example.com"]))

    posted = slack_client.chat_postMessage.call_args_list[0].kwargs
    assert posted["text"].startswith(":x: *Failed · group TestGroup")
    assert "None of the approvers" in thread_replies(slack_client)[0]
    mocks.schedule.schedule_discard_buttons_event.assert_not_called()


def test_requires_approval_does_not_mention_approvers_without_mention(group_module, slack_client):
    decision = _decision(
        access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "approver2@example.com"])
    ).model_copy(update={"approvers_without_mention": frozenset(["approver2@example.com"])})

    mocks = _submit(group_module, slack_client, decision, approvers=([APPROVER_1, APPROVER_2], []))

    mocks.find.assert_called_once_with(slack_client, decision.approvers)
    assert thread_replies(slack_client) == ["<@U_APP1>, Approver Two: waiting for your approval"]
    mocks.schedule.schedule_approver_notification_event.assert_called_once()


def test_requires_approval_matches_approvers_without_mention_whatever_the_slack_email_case(group_module, slack_client):
    decision = _decision(
        access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "approver2@example.com"])
    ).model_copy(update={"approvers_without_mention": frozenset(["approver2@example.com"])})
    approver_2_mixed_case = APPROVER_2.model_copy(update={"email": "Approver2@Example.com"})

    _submit(group_module, slack_client, decision, approvers=([APPROVER_1, approver_2_mixed_case], []))

    assert thread_replies(slack_client) == ["<@U_APP1>, Approver Two: waiting for your approval"]


def test_requires_approval_with_only_approvers_without_mention_waits_without_mentions(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com"])).model_copy(
        update={"approvers_without_mention": frozenset(["approver1@example.com"])}
    )

    mocks = _submit(group_module, slack_client, decision, approvers=([APPROVER_1], []))

    posted = slack_client.chat_postMessage.call_args_list[0].kwargs
    assert posted["text"].startswith(":closed_lock_with_key: *Pending · group TestGroup")
    assert any(b["block_id"] == "buttons" for b in posted["blocks"])
    assert thread_replies(slack_client) == ["Approver One: waiting for your approval"]
    mocks.schedule.schedule_discard_buttons_event.assert_called_once()
    mocks.schedule.schedule_approver_notification_event.assert_not_called()


def test_requires_approval_notes_missing_approvers_without_mentioning_the_others(group_module, slack_client):
    decision = _decision(
        access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "gone@example.com"])
    ).model_copy(update={"approvers_without_mention": frozenset(["approver1@example.com"])})

    _submit(group_module, slack_client, decision, approvers=([APPROVER_1], ["gone@example.com"]))

    reply = thread_replies(slack_client)[0]
    assert reply.startswith("Approver One: waiting for your approval\nNote: some approvers (gone@example.com) could not be found in Slack.")
    assert "<@" not in reply


def test_requires_approval_escapes_and_sorts_names_of_approvers_without_mention(group_module, slack_client):
    decision = _decision(
        access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "approver2@example.com"])
    ).model_copy(update={"approvers_without_mention": frozenset(["approver1@example.com", "approver2@example.com"])})
    approver_1 = APPROVER_1.model_copy(update={"real_name": "Zoe <!channel>"})

    _submit(group_module, slack_client, decision, approvers=([approver_1, APPROVER_2], []))

    assert thread_replies(slack_client) == ["Approver Two, Zoe &lt;!channel&gt;: waiting for your approval"]


def test_requires_approval_without_approver_mentions_does_not_name_approvers_without_mention(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com"])).model_copy(
        update={"approvers_without_mention": frozenset(["approver1@example.com"])}
    )
    sh = group_module.slack_helpers

    with patch.object(sh, "cfg", sh.cfg.model_copy(update={"mention_approvers": False})):
        _submit(group_module, slack_client, decision, approvers=([APPROVER_1], []))

    assert thread_replies(slack_client) == []


def test_requires_approval_some_approvers_missing(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["approver1@example.com", "gone@example.com"]))

    _submit(group_module, slack_client, decision, approvers=([APPROVER_1], ["gone@example.com"]))

    reply = thread_replies(slack_client)[0]
    assert reply.startswith("<@U_APP1>: waiting for your approval")
    assert "gone@example.com" in reply
    assert "could not be found in Slack" in reply


def test_requires_approval_no_approvers_found(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["gone@example.com"]))

    mocks = _submit(group_module, slack_client, decision, approvers=([], ["gone@example.com"]))

    posted = slack_client.chat_postMessage.call_args_list[0].kwargs
    assert posted["text"].startswith(":x: *Failed · group TestGroup")
    assert not any(b["block_id"] == "buttons" for b in posted["blocks"])
    assert "None of the approvers" in thread_replies(slack_client)[0]
    mocks.schedule.schedule_discard_buttons_event.assert_not_called()


def test_requires_approval_no_approvers_found_writes_one_declined_entry(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["gone@example.com"]))

    with patch.object(group_module.s3, "log_operation") as mock_log_operation:
        _submit(group_module, slack_client, decision, approvers=([], ["gone@example.com"]), execute=REAL_EXECUTE)

    mock_log_operation.assert_called_once()
    entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert (entry.operation_type, entry.decision_reason) == ("declined", "NoApproversFoundInSlack")
    assert (entry.approver_slack_id, entry.approver_email) == ("NA", "NA")
    assert (entry.audit_entry_type, entry.group_id, entry.group_name) == ("group", GROUP.id, GROUP.name)
    assert (entry.requester_slack_id, entry.requester_email) == (REQUESTER.id, REQUESTER.email)


def test_requires_approval_no_approvers_found_audit_failure_keeps_the_slack_outcome(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequiresApproval, approvers=frozenset(["gone@example.com"]))

    with patch.object(group_module.s3, "log_operation", side_effect=RuntimeError("s3 down")):
        _submit(group_module, slack_client, decision, approvers=([], ["gone@example.com"]), execute=REAL_EXECUTE)

    assert slack_client.chat_postMessage.call_args_list[0].kwargs["text"].startswith(":x: *Failed · group TestGroup")
    assert "None of the approvers" in thread_replies(slack_client)[0]


def test_group_submission_audits_a_refusal_as_declined(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.RequesterNotAllowed)

    with patch.object(group_module.s3, "log_operation") as mock_log_operation:
        _submit(group_module, slack_client, decision, execute=REAL_EXECUTE)

    audit_entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert (audit_entry.operation_type, audit_entry.decision_reason) == ("declined", "RequesterNotAllowed")
    assert (audit_entry.audit_entry_type, audit_entry.group_id, audit_entry.request_source) == ("group", GROUP.id, "slack")


def test_group_self_approval_is_shown_as_auto_approved_after_the_grant(group_module, slack_client):
    decision = _decision(access_control.DecisionReason.SelfApproval, grant=True)

    def _grant(**kwargs):  # noqa: ANN202, ANN003
        assert slack_client.chat_update.call_count == 0
        assert kwargs["message_ts"] == "1234567890.123456"
        return _granted()

    _submit(group_module, slack_client, decision, execute=_grant)

    assert slack_client.chat_postMessage.call_args_list[0].kwargs["text"].startswith(":hourglass_flowing_sand: *Processing")
    assert slack_client.chat_update.call_args.kwargs["text"] == ":white_check_mark: *Auto-approved · group TestGroup for* <@U_REQ>"
    assert dms_to(slack_client, REQUESTER.id)[0].startswith("group TestGroup: access granted, ends at")
    assert thread_replies(slack_client) == []


def test_group_submission_reflects_a_grant_failure_and_does_not_claim_success(group_module, slack_client):
    """A failed auto-grant ends Failed with the detail in the thread; the generic
    handler does not post it again at the top level."""
    decision = _decision(access_control.DecisionReason.SelfApproval, grant=True)

    def _fail(**_kwargs):  # noqa: ANN202, ANN003
        raise RuntimeError("boom: group not found")

    _submit(group_module, slack_client, decision, execute=_fail)

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":x: *Failed · group TestGroup")
    assert thread_replies(slack_client) == ["Granting access failed: boom: group not found"]
    top_level = [c for c in slack_client.chat_postMessage.call_args_list[1:] if not c.kwargs.get("thread_ts")]
    assert top_level == []


def test_group_submission_rejects_a_reason_over_the_limit(group_module, slack_client):
    """The modal is already closed when this runs, so a DM is all that is left."""
    mocks = _submit(group_module, slack_client, decision=None, reason="x" * 1001)

    mocks.decide.assert_not_called()
    slack_client.chat_postMessage.assert_called_once()
    assert slack_client.chat_postMessage.call_args.kwargs["channel"] == REQUESTER.id
    assert "Reason must be 1000 characters or fewer" in slack_client.chat_postMessage.call_args.kwargs["text"]


def test_group_submission_rejects_a_request_too_large_for_the_button(group_module, slack_client):
    """The group name rides in the button value too, so it counts toward Slack's 2000-character cap."""
    long_named = GROUP.model_copy(update={"name": "n" * 1000})
    mocks = _submit(group_module, slack_client, decision=None, reason="x" * 1000, group=long_named)

    mocks.decide.assert_not_called()
    slack_client.chat_postMessage.assert_called_once()
    assert slack_client.chat_postMessage.call_args.kwargs == {
        "channel": REQUESTER.id,
        "text": "Your access request wasn't submitted: Request is too large for Slack; shorten the reason.",
    }


# ---------------------------------------------------------------------------
# Approve / Discard
# ---------------------------------------------------------------------------


def _payload(group_module, action: entities.ApproverAction = entities.ApproverAction.Approve):  # noqa: ANN001, ANN202
    sh = group_module.slack_helpers
    request = sh.RequestForGroupAccess(
        group_id=GROUP.id, group_name=GROUP.name, reason="r", requester_slack_id=REQUESTER.id, permission_duration=timedelta(hours=1)
    )
    _, blocks = sh.build_request_message(sh.RequestCard.for_request(request), sh.RequestState.pending())
    return sh.ButtonClickedPayload.model_validate(
        {
            "actions": [{"action_id": action.value, "value": request.model_dump_json()}],
            "user": {"id": APPROVER_1.id},
            "message": {"ts": "1234567890.123456", "blocks": blocks},
            "channel": {"id": "C_CHAN"},
        }
    )


def _click(group_module, client, payload, decide=None, execute=None, group_ids=None, granting=True):  # noqa: ANN001, ANN202, PLR0913
    """execute stands in for execute_decision_on_group_request, after the lock's start_granting unless granting is False."""
    approve = access_control.ApproveRequestDecision(grant=True, permit=True, based_on_statements=frozenset())
    run = execute or _granted

    def _execute(**kwargs):  # noqa: ANN003, ANN202
        if granting:
            kwargs["start_granting"]()
        return run(**kwargs)

    with (
        patch.object(group_module.slack_helpers, "get_user", side_effect=[APPROVER_1, REQUESTER]),
        patch.object(group_module.sso, "describe_group", return_value=GROUP),
        patch.object(group_module.access_control, "get_requester_group_ids_if_needed", side_effect=group_ids or (lambda *_: frozenset())),
        patch.object(group_module.access_control, "make_decision_on_approve_request", side_effect=decide or (lambda **_: approve)),
        patch.object(group_module.access_control, "execute_decision_on_group_request", side_effect=_execute) as mock_exec,
    ):
        group_module.handle_group_button_click(payload=payload, client=client, context={"user_id": APPROVER_1.id})
    return mock_exec


def test_group_approval_lookup_error_is_retryable(group_module, slack_client):
    def _unavailable(*_args):  # noqa: ANN202, ANN002
        raise RuntimeError("SSO unavailable")

    mock_exec = _click(group_module, slack_client, _payload(group_module), group_ids=_unavailable)

    mock_exec.assert_not_called()
    slack_client.chat_update.assert_not_called()
    assert "unexpected error" in slack_client.chat_postMessage.call_args.kwargs["text"]


def test_group_button_click_from_an_approver_slack_cannot_look_up_replies_only_to_them(group_module, slack_client):
    with (
        patch.object(group_module.slack_helpers, "get_user", side_effect=RuntimeError("user_not_found")),
        patch.object(group_module.access_control, "execute_decision_on_group_request") as mock_exec,
    ):
        group_module.handle_group_button_click(payload=_payload(group_module), client=slack_client, context={})

    ((user, text),) = ephemerals(slack_client)
    assert user == APPROVER_1.id
    assert text.startswith("Unable to process this approval - approver information could not be retrieved.")
    slack_client.chat_postMessage.assert_not_called()
    mock_exec.assert_not_called()


def test_group_button_click_strips_buttons_then_shows_approved(group_module, slack_client):
    def _grant(**kwargs):  # noqa: ANN202, ANN003
        early = slack_client.chat_update.call_args.kwargs
        assert not any(b["block_id"] == "buttons" for b in early["blocks"])
        assert kwargs["channel_id"] == "C_CHAN"
        return _granted()

    _click(group_module, slack_client, _payload(group_module), execute=_grant)

    assert slack_client.chat_update.call_count == 2  # noqa: PLR2004
    assert slack_client.chat_update.call_args.kwargs["text"] == ":white_check_mark: *Approved · group TestGroup for* <@U_REQ>"
    (dm,) = dms_to(slack_client, REQUESTER.id)
    assert dm.startswith("group TestGroup: access granted")
    assert "You are receiving this" not in dm
    assert thread_replies(slack_client) == []
    assert ephemerals(slack_client) == []


def test_group_button_click_reflects_a_grant_failure(group_module, slack_client):
    """The failure is shown on the request itself, so @handle_errors logs it without a second, top-level post."""

    def _fail(**_kwargs):  # noqa: ANN202, ANN003
        raise RuntimeError("boom: group not found")

    _click(group_module, slack_client, _payload(group_module), execute=_fail)

    final_update_text = slack_client.chat_update.call_args.kwargs["text"]
    assert final_update_text.startswith(":x: *Failed · group TestGroup")
    assert thread_replies(slack_client) == ["Granting access failed: boom: group not found"]
    assert not any("unexpected error" in (c.kwargs.get("text") or "") for c in slack_client.chat_postMessage.call_args_list)


def test_group_button_click_shows_an_audit_write_failure_as_approved_with_a_warning(group_module, slack_client):
    """#238: the membership is live and scheduled; only the requester's DM flags the missing audit record."""

    def _audit_failed(**_kwargs):  # noqa: ANN202, ANN003
        return access_control.GrantResult(ends_at=_granted().ends_at, warnings=["the audit record could not be written: s3 down"])

    _click(group_module, slack_client, _payload(group_module), execute=_audit_failed)

    assert slack_client.chat_update.call_args.kwargs["text"] == ":white_check_mark: *Approved · group TestGroup for* <@U_REQ>"
    dm = dms_to(slack_client, REQUESTER.id)[0]
    assert dm.startswith("group TestGroup: access granted, ends at <!date^")
    assert "but the audit record could not be written: s3 down\n" in dm
    assert thread_replies(slack_client) == []
    assert not any("unexpected error" in (c.kwargs.get("text") or "") for c in slack_client.chat_postMessage.call_args_list)


def _client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "m"}}, operation)


def test_group_button_click_shows_an_unconfirmed_grant_on_the_card(group_module, slack_client):
    """A conflict or lost response leaves the outcome unknown; the card says so instead of staying at Processing."""

    def _unconfirmed(**_kwargs):  # noqa: ANN202, ANN003
        return access_control.GrantResult(ends_at=_granted().ends_at, unconfirmed="ConflictException")

    _click(group_module, slack_client, _payload(group_module), execute=_unconfirmed)

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":warning: *Unconfirmed · group TestGroup")
    assert "could not confirm whether access was granted: ConflictException" in dms_to(slack_client, REQUESTER.id)[0]
    assert thread_replies(slack_client) == []


@pytest.fixture
def lock_table(group_module):
    return group_module.click_lock.dynamodb


def _race(group_module, client, first, second, during):  # noqa: ANN001, ANN202
    """Runs a second click, as another Lambda container would, while the first holds the request:
    "claimed" fires it from the first click's first card update, "granting" from its grant."""
    seconds = []

    def _second_click() -> None:
        if not seconds:
            seconds.append(_click(group_module, client, _payload(group_module, second)))

    if during == "claimed":
        client.chat_update.side_effect = lambda **_: _second_click()
    first_exec = _click(group_module, client, _payload(group_module, first), execute=lambda **_: _second_click() or _granted())
    return first_exec, seconds[0]


APPROVE, DISCARD = entities.ApproverAction.Approve, entities.ApproverAction.Discard


@pytest.mark.parametrize("during", ["claimed", "granting"])
def test_group_approve_racing_approve_grants_once(group_module, slack_client, lock_table, during):
    first_exec, second_exec = _race(group_module, slack_client, APPROVE, APPROVE, during)

    first_exec.assert_called_once()
    second_exec.assert_not_called()
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":white_check_mark: *Approved")
    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_discard_while_approve_grants_is_refused(group_module, slack_client, lock_table):
    _race(group_module, slack_client, APPROVE, DISCARD, "granting")

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":white_check_mark: *Approved")
    assert not any((c.kwargs.get("text") or "").startswith(":wastebasket:") for c in slack_client.chat_update.call_args_list)
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_approve_while_discard_runs_is_refused(group_module, slack_client, lock_table):
    _, approve_exec = _race(group_module, slack_client, DISCARD, APPROVE, "claimed")

    approve_exec.assert_not_called()
    assert slack_client.chat_update.call_count == 1
    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":wastebasket: *Discarded")
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_approve_queued_after_a_discard_is_refused(group_module, slack_client, lock_table):
    _click(group_module, slack_client, _payload(group_module, DISCARD))

    mock_exec = _click(group_module, slack_client, _payload(group_module))

    mock_exec.assert_not_called()
    assert slack_client.chat_update.call_count == 1  # Discarded only
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_discard_that_fails_to_show_releases_the_request(group_module, slack_client, lock_table):
    slack_client.chat_update.side_effect = [RuntimeError("Slack is briefly unavailable"), None, None]
    _click(group_module, slack_client, _payload(group_module, DISCARD))
    assert lock_table.items == {}

    _click(group_module, slack_client, _payload(group_module)).assert_called_once()


def test_group_click_taken_over_before_the_grant_grants_nothing(group_module, slack_client, lock_table):
    grant = MagicMock()

    def _before_write(operation: str, key: str) -> None:
        if operation == "UpdateItem":
            lock_table.items[key]["owner"] = {"S": "another-click"}

    lock_table.before_write = _before_write

    _click(group_module, slack_client, _payload(group_module), execute=grant)

    grant.assert_not_called()
    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":hourglass_flowing_sand: *Processing")
    assert thread_replies(slack_client) == []
    (item,) = lock_table.items.values()
    assert (item["owner"]["S"], item["phase"]["S"]) == ("another-click", "claimed")


def _user_not_found(**_kwargs):  # noqa: ANN202, ANN003
    raise RuntimeError("user not found")


def test_group_click_failing_before_granting_releases_the_request(group_module, slack_client, lock_table):
    _click(group_module, slack_client, _payload(group_module), execute=_user_not_found, granting=False)

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":x: *Failed · group TestGroup")
    assert lock_table.items == {}


def test_group_click_failing_to_show_processing_releases_the_request(group_module, slack_client, lock_table):
    with patch.object(group_module.slack_helpers, "update_request_message", side_effect=RuntimeError("boom")):
        mock_exec = _click(group_module, slack_client, _payload(group_module))

    mock_exec.assert_not_called()
    assert lock_table.items == {}


def test_group_click_ends_done_after_a_failed_grant(group_module, slack_client, lock_table):
    _click(group_module, slack_client, _payload(group_module), execute=_user_not_found)

    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_discard_without_dynamodb_asks_to_retry_and_discards_nothing(group_module, slack_client, lock_table):
    lock_table.put_error = ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")

    with patch.object(group_module.s3, "log_operation_best_effort") as audit:
        _click(group_module, slack_client, _payload(group_module, DISCARD))

    slack_client.chat_update.assert_not_called()
    audit.assert_not_called()
    slack_client.chat_postEphemeral.assert_called_once_with(
        channel="C_CHAN", user=APPROVER_1.id, text=group_module.click_lock.lazy_runner.CLICK_FAILED
    )


def test_group_button_click_without_dynamodb_asks_to_retry_and_grants_nothing(group_module, slack_client, lock_table):
    lock_table.put_error = ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")

    mock_exec = _click(group_module, slack_client, _payload(group_module))

    mock_exec.assert_not_called()
    slack_client.chat_update.assert_not_called()
    slack_client.chat_postEphemeral.assert_called_once_with(
        channel="C_CHAN", user=APPROVER_1.id, text=group_module.click_lock.lazy_runner.CLICK_FAILED
    )


@pytest.mark.parametrize(
    "error",
    [
        _client_error("ResourceNotFoundException", "CreateGroupMembership"),
        _client_error("ConflictException", "DeleteGroupMembership"),
    ],
)
def test_group_button_click_reports_other_grant_errors_as_failures(group_module, slack_client, error):
    def _fail(**_kwargs):  # noqa: ANN202, ANN003
        raise error

    _click(group_module, slack_client, _payload(group_module), execute=_fail)

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":x: *Failed")
    assert thread_replies(slack_client) == [f"Granting access failed: {error}"]


def test_group_button_click_discard(group_module, slack_client):
    mock_exec = _click(group_module, slack_client, _payload(group_module, entities.ApproverAction.Discard))

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":wastebasket: *Discarded · group TestGroup")
    assert thread_replies(slack_client) == []
    mock_exec.assert_not_called()


def test_group_button_click_discard_that_fails_to_show_tells_the_approver_not_the_requester(group_module, slack_client):
    """If the message still shows its buttons, the request is not discarded."""
    slack_client.chat_update.side_effect = RuntimeError("Slack is briefly unavailable")
    slack_client.conversations_members.return_value = MagicMock(data={"members": []})

    _click(group_module, slack_client, _payload(group_module, entities.ApproverAction.Discard))

    assert ephemerals(slack_client) == [(APPROVER_1.id, "The discard did not go through, please try again.")]
    slack_client.chat_postMessage.assert_not_called()


def test_group_button_click_discard_logs_a_declined_audit_entry_after_removing_buttons(group_module, slack_client):
    buttons_removed_before_audit = []
    with patch.object(
        group_module.s3, "log_operation", side_effect=lambda **_: buttons_removed_before_audit.append(slack_client.chat_update.called)
    ) as mock_log:
        _click(group_module, slack_client, _payload(group_module, entities.ApproverAction.Discard))

    assert buttons_removed_before_audit == [True]
    audit_entry = mock_log.call_args.kwargs["audit_entry"]
    assert (audit_entry.operation_type, audit_entry.decision_reason) == ("declined", "Discarded")
    assert (audit_entry.group_id, audit_entry.group_name) == (GROUP.id, GROUP.name)
    assert audit_entry.approver_slack_id == APPROVER_1.id


def test_group_button_click_discard_audit_failure_still_shows_discarded(group_module, slack_client):
    with patch.object(group_module.s3, "log_operation", side_effect=RuntimeError("s3 down")):
        _click(group_module, slack_client, _payload(group_module, entities.ApproverAction.Discard))

    assert slack_client.chat_update.call_args.kwargs["text"].startswith(":wastebasket: *Discarded")


def test_group_button_click_discard_writes_no_audit_entry_if_buttons_not_removed(group_module, slack_client):
    slack_client.chat_update.side_effect = RuntimeError("Slack is briefly unavailable")
    with patch.object(group_module.s3, "log_operation") as mock_log:
        _click(group_module, slack_client, _payload(group_module, entities.ApproverAction.Discard))

    mock_log.assert_not_called()


def test_group_button_click_not_permitted_writes_no_audit_entry(group_module, slack_client):
    """A non-approver's click leaves the request live; only Slack's reply records it."""
    not_permitted = access_control.ApproveRequestDecision(grant=False, permit=False, based_on_statements=frozenset())
    with patch.object(group_module.s3, "log_operation") as mock_log_operation:
        _click(group_module, slack_client, _payload(group_module), decide=lambda **_: not_permitted)

    assert ephemerals(slack_client) == [(APPROVER_1.id, "You can not approve this request")]
    slack_client.chat_postMessage.assert_not_called()
    mock_log_operation.assert_not_called()


def _card_shows(group_module, client, state) -> None:  # noqa: ANN001
    """The request message as Slack now has it, which a click reads once it holds the request."""
    sh = group_module.slack_helpers
    _, blocks = sh.build_request_message(sh.RequestCard.for_request(_payload(group_module).request), state)
    client.conversations_history.return_value = {"messages": [{"ts": "1234567890.123456", "blocks": blocks}]}


def test_group_click_on_an_expired_request_grants_nothing(group_module, slack_client, lock_table):
    sh = group_module.slack_helpers
    _card_shows(group_module, slack_client, sh.RequestState.expired(timedelta(hours=1)))

    _click(group_module, slack_client, _payload(group_module)).assert_not_called()

    slack_client.chat_update.assert_not_called()
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    assert [i["phase"]["S"] for i in lock_table.items.values()] == ["done"]


def test_group_click_holds_the_request_until_its_failure_is_shown(group_module, slack_client, lock_table):
    seconds = []

    def _update(**kwargs) -> None:  # noqa: ANN003
        if kwargs["text"].startswith(":x:") and not seconds:
            seconds.append(_click(group_module, slack_client, _payload(group_module)))

    slack_client.chat_update.side_effect = _update
    _click(group_module, slack_client, _payload(group_module), execute=_user_not_found, granting=False)

    seconds[0].assert_not_called()
    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == ["Granting access failed: user not found"]
    assert lock_table.items == {}


def test_group_click_taking_over_a_discard_whose_done_writes_failed_grants_nothing(group_module, slack_client, lock_table):
    """The Discard showed Discarded but left its claim behind; a slow Approve takes it over once stale."""

    def _updates_fail(operation: str, _key: str) -> None:
        if operation == "UpdateItem":
            raise EndpointConnectionError(endpoint_url="https://dynamodb")

    lock_table.before_write = _updates_fail
    _click(group_module, slack_client, _payload(group_module, DISCARD))
    lock_table.before_write = None
    (discard,) = lock_table.items.values()
    assert discard["phase"]["S"] == "claimed"
    discard["taken_at"] = {"N": str(int(discard["taken_at"]["N"]) - 10_000)}
    _card_shows(group_module, slack_client, group_module.slack_helpers.RequestState.discarded(APPROVER_1.id))

    _click(group_module, slack_client, _payload(group_module)).assert_not_called()

    assert ephemerals(slack_client) == [(APPROVER_1.id, group_module.slack_helpers.ALREADY_DECIDED_REPLY)]
    assert thread_replies(slack_client) == []
    (approve,) = lock_table.items.values()
    assert approve["owner"] != discard["owner"]  # taken over, then closed
    assert approve["phase"]["S"] == "done"
