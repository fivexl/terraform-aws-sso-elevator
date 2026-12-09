"""The click lock's phases against a table that evaluates its condition expressions. The races
through handle_button_click are in test_main.py (accounts) and test_group.py (groups)."""

import sys
import time
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest

from .fake_dynamodb import FakeTable

KEY = "request#C1#1.5"


def _card(buttons: bool) -> dict:
    """conversations_history's answer for the request message, pending or past its buttons."""
    blocks = [{"block_id": "header", "type": "section"}] + ([{"block_id": "buttons", "type": "actions"}] if buttons else [])
    return {"messages": [{"ts": "1.5", "blocks": blocks}]}


@pytest.fixture
def lock_module():
    sys.modules.pop("click_lock", None)
    with patch.dict("sys.modules"), patch("boto3._get_default_session"):
        import click_lock

        with patch.object(click_lock, "dynamodb", FakeTable()):
            yield click_lock
    sys.modules.pop("click_lock", None)


def _age(lock_module, seconds: int) -> None:
    item = lock_module.dynamodb.items[KEY]
    item["taken_at"] = {"N": str(int(time.time()) - seconds)}


def _stale_age(lock_module) -> int:  # noqa: ANN001
    return max(lock_module.config.get_config().lambda_timeout + lock_module.STALE_MARGIN_SECONDS, lock_module.MIN_STALE_SECONDS) + 1


def test_first_claim_wins_and_a_second_loses(lock_module):
    first, second = lock_module.Lock("C1", "1.5"), lock_module.Lock("C1", "1.5")
    assert first.claim() is True
    assert second.claim() is False
    item = lock_module.dynamodb.items[KEY]
    assert (item["phase"]["S"], item["owner"]["S"]) == ("claimed", first.owner)
    assert int(item["expires_at"]["N"]) - int(item["taken_at"]["N"]) == 7 * 24 * 3600


def test_a_stale_claim_is_taken_over(lock_module):
    crashed = lock_module.Lock("C1", "1.5")
    crashed.claim()
    _age(lock_module, _stale_age(lock_module) - 2)
    assert lock_module.Lock("C1", "1.5").claim() is False  # its owner may still be running
    _age(lock_module, _stale_age(lock_module))
    taker = lock_module.Lock("C1", "1.5")
    assert taker.claim() is True

    crashed.release()  # the old owner, should it come back, gives back nothing
    assert lock_module.dynamodb.items[KEY]["owner"]["S"] == taker.owner


def test_a_claim_is_never_stale_before_queued_clicks_expire(lock_module):
    """A claim stays live past Lambda's 240 s maximum event age, however short the Lambda timeout."""
    lock_module.Lock("C1", "1.5").claim()
    short = lock_module.config.get_config().model_copy(update={"lambda_timeout": 120})
    with patch.object(lock_module.config, "get_config", return_value=short):
        _age(lock_module, 240)
        assert lock_module.Lock("C1", "1.5").claim() is False
        _age(lock_module, lock_module.MIN_STALE_SECONDS + 1)
        assert lock_module.Lock("C1", "1.5").claim() is True


@pytest.mark.parametrize("finished", [False, True], ids=["granting", "done"])
def test_a_granting_or_done_request_is_never_taken_over(lock_module, finished):
    owner = lock_module.Lock("C1", "1.5")
    owner.claim()
    owner.start_granting()
    if finished:
        owner.finish()
    _age(lock_module, 30 * 24 * 3600)
    assert lock_module.Lock("C1", "1.5").claim() is False
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == ("done" if finished else "granting")


def test_release_gives_back_only_a_claim(lock_module):
    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    lock.release()
    assert lock_module.dynamodb.items == {}

    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    lock.start_granting()
    lock.release()
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "granting"


def test_start_granting_fails_once_the_claim_was_taken_over(lock_module):
    slow = lock_module.Lock("C1", "1.5")
    slow.claim()
    _age(lock_module, _stale_age(lock_module))
    lock_module.Lock("C1", "1.5").claim()
    with pytest.raises(lock_module.LockLost):
        slow.start_granting()
    slow.end()  # gives back nothing: the claim is the taker's
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "claimed"


@pytest.mark.parametrize("operation", ["PutItem", "UpdateItem"])
def test_a_retried_write_that_already_landed_still_counts(lock_module, operation):
    """botocore resends a write whose response was lost; the resend fails its condition on the
    lock's own first write, which must not make the only clicker lose to itself."""
    lock = lock_module.Lock("C1", "1.5")
    lock_module.dynamodb.lose_response_of = operation
    assert lock.claim() is True
    lock.start_granting()
    assert lock_module.dynamodb.lose_response_of is None  # the retry ran
    lock.end()
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "done"


def test_end_gives_back_a_claim_that_never_started_granting(lock_module):
    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    lock.end()
    assert lock_module.dynamodb.items == {}


def test_a_claim_with_an_unknown_outcome_is_given_back(lock_module):
    """A write that timed out may have landed; left behind, it would refuse the clicker's retry."""
    table = lock_module.dynamodb
    put = table.put_item

    def _landed_then_timed_out(**kwargs) -> None:  # noqa: ANN003
        put(**kwargs)
        raise botocore.exceptions.ReadTimeoutError(endpoint_url="https://dynamodb")

    with patch.object(table, "put_item", side_effect=_landed_then_timed_out), pytest.raises(botocore.exceptions.ReadTimeoutError):
        lock_module.Lock("C1", "1.5").claim()
    assert table.items == {}
    assert lock_module.Lock("C1", "1.5").claim() is True


def _fail_updates(lock_module, times: int) -> None:  # noqa: ANN001
    failures = iter(range(times))

    def _before_write(operation: str, _key: str) -> None:
        if operation == "UpdateItem" and next(failures, None) is not None:
            raise botocore.exceptions.EndpointConnectionError(endpoint_url="https://dynamodb")

    lock_module.dynamodb.before_write = _before_write


def test_finish_is_tried_twice(lock_module):
    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    _fail_updates(lock_module, 1)
    lock.finish()
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "done"


def test_finish_failure_is_logged_not_raised(lock_module):
    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    _fail_updates(lock_module, 2)
    with patch.object(lock_module.logger, "exception") as log:
        lock.finish()
    assert log.call_count == 2  # noqa: PLR2004
    lock.release()  # decided: never given back
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "claimed"


@pytest.mark.parametrize(
    ("names", "values"),
    [
        ({}, {":vv": {"S": "x"}}),
        ({"#ab": "ab"}, {}),
        ({"#ab": "ab", "#a": "a"}, {":vv": {"S": "x"}}),
        ({"#ab": "ab"}, {":vv": {"S": "x"}, ":v": {"S": "y"}}),
    ],
    ids=["empty names", "empty values", "unused name inside a used one", "unused value inside a used one"],
)
def test_the_fake_table_rejects_what_dynamodb_rejects(names, values):
    with pytest.raises(botocore.exceptions.ClientError, match="ValidationException"):
        FakeTable().put_item(
            TableName="t",
            Item={"pk": {"S": "k"}},
            ConditionExpression="attribute_not_exists(pk) OR #ab = :vv",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )


def test_claim_tells_the_loser_it_was_already_decided(lock_module):
    client = MagicMock()
    client.conversations_history.return_value = _card(buttons=True)
    assert lock_module.claim(client, "C1", "1.5", "U_A") is not None
    assert lock_module.claim(client, "C1", "1.5", "U_B") is None
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_B", text=lock_module.slack_helpers.ALREADY_DECIDED_REPLY)
    client.chat_postMessage.assert_not_called()


def test_claim_tells_the_clicker_to_retry_when_dynamodb_fails_and_logs_no_payload(lock_module):
    client = MagicMock()
    lock_module.dynamodb.put_error = botocore.exceptions.ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")
    with patch.object(lock_module.logger, "exception") as log:
        assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_A", text=lock_module.lazy_runner.CLICK_FAILED)
    client.chat_postMessage.assert_not_called()
    assert set(log.call_args.kwargs["extra"]) == {"lock_key", "channel_id", "message_ts", "slack_user_id"}


def test_claim_gives_the_request_back_when_the_card_cannot_be_read(lock_module):
    client = MagicMock()
    client.conversations_history.side_effect = RuntimeError("ratelimited")
    assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    assert lock_module.dynamodb.items == {}
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_A", text=lock_module.lazy_runner.CLICK_FAILED)


def test_claim_refuses_a_request_whose_buttons_are_gone(lock_module):
    """Say the revoker expired the request, which takes no lock: the winner closes the lock and grants nothing."""
    client = MagicMock()
    client.conversations_history.return_value = _card(buttons=False)
    assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "done"
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_A", text=lock_module.slack_helpers.ALREADY_DECIDED_REPLY)
    client.chat_postMessage.assert_not_called()


def test_already_decided_reply_that_slack_refuses_is_only_logged(lock_module):
    """Slack refuses an ephemeral to someone outside the channel; nothing is posted publicly instead."""
    client = MagicMock()
    client.conversations_history.return_value = _card(buttons=False)
    client.chat_postEphemeral.side_effect = RuntimeError("user_not_in_channel")
    with patch.object(lock_module.slack_helpers.logger, "exception") as log:
        assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    log.assert_called_once()
    client.chat_postMessage.assert_not_called()


@pytest.mark.parametrize(
    ("phase", "decided"),
    [(None, False), ("claimed", False), ("granting", True), ("done", True)],
    ids=["missing", "claimed", "granting", "done"],
)
def test_is_decided_reads_the_lock_phase_consistently(lock_module, phase, decided):  # noqa: ANN001
    """A claim can be abandoned and taken again, so only granting and done count as decided."""
    if phase:
        lock_module.dynamodb.items[KEY] = {"pk": {"S": KEY}, "phase": {"S": phase}}
    assert lock_module.is_decided("C1", "1.5") is decided
    (read,) = lock_module.dynamodb.gets
    assert read["Key"] == {"pk": {"S": KEY}}
    assert read["ConsistentRead"] is True


def test_claim_gives_the_request_back_when_the_card_is_not_found(lock_module):
    """Not finding the request is no proof it is still pending, so the click is not let through."""
    client = MagicMock()
    client.conversations_history.return_value = {"messages": [{"ts": "1.4", "blocks": []}]}
    with patch.object(lock_module.logger, "warning") as warn:
        assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    warn.assert_called_once()
    assert lock_module.dynamodb.items == {}
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_A", text=lock_module.lazy_runner.CLICK_FAILED)
    client.chat_postMessage.assert_not_called()
