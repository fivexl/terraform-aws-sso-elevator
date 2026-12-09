"""What a test's mocked Slack WebClient was asked to post."""

from unittest.mock import MagicMock


def thread_replies(client: MagicMock) -> list[str]:
    return [c.kwargs["text"] for c in client.chat_postMessage.call_args_list if c.kwargs.get("thread_ts")]


def dms_to(client: MagicMock, user_slack_id: str) -> list[str]:
    return [c.kwargs["text"] for c in client.chat_postMessage.call_args_list if c.kwargs["channel"] == user_slack_id]


def ephemerals(client: MagicMock) -> list[tuple[str, str]]:
    """Replies only the clicker sees: none of them notifies the thread's followers (#279)."""
    return [(c.kwargs["user"], c.kwargs["text"]) for c in client.chat_postEphemeral.call_args_list]
