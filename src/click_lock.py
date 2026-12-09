"""One Approve or Discard at a time per request, across Lambda containers, held in the requester's
DynamoDB table. Only conditional writes change the lock. See docs/architecture.md#click-lock."""

import time
import uuid

import boto3
from slack_sdk import WebClient

import config
import lazy_runner
import slack_helpers

logger = config.get_logger(service="click_lock")

# The lock is used only in the deferred run, so it gets that run's DynamoDB settings.
dynamodb = boto3._get_default_session().client("dynamodb", config=lazy_runner.DEFERRED_BOTO_CONFIG)

CLAIMED, GRANTING, DONE = "claimed", "granting", "done"
TTL_SECONDS = 7 * 24 * 3600
# A run ends within the Lambda timeout, so a claim older than that plus this margin has a dead owner.
STALE_MARGIN_SECONDS = 60
# Above Lambda's 240 s maximum event age, so a claim outlasts most queued clicks. An Approve that starts
# late and spends its lookups can still take a dead Discard's claim over; claim()'s card check stops it.
MIN_STALE_SECONDS = 300

CLAIMABLE = "attribute_not_exists(pk) OR (#phase = :claimed AND #taken_at < :stale)"
OWNED = "#owner = :owner"
OWNED_CLAIM = "#owner = :owner AND #phase = :claimed"
SET_PHASE = "SET #phase = :phase"


class LockLost(Exception):
    """Another click took the request between this click's claim and its grant."""


def _s(value: str) -> dict:
    return {"S": value}


class Lock:
    """One click's hold on a request. release() gives it back only while claimed: once granting or
    done, no other click may take the request."""

    def __init__(self, channel_id: str, ts: str) -> None:
        self.key = {"pk": _s(f"request#{channel_id}#{ts}")}
        # Unique per claim; a deferred run's Bolt context carries no Lambda request id.
        self.owner = uuid.uuid4().hex
        self.phase: str | None = None
        self.where = {"lock_key": self.key["pk"]["S"], "channel_id": channel_id, "message_ts": ts}

    def _is_ours(self, error: Exception, phase: str) -> bool:
        """Whether a failed condition found this lock's own earlier write, as a retried call does."""
        old = error.response.get("Item", {})  # type: ignore[attr-defined]
        return old.get("owner") == _s(self.owner) and old.get("phase") == _s(phase)

    def claim(self) -> bool:
        """False when another live claim, a grant or a finished decision holds the request. Raises when DynamoDB fails."""
        now = int(time.time())
        stale = now - max(config.get_config().lambda_timeout + STALE_MARGIN_SECONDS, MIN_STALE_SECONDS)
        item = self.key | {
            "phase": _s(CLAIMED),
            "owner": _s(self.owner),
            "taken_at": {"N": str(now)},
            "expires_at": {"N": str(now + TTL_SECONDS)},
        }
        try:
            dynamodb.put_item(
                TableName=config.get_config().requester_table_name,
                Item=item,
                ConditionExpression=CLAIMABLE,
                ExpressionAttributeNames={"#phase": "phase", "#taken_at": "taken_at"},
                ExpressionAttributeValues={":claimed": _s(CLAIMED), ":stale": {"N": str(stale)}},
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except Exception as e:
            if not lazy_runner._is_condition_failure(e):
                # A timed-out write may still have landed; give it back so a retry is not refused.
                self._give_back()
                raise
            if not self._is_ours(e, CLAIMED):
                held_in = e.response.get("Item", {}).get("phase", {}).get("S")  # type: ignore[attr-defined]
                logger.info("Another click holds this request", extra=self.where | {"held_in": held_in})
                return False
        self.phase = CLAIMED
        return True

    def start_granting(self) -> None:
        """Raises LockLost when another click took the request, or the DynamoDB error; the caller's end() then runs."""
        try:
            dynamodb.update_item(
                TableName=config.get_config().requester_table_name,
                Key=self.key,
                ConditionExpression=OWNED_CLAIM,
                UpdateExpression=SET_PHASE,
                ExpressionAttributeNames={"#owner": "owner", "#phase": "phase"},
                ExpressionAttributeValues={":owner": _s(self.owner), ":claimed": _s(CLAIMED), ":phase": _s(GRANTING)},
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except Exception as e:
            if not lazy_runner._is_condition_failure(e):
                raise
            if not self._is_ours(e, GRANTING):
                raise LockLost(f"the lock is held in {e.response.get('Item', {}).get('phase', {}).get('S')}") from e  # type: ignore[attr-defined]
        self.phase = GRANTING

    def finish(self) -> None:
        """Best effort, tried twice: a request left in granting is closed to other clicks all the same."""
        self.phase = DONE
        for attempt in (1, 2):
            try:
                dynamodb.update_item(
                    TableName=config.get_config().requester_table_name,
                    Key=self.key,
                    ConditionExpression=OWNED,
                    UpdateExpression=SET_PHASE,
                    ExpressionAttributeNames={"#owner": "owner", "#phase": "phase"},
                    ExpressionAttributeValues={":owner": _s(self.owner), ":phase": _s(DONE)},
                )
                return
            except Exception as e:
                logger.exception(f"Could not mark a decided request done (attempt {attempt} of 2): {e}", extra=self.where)

    def end(self) -> None:
        """An Approve's end: done once its grant started, else the claim goes back."""
        if self.phase == GRANTING:
            self.finish()
        else:
            self.release()

    def release(self) -> None:
        if self.phase == CLAIMED:
            self.phase = None
            self._give_back()

    def _give_back(self) -> None:
        """Best effort: a claim left behind turns stale after MIN_STALE_SECONDS at the earliest."""
        try:
            dynamodb.delete_item(
                TableName=config.get_config().requester_table_name,
                Key=self.key,
                ConditionExpression=OWNED_CLAIM,
                ExpressionAttributeNames={"#owner": "owner", "#phase": "phase"},
                ExpressionAttributeValues={":owner": _s(self.owner), ":claimed": _s(CLAIMED)},
            )
        except Exception as e:
            if not lazy_runner._is_condition_failure(e):
                logger.exception(f"Could not release a click's claim: {e}", extra=self.where)


def is_decided(channel_id: str, ts: str) -> bool:
    """Read-only, for the revoker's reminders: whether a click took the request past its claim. A claim alone
    is not a decision, since it can be abandoned. Raises when DynamoDB fails."""
    item = dynamodb.get_item(TableName=config.get_config().requester_table_name, Key=Lock(channel_id, ts).key, ConsistentRead=True).get(
        "Item", {}
    )
    return item.get("phase") in (_s(GRANTING), _s(DONE))


def claim(client: WebClient, channel_id: str, ts: str, clicker_slack_id: str) -> Lock | None:
    """Takes the request for this click, or tells the clicker why not and returns None."""
    lock = Lock(channel_id, ts)
    try:
        won = lock.claim()
    except Exception as e:
        logger.exception(f"Could not take the click lock: {e}", extra=lock.where | {"slack_user_id": clicker_slack_id})
        _ask_to_retry(client, lock, clicker_slack_id)
        return None
    if not won:
        slack_helpers.post_ephemeral(client, channel_id, clicker_slack_id, slack_helpers.ALREADY_DECIDED_REPLY)
        return None
    # The lock alone misses a card the revoker expired, which takes no lock, and a stale takeover after a
    # Discard whose done write failed: a click queued behind either must not act on it.
    try:
        message = slack_helpers.get_message_from_timestamp(channel_id, ts, client)
    except Exception as e:
        logger.exception(f"Could not read the request message: {e}", extra=lock.where | {"slack_user_id": clicker_slack_id})
        message = None
    else:
        if message is None:
            logger.warning("The request message was not found", extra=lock.where | {"slack_user_id": clicker_slack_id})
    if message is None:
        lock.release()
        _ask_to_retry(client, lock, clicker_slack_id)
        return None
    if slack_helpers.shows_decision(message):
        logger.info("The request was decided before this click", extra=lock.where)
        lock.finish()
        slack_helpers.post_ephemeral(client, channel_id, clicker_slack_id, slack_helpers.ALREADY_DECIDED_REPLY)
        return None
    return lock


def _ask_to_retry(client: WebClient, lock: Lock, clicker_slack_id: str) -> None:
    try:
        client.chat_postEphemeral(channel=lock.where["channel_id"], user=clicker_slack_id, text=lazy_runner.CLICK_FAILED)
    except Exception as e:
        logger.exception(f"Could not tell the clicker to try again: {e}", extra=lock.where)
