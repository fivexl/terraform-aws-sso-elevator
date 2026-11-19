"""Bolt lazy listeners that never put Slack's secrets in the async event.

Bolt's own runner re-invokes the Lambda with the whole API Gateway event, so a failed run mailed Slack's
token, response URLs and signature to the dead-letter topic. See docs/architecture.md#deferred-slack-runs."""

import json
import re
import secrets
import time
from typing import Any, Callable

import botocore.config
from botocore.exceptions import ClientError
from slack_bolt import App, BoltRequest
from slack_bolt.adapter.aws_lambda import SlackRequestHandler
from slack_bolt.lazy_listener import LazyListenerRunner
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier

import config

logger = config.get_logger(service="lazy_runner")

# Storing and invoking run before Slack's 3 s ack, so they fail fast rather than make it late.
BOTO_CONFIG = botocore.config.Config(connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 2})
SLACK_TIMEOUT_SECONDS = 1

REFERENCE_SOURCE = "sso-elevator/requester-lazy-ref"
LAZY_REF = re.compile(r"lazy#[0-9a-f]{32}")
SECRET_FIELDS = ("token", "response_url", "response_urls")
ITEM_TTL_SECONDS = 3600

CLICK_FAILED = "Could not process your click right now, please try again"
SUBMIT_FAILED = "Could not submit your access request right now, please try again"
MAYBE_LOST = "Your click may not have gone through; if nothing happens within a minute, try again."


def _where(ref: str, listener: str | None, body: dict) -> dict:
    """What a log line may say about a deferred run: never the payload."""
    return {
        "key_suffix": ref[-8:],
        "listener": listener,
        "channel_id": body.get("channel", {}).get("id"),
        "message_ts": body.get("message", {}).get("ts"),
        "slack_user_id": body.get("user", {}).get("id"),
    }


class StoredLazyRunner(LazyListenerRunner):
    """Stores the verified body, minus Slack's secrets and re-signed with our signing secret, then
    invokes the Lambda with only a reference to it. run_deferred runs it."""

    def __init__(self, dynamodb: Any, lambda_client: Any, table_name: str, signing_secret: Callable[[], str]) -> None:  # noqa: ANN401
        self.dynamodb = dynamodb
        self.lambda_client = lambda_client
        self.table_name = table_name
        self.signing_secret = signing_secret
        self.logger = logger

    def start(self, function: Callable[..., None], request: BoltRequest) -> None:  # noqa: ARG002
        body = {k: v for k, v in request.body.items() if k not in SECRET_FIELDS}
        raw_body = json.dumps(body)
        timestamp = str(int(time.time()))
        ref = f"lazy#{secrets.token_hex(16)}"
        listener = request.lazy_function_name
        where = _where(ref, listener, body)
        failed = CLICK_FAILED if body.get("type") == "block_actions" else SUBMIT_FAILED
        try:
            self.dynamodb.put_item(
                TableName=self.table_name,
                Item={
                    "pk": {"S": ref},
                    "kind": {"S": "lazy"},
                    "body": {"S": raw_body},
                    "function": {"S": listener},
                    "signature": {"S": SignatureVerifier(self.signing_secret()).generate_signature(timestamp=timestamp, body=raw_body)},
                    "timestamp": {"S": timestamp},
                    "created_at": {"N": timestamp},
                    "expires_at": {"N": str(int(timestamp) + ITEM_TTL_SECONDS)},
                },
            )
        except Exception as e:
            logger.exception(f"Could not store a deferred run: {e}", extra=where)
            self._tell_user(request, where, failed)
            return

        reference = {
            "source": REFERENCE_SOURCE,
            "version": 1,
            "lazy_ref": ref,
            "listener": listener,
            "slack_user_id": where["slack_user_id"],
        }
        reference |= {k: where[k] for k in ("channel_id", "message_ts") if where[k]}
        try:
            self.lambda_client.invoke(
                FunctionName=request.context["aws_lambda_invoked_function_arn"],
                InvocationType="Event",
                Payload=json.dumps(reference),
            )
        except ClientError as e:
            logger.exception(f"Lambda rejected the deferred run's invoke: {e}", extra=where)
            # Lambda answered: a 4xx was never queued; a 5xx might have been, so the item stays for it.
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500) < 500:  # noqa: PLR2004
                self._delete(ref, where)
                self._tell_user(request, where, failed)
            else:
                self._tell_user(request, where, MAYBE_LOST)
        except Exception as e:
            # A timeout can hide an invoke Lambda accepted; the run then finds its item.
            logger.exception(f"Deferred run's invoke has an unknown outcome: {e}", extra=where)
            self._tell_user(request, where, MAYBE_LOST)

    def warm(self) -> None:
        """Opens the DynamoDB connection after a SnapStart restore, best effort, so the first click doesn't pay for it."""
        try:
            self.dynamodb.delete_item(TableName=self.table_name, Key={"pk": {"S": "warmup"}})
        except Exception as e:
            logger.exception(f"Could not warm the DynamoDB client: {e}")

    def _delete(self, ref: str, where: dict) -> None:
        try:
            self.dynamodb.delete_item(TableName=self.table_name, Key={"pk": {"S": ref}})
        except Exception as e:
            logger.exception(f"Could not delete a deferred run that never started, its TTL removes it: {e}", extra=where)

    def _tell_user(self, request: BoltRequest, where: dict, text: str) -> None:
        """Ephemeral for a button click, whose buttons stay live; a DM for a shortcut or a form."""
        client = WebClient(token=request.context.bot_token, timeout=SLACK_TIMEOUT_SECONDS)
        try:
            if request.body.get("type") == "block_actions" and where["channel_id"]:
                client.chat_postEphemeral(channel=where["channel_id"], user=where["slack_user_id"], text=text)
            else:
                client.chat_postMessage(channel=where["slack_user_id"], text=text)
        except Exception as e:
            logger.exception(f"Could not tell the user a deferred run did not start: {e}", extra=where)


class SlackHandler(SlackRequestHandler):
    """Bolt's handler installs its own lazy runner on the shared app every time one is built."""

    def __init__(self, app: App, runner: StoredLazyRunner) -> None:
        super().__init__(app)
        app.listener_runner.lazy_listener_runner = runner


def run_deferred(app: App, runner: StoredLazyRunner, event: dict) -> dict:
    """Run the lazy listener a reference message names. Deleting the item is the read, so a
    redelivered reference finds nothing. The request still has to pass verify_slack_signature."""
    ref = event.get("lazy_ref")
    if not isinstance(ref, str) or not LAZY_REF.fullmatch(ref):
        logger.warning("Dropped a deferred run with a malformed lazy_ref")
        return {"statusCode": 400}
    where = {"key_suffix": ref[-8:], "listener": event.get("listener")}
    try:
        item = runner.dynamodb.delete_item(
            TableName=runner.table_name,
            Key={"pk": {"S": ref}},
            ConditionExpression="kind = :lazy",
            ExpressionAttributeValues={":lazy": {"S": "lazy"}},
            ReturnValues="ALL_OLD",
        )["Attributes"]
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            logger.info("Dropped a deferred run whose item is gone: it already ran, expired or never existed", extra=where)
            return {"statusCode": 200}
        logger.exception(f"Could not load a deferred run: {e}", extra=where)
        raise
    # Without a function name Bolt would start every lazy listener again instead of running one.
    if not item["function"]["S"]:
        logger.warning("Dropped a deferred run without a function name", extra=where)
        return {"statusCode": 400}
    request = BoltRequest(
        body=item["body"]["S"],
        headers={
            "content-type": "application/json",
            "x-slack-signature": item["signature"]["S"],
            "x-slack-request-timestamp": item["timestamp"]["S"],
            "x-slack-bolt-lazy-only": "1",
            "x-slack-bolt-lazy-function-name": item["function"]["S"],
        },
    )
    return {"statusCode": app.dispatch(request).status}
