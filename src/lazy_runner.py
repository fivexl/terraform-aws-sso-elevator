"""Bolt lazy listeners that never put Slack's secrets in the async event.

Bolt's own runner re-invokes the Lambda with the whole API Gateway event, so a run that timed out or crashed
mailed Slack's token, response URLs and signature to the dead-letter topic. See docs/architecture.md#deferred-slack-runs."""

import json
import re
import secrets
import time
from typing import Any, Callable

import botocore.config
from botocore.exceptions import ClientError
from slack_bolt import App, BoltRequest
from slack_bolt.adapter.aws_lambda import SlackRequestHandler
from slack_bolt.adapter.aws_lambda.handler import to_bolt_request
from slack_bolt.lazy_listener import LazyListenerRunner
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier

import config

logger = config.get_logger(service="lazy_runner")

# Storing, invoking and the "try again" message all run before Slack's 3 s ack: one short attempt each.
ACK_BOTO_CONFIG = botocore.config.Config(connect_timeout=0.5, read_timeout=0.5, retries={"total_max_attempts": 1})
SLACK_TIMEOUT_SECONDS = 0.5
# One attempt: a retried DeleteItem after a lost response would find the item gone and drop the run
# silently. Raising instead sends the reference to the dead-letter topic.
DEFERRED_BOTO_CONFIG = botocore.config.Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1})

REFERENCE_SOURCE = "sso-elevator/requester-lazy-ref"
LAZY_REF = re.compile(r"lazy#[0-9a-f]{32}")
SECRET_FIELDS = ("token", "response_url", "response_urls")
# Signed into every stored body. Slack never sends it, so a stored body replayed to the public route is refused.
DEFERRED_MARKER = "sso_elevator_deferred"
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


def _is_condition_failure(error: Exception) -> bool:
    return isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def carries_deferred_marker(event: dict) -> bool:
    """Whether an API Gateway event's body, parsed as Bolt parses it, is one of our stored bodies.
    An event Bolt cannot parse either is left for Bolt to refuse."""
    try:
        body = to_bolt_request(event).body
    except Exception:
        return False
    return isinstance(body, dict) and DEFERRED_MARKER in body


class StoredLazyRunner(LazyListenerRunner):
    """Stores the verified body, minus Slack's secrets and re-signed with our signing secret, then
    invokes the Lambda with only a reference to it. run_deferred runs it."""

    def __init__(  # noqa: PLR0913
        self,
        dynamodb: Any,  # noqa: ANN401
        deferred_dynamodb: Any,  # noqa: ANN401
        lambda_client: Any,  # noqa: ANN401
        table_name: str,
        function_name: str,
        signing_secret: Callable[[], str],
    ) -> None:
        self.dynamodb = dynamodb
        self.deferred_dynamodb = deferred_dynamodb
        self.lambda_client = lambda_client
        self.function_name = function_name
        self.table_name = table_name
        self.signing_secret = signing_secret
        self.logger = logger

    def start(self, function: Callable[..., None], request: BoltRequest) -> None:  # noqa: ARG002
        body = {k: v for k, v in request.body.items() if k not in SECRET_FIELDS} | {DEFERRED_MARKER: True}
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
        """Opens the ack path's connections after a SnapStart restore, best effort, so the first click doesn't pay for them."""
        try:
            self.dynamodb.delete_item(TableName=self.table_name, Key={"pk": {"S": "warmup"}})
        except Exception as e:
            logger.exception(f"Could not warm the DynamoDB client: {e}")
        try:
            self.lambda_client.invoke(FunctionName=self.function_name, InvocationType="DryRun")
        except Exception as e:
            logger.exception(f"Could not warm the Lambda client: {e}")

    def _delete(self, ref: str, where: dict) -> None:
        try:
            self.dynamodb.delete_item(TableName=self.table_name, Key={"pk": {"S": ref}})
        except Exception as e:
            logger.exception(f"Could not delete a deferred run that never started, its TTL removes it: {e}", extra=where)

    def _tell_user(self, request: BoltRequest, where: dict, text: str) -> None:
        """Ephemeral for a button click, whose buttons stay live; a DM for a shortcut or a form."""
        client = WebClient(token=request.context.bot_token, timeout=SLACK_TIMEOUT_SECONDS, retry_handlers=[])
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
        item = runner.deferred_dynamodb.delete_item(
            TableName=runner.table_name,
            Key={"pk": {"S": ref}},
            ConditionExpression="kind = :lazy",
            ExpressionAttributeValues={":lazy": {"S": "lazy"}},
            ReturnValues="ALL_OLD",
        )["Attributes"]
    except Exception as e:
        if _is_condition_failure(e):
            logger.info("Dropped a deferred run whose item is gone: it already ran, expired or never existed", extra=where)
            return {"statusCode": 200}
        logger.exception(f"Could not load a deferred run: {e}", extra=where)
        raise
    # Without a function name Bolt would start every lazy listener again instead of running one.
    if not item["function"]["S"]:
        logger.warning("Dropped a deferred run without a function name", extra=where)
        return {"statusCode": 400}
    if json.loads(item["body"]["S"]).get(DEFERRED_MARKER) is not True:
        logger.warning("Dropped a deferred run whose body lacks the deferred marker", extra=where)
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
    # Bolt catches listener errors, and a status is not a Lambda error: only a timeout, a crash or a failed
    # DeleteItem reaches the dead-letter topic.
    status = app.dispatch(request).status
    if status != 200:  # noqa: PLR2004
        logger.warning(f"Deferred run was refused with status {status}, such as a stale or edited item", extra=where)
    return {"statusCode": status}
