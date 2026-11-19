"""Deferred Slack runs: the stored item and the reference message carry no Slack secret, and the deferred
run still has to pass verify_slack_signature. Every request goes through main.lambda_handler and a real Bolt app."""

import hashlib
import hmac
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import botocore.exceptions
import pytest

import lazy_runner

SIGNING_SECRET = "signing-secret-sentinel"
TOKEN = "verification-token-sentinel"
RESPONSE_URL = "https://hooks.slack.test/actions/response-url-sentinel"
VIEW_RESPONSE_URL = "https://hooks.slack.test/app/view-response-url-sentinel"
AUTH_TEST = {"ok": True, "team_id": "T1", "user_id": "UBOT", "bot_id": "B1", "team": "t", "user": "bot", "url": "https://x.slack.com/"}
CONTEXT = SimpleNamespace(
    function_name="requester",
    invoked_function_arn="arn:aws:lambda:us-east-1:111111111111:function:requester:live",
    get_remaining_time_in_millis=lambda: 600_000,
)
# Registration order in main.py; Approve and Discard share handle_button_click.
LAZY_LISTENERS = [
    "load_select_options_for_account_access_request",
    "load_select_options_for_group_access_request",
    "handle_button_click",
    "handle_button_click",
    "handle_request_for_access_submittion",
    "handle_request_for_group_access_submittion",
]


def _shortcut(callback_id: str) -> dict:
    return {"type": "shortcut", "callback_id": callback_id, "trigger_id": "trigger-1", "team": {"id": "T1"}, "user": {"id": "U1"}}


def _button(action_id: str) -> dict:
    return {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "channel": {"id": "C1"},
        "message": {"ts": "1700000000.000100", "text": "request"},
        "container": {"type": "message", "message_ts": "1700000000.000100", "channel_id": "C1"},
        "trigger_id": "trigger-1",
        "response_url": RESPONSE_URL,
        "actions": [{"action_id": action_id, "type": "button", "value": "x"}],
    }


def _view(callback_id: str) -> dict:
    return {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "trigger_id": "trigger-1",
        "view": {"id": "V1", "type": "modal", "callback_id": callback_id, "state": {"values": {}}},
        "response_urls": [{"block_id": "b", "action_id": "a", "channel_id": "C1", "response_url": VIEW_RESPONSE_URL}],
    }


PAYLOADS = [
    _shortcut("request_for_access"),
    _shortcut("request_for_group_membership"),
    _button("approve"),
    _button("discard"),
    _view("request_for__account_access_submitted"),
    _view("request_for_group_access_submitted"),
]


def _slack_event(payload: dict, *, timestamp: int, secret: str = SIGNING_SECRET, extra_headers: dict | None = None) -> dict:
    """A REST API proxy event as API Gateway delivers Slack's POST, signed by Slack timestamp seconds."""
    body = urlencode({"payload": json.dumps(payload | {"token": TOKEN})})
    signature = "v0=" + hmac.new(secret.encode(), f"v0:{timestamp}:{body}".encode(), hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": str(timestamp),
        "X-Slack-Signature": signature,
    } | (extra_headers or {})
    return {
        "resource": "/access-requester",
        "path": "/access-requester",
        "httpMethod": "POST",
        "headers": headers,
        "multiValueHeaders": {k: [v] for k, v in headers.items()},
        "requestContext": {"httpMethod": "POST", "resourcePath": "/access-requester", "stage": "default"},
        "body": body,
        "isBase64Encoded": False,
    }


class FakeTable:
    """DynamoDB's low-level put_item and delete_item, including the conditional delete."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.put_latency = self.put_error = None

    def put_item(self, TableName, Item):  # noqa: N803, ARG002, ANN001, ANN201
        if self.put_latency:
            time.sleep(self.put_latency)
        if self.put_error:
            raise self.put_error
        self.items[Item["pk"]["S"]] = Item

    def delete_item(self, TableName, Key, ConditionExpression=None, ExpressionAttributeValues=None, ReturnValues=None):  # noqa: N803, ARG002, ANN001, ANN201
        item = self.items.get(Key["pk"]["S"])
        if ConditionExpression and (item is None or item["kind"] != ExpressionAttributeValues[":lazy"]):
            raise botocore.exceptions.ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "DeleteItem")
        self.items.pop(Key["pk"]["S"], None)
        return {"Attributes": item} if ReturnValues == "ALL_OLD" and item else {}


@pytest.fixture
def env(monkeypatch):
    """main imported with a real Bolt app, every listener's own code swapped for a recorder."""
    monkeypatch.delenv("AWS_LAMBDA_INITIALIZATION_TYPE", raising=False)
    secrets_by_name = {"/test/slack-bot-token": "xoxb-test", "/test/slack-signing-secret": SIGNING_SECRET}
    aws_client = MagicMock()
    aws_client.get_parameter.side_effect = lambda Name, WithDecryption: {"Parameter": {"Value": secrets_by_name[Name]}}  # noqa: ARG005, N803
    with (
        patch.dict("sys.modules"),
        patch("boto3.Session") as mock_session,
        patch("boto3._get_default_session") as mock_default_session,
        patch("sso.describe_sso_instance", return_value=MagicMock(identity_store_id="d-1234")),
        patch("slack_sdk.WebClient.auth_test", autospec=True, return_value=MagicMock(data=AUTH_TEST)),
        patch.object(lazy_runner, "WebClient") as slack,
    ):
        for name in ("main", "group", "cli_auth"):
            sys.modules.pop(name, None)
        mock_session.return_value.client.return_value = aws_client
        mock_default_session.return_value.client.return_value = aws_client
        import main

        table, lambda_client, calls = FakeTable(), MagicMock(), []
        main.lazy.dynamodb, main.lazy.lambda_client = table, lambda_client
        lazy_listeners = [listener for listener in main.app._listeners if listener.lazy_functions]
        names = []
        for index, listener in enumerate(lazy_listeners):
            names.extend(f.__name__ for f in listener.lazy_functions)
            listener.ack_function, listener.arg_names = (lambda ack: ack()), ["ack"]
            listener.lazy_functions = [_recorder(listener.lazy_functions[0].__name__, index, calls)]
        assert names == LAZY_LISTENERS
        yield SimpleNamespace(main=main, table=table, lambda_client=lambda_client, calls=calls, slack=slack.return_value)


def _recorder(name: str, index: int, calls: list):  # noqa: ANN202
    def record(body: dict) -> None:
        calls.append((index, name, body))

    record.__name__ = name
    return record


def _reference(env: SimpleNamespace) -> dict:
    (invoke,) = env.lambda_client.invoke.call_args_list
    assert invoke.kwargs["FunctionName"] == CONTEXT.invoked_function_arn
    assert invoke.kwargs["InvocationType"] == "Event"
    return json.loads(invoke.kwargs["Payload"])


@pytest.mark.parametrize("index", range(len(PAYLOADS)))
def test_each_lazy_listener_runs_from_a_secret_free_item(env, index):
    payload = PAYLOADS[index]
    slack_timestamp = int(time.time()) - 100
    event = _slack_event(payload, timestamp=slack_timestamp)
    slack_signature = event["headers"]["X-Slack-Signature"]

    assert env.main.lambda_handler(event, CONTEXT)["statusCode"] == 200  # noqa: PLR2004
    assert env.calls == []
    reference = _reference(env)
    (item,) = env.table.items.values()
    for stored in (json.dumps(item), json.dumps(reference)):
        for secret in (TOKEN, RESPONSE_URL, VIEW_RESPONSE_URL, "response_url", slack_signature, str(slack_timestamp), SIGNING_SECRET):
            assert secret not in stored
    assert "trigger-1" in item["body"]["S"]

    expected = {"source": "sso-elevator/requester-lazy-ref", "version": 1, "lazy_ref": item["pk"]["S"], "listener": LAZY_LISTENERS[index]}
    expected |= {"slack_user_id": "U1"}
    if payload["type"] == "block_actions":
        expected |= {"channel_id": "C1", "message_ts": "1700000000.000100"}
    assert reference == expected

    assert env.main.lambda_handler(reference, CONTEXT) == {"statusCode": 200}
    clean = {k: v for k, v in payload.items() if k not in ("response_url", "response_urls")}
    assert env.calls == [(index, LAZY_LISTENERS[index], clean)]
    assert env.table.items == {}
    assert env.lambda_client.invoke.call_count == 1  # the deferred run started nothing

    # A redelivered reference finds its item gone.
    assert env.main.lambda_handler(reference, CONTEXT) == {"statusCode": 200}
    assert len(env.calls) == 1


def test_missing_item_is_dropped(env):
    reference = {
        "source": "sso-elevator/requester-lazy-ref",
        "version": 1,
        "lazy_ref": "lazy#" + "0" * 32,
        "listener": "handle_button_click",
    }
    assert env.main.lambda_handler(reference, CONTEXT) == {"statusCode": 200}
    assert env.calls == []


@pytest.mark.parametrize(
    "lazy_ref", ["lazy#" + "0" * 31, "lazy#" + "A" * 32, "lazy#" + "0" * 32 + "\n", "request#C1#1.2", "", None, 7, ["lazy#" + "0" * 32]]
)
def test_malformed_lazy_ref_is_rejected_before_dynamodb(env, lazy_ref):
    env.table.delete_item = MagicMock(side_effect=AssertionError("DynamoDB read for a malformed lazy_ref"))
    assert env.main.lambda_handler({"lazy_ref": lazy_ref}, CONTEXT) == {"statusCode": 400}
    assert env.calls == []


def test_forged_unsigned_lambda_event_with_lazy_headers_is_rejected(env):
    """What a principal with only lambda:InvokeFunction can send: Bolt's old lazy-event shape, unsigned."""
    lazy_headers = {"x-slack-bolt-lazy-only": "1", "x-slack-bolt-lazy-function-name": "handle_button_click"}
    event = _slack_event(_button("approve"), timestamp=int(time.time()), secret="not-the-signing-secret", extra_headers=lazy_headers)
    assert env.main.lambda_handler(event, CONTEXT)["statusCode"] == 401  # noqa: PLR2004
    del event["headers"]["X-Slack-Signature"], event["multiValueHeaders"]["X-Slack-Signature"]
    assert env.main.lambda_handler(event, CONTEXT)["statusCode"] == 401  # noqa: PLR2004
    assert env.calls == []
    env.lambda_client.invoke.assert_not_called()


@pytest.mark.parametrize(
    "tamper",
    [
        lambda item: item["body"].update(S=item["body"]["S"].replace('"U1"', '"U2"')),
        lambda item: item["timestamp"].update(S=str(int(item["timestamp"]["S"]) - 301)),
    ],
    ids=["edited-body", "outside-signature-window"],
)
def test_tampered_or_stale_item_fails_verification(env, tamper):
    env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)
    (item,) = env.table.items.values()
    tamper(item)
    assert env.main.lambda_handler(_reference(env), CONTEXT) == {"statusCode": 401}
    assert env.calls == []


def test_deferred_run_raises_when_dynamodb_fails(env):
    env.table.delete_item = MagicMock(side_effect=botocore.exceptions.ClientError({"Error": {"Code": "InternalServerError"}}, "DeleteItem"))
    with pytest.raises(botocore.exceptions.ClientError):
        env.main.lambda_handler({"lazy_ref": "lazy#" + "0" * 32}, CONTEXT)


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------

STORE_ERROR = botocore.exceptions.ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")


def test_button_click_whose_store_fails_gets_an_ephemeral_and_logs_no_payload(env):
    env.table.put_error = STORE_ERROR
    with patch.object(lazy_runner.logger, "exception") as log_exception:
        assert env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)["statusCode"] == 200  # noqa: PLR2004

    env.slack.chat_postEphemeral.assert_called_once_with(channel="C1", user="U1", text=lazy_runner.CLICK_FAILED)
    env.lambda_client.invoke.assert_not_called()
    (log,) = log_exception.call_args_list
    assert set(log.kwargs["extra"]) == {"key_suffix", "listener", "channel_id", "message_ts", "slack_user_id"}
    assert TOKEN not in str(log) and RESPONSE_URL not in str(log) and "trigger-1" not in str(log)


@pytest.mark.parametrize("payload", [_shortcut("request_for_access"), _view("request_for__account_access_submitted")])
def test_form_or_shortcut_whose_store_fails_gets_a_dm(env, payload):
    env.table.put_error = STORE_ERROR
    env.main.lambda_handler(_slack_event(payload, timestamp=int(time.time())), CONTEXT)
    env.slack.chat_postMessage.assert_called_once_with(channel="U1", text=lazy_runner.SUBMIT_FAILED)
    env.lambda_client.invoke.assert_not_called()


def test_rejected_invoke_deletes_the_item_and_tells_the_user(env):
    env.lambda_client.invoke.side_effect = botocore.exceptions.ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "Invoke"
    )
    env.main.lambda_handler(_slack_event(_button("discard"), timestamp=int(time.time())), CONTEXT)
    assert env.table.items == {}
    env.slack.chat_postEphemeral.assert_called_once_with(channel="C1", user="U1", text=lazy_runner.CLICK_FAILED)


@pytest.mark.parametrize(
    "error",
    [
        botocore.exceptions.ReadTimeoutError(endpoint_url="https://lambda"),
        botocore.exceptions.ClientError({"Error": {"Code": "ServiceException"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "Invoke"),
    ],
    ids=["timeout", "5xx"],
)
def test_invoke_with_unknown_outcome_keeps_the_item(env, error):
    env.lambda_client.invoke.side_effect = error
    env.main.lambda_handler(_slack_event(_view("request_for_group_access_submitted"), timestamp=int(time.time())), CONTEXT)
    assert len(env.table.items) == 1
    env.slack.chat_postMessage.assert_called_once_with(channel="U1", text=lazy_runner.MAYBE_LOST)


def test_ack_path_clients_fail_fast(env):
    for service in ("dynamodb", "lambda"):
        assert ((service,), {"config": lazy_runner.BOTO_CONFIG}) in env.main.session.client.call_args_list
    assert (lazy_runner.BOTO_CONFIG.connect_timeout, lazy_runner.BOTO_CONFIG.read_timeout) == (1, 1)
    assert lazy_runner.BOTO_CONFIG.retries == {"total_max_attempts": 2}
    lazy_runner.WebClient.reset_mock()
    env.table.put_error = STORE_ERROR
    env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)
    lazy_runner.WebClient.assert_called_once_with(token="xoxb-test", timeout=lazy_runner.SLACK_TIMEOUT_SECONDS)


def _sleep_then(seconds: float, error: Exception | None = None):  # noqa: ANN202
    def call(*_args, **_kwargs) -> None:
        time.sleep(seconds)
        if error:
            raise error

    return call


@pytest.mark.parametrize(
    ("put_latency", "put_error", "invoke", "slack_latency"),
    [
        (0.9, None, _sleep_then(0.9), 0),
        (0.5, None, _sleep_then(1.0, botocore.exceptions.ReadTimeoutError(endpoint_url="https://lambda")), 0.9),
        (1.0, STORE_ERROR, _sleep_then(0), 0.9),
    ],
    ids=["stored-and-invoked", "invoke-timed-out", "store-failed"],
)
def test_slack_gets_its_answer_within_3_seconds(env, put_latency, put_error, invoke, slack_latency):
    """Slow calls, each answering within its 1 s timeout, still leave the ack inside Slack's 3 s."""
    env.table.put_latency, env.table.put_error = put_latency, put_error
    env.lambda_client.invoke.side_effect = invoke
    env.slack.chat_postEphemeral.side_effect = _sleep_then(slack_latency)
    started = time.monotonic()
    assert env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)["statusCode"] == 200  # noqa: PLR2004
    assert time.monotonic() - started < 3  # noqa: PLR2004
