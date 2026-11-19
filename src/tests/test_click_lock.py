"""The click lock's phases against a table that evaluates its condition expressions. The races
through handle_button_click are in test_main.py (accounts) and test_group.py (groups)."""

import sys
import time
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest

from .fake_dynamodb import FakeTable

KEY = "request#C1#1.5"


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
    return lock_module.config.get_config().lambda_timeout + lock_module.STALE_MARGIN_SECONDS + 1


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
    with pytest.raises(botocore.exceptions.ClientError):
        slow.start_granting()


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


def test_finish_failure_is_logged_not_raised(lock_module):
    lock = lock_module.Lock("C1", "1.5")
    lock.claim()
    lock_module.dynamodb.before_write = MagicMock(side_effect=botocore.exceptions.EndpointConnectionError(endpoint_url="x"))
    with patch.object(lock_module.logger, "exception") as log:
        lock.finish()
    log.assert_called_once()
    lock.release()  # decided: never given back
    lock_module.dynamodb.before_write = None
    assert lock_module.dynamodb.items[KEY]["phase"]["S"] == "claimed"


def test_claim_tells_the_loser_it_was_already_decided(lock_module):
    client = MagicMock()
    assert lock_module.claim(client, "C1", "1.5", "U_A") is not None
    assert lock_module.claim(client, "C1", "1.5", "U_B") is None
    client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts="1.5", text=lock_module.slack_helpers.already_decided_reply("U_B")
    )
    client.chat_postEphemeral.assert_not_called()


def test_claim_tells_the_clicker_to_retry_when_dynamodb_fails_and_logs_no_payload(lock_module):
    client = MagicMock()
    lock_module.dynamodb.put_error = botocore.exceptions.ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")
    with patch.object(lock_module.logger, "exception") as log:
        assert lock_module.claim(client, "C1", "1.5", "U_A") is None
    client.chat_postEphemeral.assert_called_once_with(channel="C1", user="U_A", text=lock_module.lazy_runner.CLICK_FAILED)
    client.chat_postMessage.assert_not_called()
    assert set(log.call_args.kwargs["extra"]) == {"lock_key", "channel_id", "message_ts", "slack_user_id"}
