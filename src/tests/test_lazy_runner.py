"""Deferred Slack runs: the stored item and the reference message carry no Slack secret, and the deferred
run still has to pass verify_slack_signature. Every request goes through main.lambda_handler and a real Bolt app."""

import hashlib
import hmac
import json
import socket
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import botocore.exceptions
import botocore.session
import pytest
from slack_sdk import WebClient

import lazy_runner

from .fake_dynamodb import FakeTable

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


@pytest.fixture
def bolt(monkeypatch):
    """main imported with a real Bolt app and its real listeners."""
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
        for name in ("main", "group", "click_lock", "cli_auth"):
            sys.modules.pop(name, None)
        mock_session.return_value.client.return_value = aws_client
        mock_default_session.return_value.client.return_value = aws_client
        import main

        table, lambda_client = FakeTable(), MagicMock()
        main.lazy.dynamodb, main.lazy.deferred_dynamodb, main.lazy.lambda_client = table, table, lambda_client
        yield SimpleNamespace(main=main, table=table, lambda_client=lambda_client, slack=slack.return_value)


@pytest.fixture
def env(bolt):
    """bolt, with every listener's own code swapped for a recorder."""
    calls = []
    lazy_listeners = [listener for listener in bolt.main.app._listeners if listener.lazy_functions]
    names = []
    for index, listener in enumerate(lazy_listeners):
        names.extend(f.__name__ for f in listener.lazy_functions)
        listener.ack_function, listener.arg_names = (lambda ack: ack()), ["ack"]
        listener.lazy_functions = [_recorder(listener.lazy_functions[0].__name__, index, calls)]
    assert names == LAZY_LISTENERS
    bolt.calls = calls
    return bolt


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
    clean = {k: v for k, v in payload.items() if k not in ("response_url", "response_urls")} | {lazy_runner.DEFERRED_MARKER: True}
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
    with patch.object(lazy_runner.logger, "warning") as warning:
        assert env.main.lambda_handler(_reference(env), CONTEXT) == {"statusCode": 401}
    assert env.calls == []
    assert "status 401" in warning.call_args.args[0]


def _signed_item(env: SimpleNamespace, body: dict) -> dict:
    """Store body as the runner would, signed with the signing secret but without adding the marker."""
    raw_body, timestamp = json.dumps(body), str(int(time.time()))
    ref = "lazy#" + "1" * 32
    signature = "v0=" + hmac.new(SIGNING_SECRET.encode(), f"v0:{timestamp}:{raw_body}".encode(), hashlib.sha256).hexdigest()
    env.table.items[ref] = {
        "pk": {"S": ref},
        "kind": {"S": "lazy"},
        "body": {"S": raw_body},
        "function": {"S": "handle_button_click"},
        "signature": {"S": signature},
        "timestamp": {"S": timestamp},
    }
    return {"lazy_ref": ref, "listener": "handle_button_click"}


def test_deferred_run_requires_the_marker(env):
    clean = {k: v for k, v in _button("approve").items() if k != "response_url"}
    assert env.main.lambda_handler(_signed_item(env, clean), CONTEXT) == {"statusCode": 400}
    assert env.calls == []


def _replay(item: dict) -> dict:
    """A stored item sent to the public Slack route, as someone who can read the table could."""
    headers = {
        "Content-Type": "application/json",
        "X-Slack-Request-Timestamp": item["timestamp"]["S"],
        "X-Slack-Signature": item["signature"]["S"],
    }
    return {
        "resource": "/access-requester",
        "path": "/access-requester",
        "httpMethod": "POST",
        "headers": headers,
        "multiValueHeaders": {k: [v] for k, v in headers.items()},
        "requestContext": {"httpMethod": "POST", "resourcePath": "/access-requester", "stage": "default"},
        "body": item["body"]["S"],
        "isBase64Encoded": False,
    }


def test_stored_item_replayed_to_the_slack_route_is_refused(env):
    env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)
    (item,) = env.table.items.values()
    env.lambda_client.invoke.reset_mock()
    with patch.object(env.main.logger, "warning") as warning:
        assert env.main.lambda_handler(_replay(item), CONTEXT)["statusCode"] == 401  # noqa: PLR2004
    warning.assert_called_once()
    assert env.calls == []
    assert len(env.table.items) == 1
    env.lambda_client.invoke.assert_not_called()


def test_slack_signed_request_carrying_the_marker_is_refused(env):
    event = _slack_event(_button("approve") | {lazy_runner.DEFERRED_MARKER: True}, timestamp=int(time.time()))
    assert env.main.lambda_handler(event, CONTEXT)["statusCode"] == 401  # noqa: PLR2004
    assert env.table.items == {}
    env.lambda_client.invoke.assert_not_called()


@pytest.mark.parametrize("index", range(len(PAYLOADS)))
def test_real_slack_payloads_do_not_carry_the_marker(index):
    assert not lazy_runner.carries_deferred_marker(_slack_event(PAYLOADS[index], timestamp=int(time.time())))


def test_marker_text_typed_into_a_form_is_not_the_marker(env):
    view = _view("request_for__account_access_submitted")
    view["view"]["state"]["values"] = {"reason": {"text": {"type": "plain_text_input", "value": lazy_runner.DEFERRED_MARKER}}}
    assert env.main.lambda_handler(_slack_event(view, timestamp=int(time.time())), CONTEXT)["statusCode"] == 200  # noqa: PLR2004
    assert len(env.table.items) == 1


@pytest.mark.parametrize(
    "error",
    [
        botocore.exceptions.ClientError({"Error": {"Code": "InternalServerError"}}, "DeleteItem"),
        botocore.exceptions.ReadTimeoutError(endpoint_url="https://dynamodb"),
    ],
    ids=["5xx", "lost-response"],
)
def test_deferred_run_raises_when_dynamodb_fails(env, error):
    """Raising sends the reference to the dead-letter topic; a retry would have found the item gone."""
    env.main.lazy.deferred_dynamodb = MagicMock()
    env.main.lazy.deferred_dynamodb.delete_item.side_effect = error
    with pytest.raises(type(error)):
        env.main.lambda_handler({"lazy_ref": "lazy#" + "0" * 32}, CONTEXT)


def test_deferred_run_whose_listener_raises_returns_normally(env):
    """Bolt catches a listener's error, so the run ends without a Lambda error and nothing reaches the dead-letter topic."""
    env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)
    reference = _reference(env)

    def handle_button_click(body: dict) -> None:
        env.calls.append(body)
        raise RuntimeError("listener failed")

    for listener in env.main.app._listeners:
        if listener.lazy_functions and listener.lazy_functions[0].__name__ == "handle_button_click":
            listener.lazy_functions = [handle_button_click]

    assert env.main.lambda_handler(reference, CONTEXT) == {"statusCode": 200}
    assert len(env.calls) == 1
    assert env.table.items == {}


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
    client_configs = [call.kwargs.get("config") for call in env.main.session.client.call_args_list]
    assert client_configs.count(lazy_runner.ACK_BOTO_CONFIG) == 2  # noqa: PLR2004 -- DynamoDB and Lambda
    assert lazy_runner.DEFERRED_BOTO_CONFIG in client_configs
    ack, deferred = lazy_runner.ACK_BOTO_CONFIG, lazy_runner.DEFERRED_BOTO_CONFIG
    assert (ack.connect_timeout, ack.read_timeout, ack.retries) == (0.5, 0.5, {"total_max_attempts": 1})
    assert (deferred.read_timeout, deferred.retries) == (5, {"total_max_attempts": 1})
    lazy_runner.WebClient.reset_mock()
    env.table.put_error = STORE_ERROR
    env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)
    lazy_runner.WebClient.assert_called_once_with(token="xoxb-test", timeout=0.5, retry_handlers=[])


@pytest.fixture
def silent_endpoint():
    """A local socket that accepts connections and never answers."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        yield f"http://127.0.0.1:{server.getsockname()[1]}"


def _real_client(service: str, endpoint: str):  # noqa: ANN202
    return botocore.session.get_session().create_client(
        service,
        region_name="us-east-1",
        endpoint_url=endpoint,
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106
        config=lazy_runner.ACK_BOTO_CONFIG,
    )


@pytest.mark.parametrize(("silent", "first_failure"), [("dynamodb", "Could not store"), ("lambda", "unknown outcome")])
def test_slack_gets_its_answer_well_within_3_seconds_when_aws_and_slack_never_answer(
    env, silent_endpoint, silent, first_failure, monkeypatch
):
    """Real botocore and Slack clients, with the ack path's own configs, against a socket that never answers."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(env.main.lazy, "table_name", "requester")
    monkeypatch.setattr(env.main.lazy, "dynamodb" if silent == "dynamodb" else "lambda_client", _real_client(silent, silent_endpoint))
    monkeypatch.setattr(lazy_runner, "WebClient", lambda **kwargs: WebClient(base_url=f"{silent_endpoint}/api/", **kwargs))
    started = time.monotonic()
    with patch.object(lazy_runner.logger, "exception") as log_exception:
        assert env.main.lambda_handler(_slack_event(_button("approve"), timestamp=int(time.time())), CONTEXT)["statusCode"] == 200  # noqa: PLR2004
    assert time.monotonic() - started < 2  # noqa: PLR2004
    aws_failure, slack_failure = (call.args[0] for call in log_exception.call_args_list)
    assert first_failure in aws_failure and "timeout" in aws_failure.lower()
    assert "Could not tell the user" in slack_failure and "timed out" in slack_failure


# ---------------------------------------------------------------------------
# The management account of a delegated deployment, through the real form listeners
# ---------------------------------------------------------------------------

MANAGEMENT = "999999999999"
MEMBER = "222222222222"
HINT = "Use the group-access shortcut for the management account."


def _access_form(account_id: str, private_metadata: str = "") -> dict:
    payload = _view("request_for__account_access_submitted")
    payload["view"]["private_metadata"] = private_metadata
    payload["view"]["state"]["values"] = {
        "duration_picker": {"duration_picker_action": {"type": "static_select", "selected_option": {"value": "01:00"}}},
        "provide_reason": {"provided_reason": {"type": "plain_text_input", "value": "debugging"}},
        "select_account": {"selected_account": {"type": "static_select", "selected_option": {"value": account_id}}},
        "select_permission_set": {"selected_permission_set": {"type": "static_select", "selected_option": {"value": "Foo"}}},
    }
    return payload


@pytest.fixture
def form(bolt):
    """bolt with the real access-form ack and handler. process_access_request, which posts the approval card, is recorded."""
    main = bolt.main
    with (
        patch.object(main, "cfg", main.cfg.model_copy(update={"management_account_request_hint": HINT})),
        patch.object(main, "process_access_request") as process,
        patch.object(main.slack_helpers, "get_user", return_value=SimpleNamespace(id="U1", email="req@example.com")),
        patch.object(
            main.organizations, "describe_account", side_effect=lambda _c, account_id: main.entities.aws.Account(id=account_id, name="a")
        ),
        patch.object(WebClient, "chat_postMessage") as post,
    ):
        bolt.process, bolt.post = process, post
        yield bolt


def _submit(env: SimpleNamespace, payload: dict) -> dict:
    """Submit the form, then run the deferred run it started. Returns Slack's answer to the submit."""
    env.lambda_client.invoke.reset_mock()
    response = env.main.lambda_handler(_slack_event(payload, timestamp=int(time.time())), CONTEXT)
    assert response["statusCode"] == 200  # noqa: PLR2004
    assert env.main.lambda_handler(_reference(env), CONTEXT) == {"statusCode": 200}
    return json.loads(response["body"]) if response.get("body") else {}


def test_management_account_keeps_the_form_open_with_the_hint_and_posts_nothing(form):
    answer = _submit(form, _access_form(MANAGEMENT, private_metadata=MANAGEMENT))

    assert answer == {"response_action": "errors", "errors": {"select_account": HINT}}
    # Bolt still started the deferred run (_submit found its reference); the handler's own check stopped it.
    form.process.assert_not_called()
    form.post.assert_not_called()

    answer = _submit(form, _access_form(MEMBER, private_metadata=MANAGEMENT))

    assert answer == {}
    form.process.assert_called_once()
    assert form.process.call_args.kwargs["request"].account_id == MEMBER


def test_management_account_is_submitted_when_the_deployment_is_not_delegated(form):
    answer = _submit(form, _access_form(MANAGEMENT))

    assert answer == {}
    form.process.assert_called_once()
    assert form.process.call_args.kwargs["request"].account_id == MANAGEMENT


@pytest.mark.parametrize("view_known", [True, False], ids=["views_update", "views_open-fallback"])
def test_populated_form_carries_the_management_account_and_still_lists_it(form, view_known):
    main = form.main
    accounts = [main.entities.aws.Account(id=a, name=a) for a in (MANAGEMENT, MEMBER)]
    permission_sets = [main.entities.aws.PermissionSet(name="Foo", arn="arn:ps", description=None)]
    client = MagicMock()
    with (
        patch.object(main.organizations, "get_accounts_from_config_with_cache", return_value=(accounts, MANAGEMENT)),
        patch.object(main.sso, "get_permission_sets_from_config_with_cache", return_value=permission_sets),
        patch.dict(main.user_view_map, {"U1:request_for__account_access_submitted": "V1"} if view_known else {}, clear=True),
    ):
        main.load_select_options_for_account_access_request(client, _shortcut("request_for_access"))

    sent = client.views_update if view_known else client.views_open
    view = sent.call_args.kwargs["view"].to_dict()
    assert view["private_metadata"] == MANAGEMENT
    (account_block,) = [b for b in view["blocks"] if b.get("block_id") == "select_account"]
    assert {o["value"] for o in account_block["element"]["options"]} == {MANAGEMENT, MEMBER}
