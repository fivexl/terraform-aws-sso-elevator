"""One Approve or Discard at a time per request, across Lambda containers, held in the requester's
DynamoDB table. Only conditional writes change the lock. See docs/architecture.md#click-lock."""

import time
import uuid
from typing import Callable

import boto3
from botocore.exceptions import ClientError
from slack_sdk import WebClient

import config
import lazy_runner
import slack_helpers

logger = config.get_logger(service="click_lock")

dynamodb = boto3._get_default_session().client("dynamodb", config=lazy_runner.DEFERRED_BOTO_CONFIG)

CLAIMED, GRANTING, DONE = "claimed", "granting", "done"
TTL_SECONDS = 7 * 24 * 3600
# A run ends within the Lambda timeout, so a claim older than that plus this margin has a dead owner.
STALE_MARGIN_SECONDS = 60

CLAIMABLE = "attribute_not_exists(pk) OR (#phase = :claimed AND #taken_at < :stale)"
OWNED = "#owner = :owner"
OWNED_CLAIM = "#owner = :owner AND #phase = :claimed"
NAMES = {"#phase": "phase", "#owner": "owner", "#taken_at": "taken_at"}


def _conditional(call: Callable, condition: str, values: dict, **kwargs) -> dict:  # noqa: ANN003
    """DynamoDB rejects expression names or values the expressions don't use, so pass only those."""
    expressions = condition + kwargs.get("UpdateExpression", "")
    return call(
        TableName=config.get_config().requester_table_name,
        ConditionExpression=condition,
        ExpressionAttributeNames={k: v for k, v in NAMES.items() if k in expressions},
        ExpressionAttributeValues={k: v for k, v in values.items() if k in expressions},
        **kwargs,
    )


def _is_condition_failure(error: Exception) -> bool:
    return isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class Lock:
    """One click's hold on a request. release() gives it back only while claimed: once granting or
    done, no other click may take the request."""

    def __init__(self, channel_id: str, ts: str) -> None:
        self.key = {"pk": {"S": f"request#{channel_id}#{ts}"}}
        # Unique per claim; a deferred run's Bolt context carries no Lambda request id.
        self.owner = uuid.uuid4().hex
        self.phase: str | None = None
        self.where = {"lock_key": self.key["pk"]["S"], "channel_id": channel_id, "message_ts": ts}

    def _values(self, **extra: str) -> dict:
        return {":owner": {"S": self.owner}, ":claimed": {"S": CLAIMED}} | {f":{k}": {"S": v} for k, v in extra.items()}

    def claim(self) -> bool:
        """False when another live claim, a grant or a finished decision holds the request. Raises when DynamoDB fails."""
        now = int(time.time())
        stale = now - config.get_config().lambda_timeout - STALE_MARGIN_SECONDS
        item = self.key | {
            "phase": {"S": CLAIMED},
            "owner": {"S": self.owner},
            "taken_at": {"N": str(now)},
            "expires_at": {"N": str(now + TTL_SECONDS)},
        }
        try:
            _conditional(
                dynamodb.put_item,
                CLAIMABLE,
                self._values() | {":stale": {"N": str(stale)}},
                Item=item,
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except Exception as e:
            if _is_condition_failure(e):
                held_in = e.response.get("Item", {}).get("phase", {}).get("S")  # type: ignore[attr-defined]
                logger.info("Another click holds this request", extra=self.where | {"held_in": held_in})
                return False
            # A timed-out write may still have landed; give it back so a retry is not refused.
            self._give_back()
            raise
        self.phase = CLAIMED
        return True

    def start_granting(self) -> None:
        """Raises when DynamoDB fails or the claim is gone; the caller's release() then runs."""
        _conditional(dynamodb.update_item, OWNED_CLAIM, self._values(phase=GRANTING), Key=self.key, UpdateExpression="SET #phase = :phase")
        self.phase = GRANTING

    def finish(self) -> None:
        """Best effort: a request left in granting is closed to other clicks all the same."""
        self.phase = DONE
        try:
            _conditional(dynamodb.update_item, OWNED, self._values(phase=DONE), Key=self.key, UpdateExpression="SET #phase = :phase")
        except Exception as e:
            logger.exception(f"Could not mark a decided request done: {e}", extra=self.where)

    def release(self) -> None:
        if self.phase == CLAIMED:
            self.phase = None
            self._give_back()

    def _give_back(self) -> None:
        """Best effort: a claim left behind turns stale after the Lambda timeout plus a minute."""
        try:
            _conditional(dynamodb.delete_item, OWNED_CLAIM, self._values(), Key=self.key)
        except Exception as e:
            if not _is_condition_failure(e):
                logger.exception(f"Could not release a click's claim: {e}", extra=self.where)


def claim(client: WebClient, channel_id: str, ts: str, clicker_slack_id: str) -> Lock | None:
    """Takes the request for this click, or tells the clicker why not and returns None."""
    lock = Lock(channel_id, ts)
    try:
        won = lock.claim()
    except Exception as e:
        logger.exception(f"Could not take the click lock: {e}", extra=lock.where | {"slack_user_id": clicker_slack_id})
        try:
            client.chat_postEphemeral(channel=channel_id, user=clicker_slack_id, text=lazy_runner.CLICK_FAILED)
        except Exception as post_error:
            logger.exception(f"Could not tell the clicker to try again: {post_error}", extra=lock.where)
        return None
    if not won:
        slack_helpers.post_thread_reply(client, channel_id, ts, slack_helpers.already_decided_reply(clicker_slack_id))
        return None
    return lock
