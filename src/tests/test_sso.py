import datetime
import io
import json
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import errors
import sso


def _users(users: list[dict]) -> dict:
    return {"Users": users}


def test_list_users_collects_users_across_pages():
    client = MagicMock()
    paginator = MagicMock()
    client.get_paginator.return_value = paginator
    paginator.paginate.return_value = [
        {"Users": [{"UserName": "a"}]},
        {"Users": [{"UserName": "b"}]},
    ]

    result = sso.list_users(client, "d-1234567890")

    assert result == {"Users": [{"UserName": "a"}, {"UserName": "b"}]}
    client.get_paginator.assert_called_once_with("list_users")
    paginator.paginate.assert_called_once_with(IdentityStoreId="d-1234567890")


def test_list_users_with_cache_returns_projected_sorted_users_when_cache_is_disabled():
    """Regression test (#193 item 2): callers expect the {"Users": [...]} wrapper,
    not the bare list get_cached_users returns. Cache disabled so the real
    with_cache_resilience exercises only the API path."""
    client = MagicMock()
    paginator = MagicMock()
    client.get_paginator.return_value = paginator
    paginator.paginate.return_value = [
        {"Users": [{"UserId": "u-2", "UserName": "b", "DisplayName": "B"}, {"UserId": "u-1", "UserName": "a", "DisplayName": "A"}]}
    ]
    cfg = MagicMock(cache_enabled=False, config_bucket_name="unused")

    result = sso.list_users_with_cache(client, "d-1234567890", MagicMock(), cfg)

    assert result == {"Users": [{"UserId": "u-1", "UserName": "a"}, {"UserId": "u-2", "UserName": "b"}]}


def _api_users() -> list[dict]:
    created = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    return [
        {
            "UserId": f"u-{i}",
            "UserName": f"user{i}",
            "Emails": [{"Value": f"user{i}@example.com", "Type": "work", "Primary": True}],
            "DisplayName": f"User {i}",
            "CreatedAt": created,
            "UpdatedAt": created,
            "IdentityStoreId": "d-1234567890",
        }
        for i in (1, 2)
    ]


_PROJECTED_USERS = [
    {"UserId": f"u-{i}", "UserName": f"user{i}", "Emails": [{"Value": f"user{i}@example.com", "Type": "work", "Primary": True}]}
    for i in (1, 2)
]


def _identitystore_client(pages) -> MagicMock:
    client = MagicMock()
    client.get_paginator.return_value.paginate.side_effect = pages
    return client


def _s3_client(cached_body: bytes | None) -> MagicMock:
    s3 = MagicMock()
    s3.exceptions.NoSuchKey = type("NoSuchKey", (Exception,), {})
    if cached_body is None:
        s3.get_object.side_effect = s3.exceptions.NoSuchKey()
    else:
        s3.get_object.return_value = {"Body": io.BytesIO(cached_body)}
    return s3


_CACHE_CFG = MagicMock(cache_enabled=True, config_bucket_name="test-config-bucket", config_bucket_kms_key_arn="")


def test_list_users_with_cache_writes_users_with_datetime_fields_projected():
    """Regression (#223): botocore returns CreatedAt/UpdatedAt as datetime,
    which made the users cache unwritable."""
    s3 = _s3_client(None)

    sso.list_users_with_cache(_identitystore_client(lambda **_: [{"Users": _api_users()}]), "d-1234567890", s3, _CACHE_CFG)

    s3.put_object.assert_called_once()
    assert json.loads(s3.put_object.call_args.kwargs["Body"]) == _PROJECTED_USERS


def test_list_users_with_cache_does_not_rewrite_unchanged_users_in_a_different_order():
    s3 = _s3_client(json.dumps(_PROJECTED_USERS).encode())
    client = _identitystore_client(lambda **_: [{"Users": list(reversed(_api_users()))}])

    result = sso.list_users_with_cache(client, "d-1234567890", s3, _CACHE_CFG)

    assert result == {"Users": _PROJECTED_USERS}
    s3.put_object.assert_not_called()


def test_list_users_with_cache_falls_back_to_what_it_wrote_when_list_users_throttles():
    first_s3 = _s3_client(None)
    sso.list_users_with_cache(_identitystore_client(lambda **_: [{"Users": _api_users()}]), "d-1234567890", first_s3, _CACHE_CFG)
    written = first_s3.put_object.call_args.kwargs["Body"]

    throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "ListUsers")
    second_s3 = _s3_client(written)
    result = sso.list_users_with_cache(_identitystore_client(throttled), "d-1234567890", second_s3, _CACHE_CFG)

    assert result == {"Users": _PROJECTED_USERS}
    assert sso.find_email_by_username(result, "user2") == ("user2@example.com", "u-2")
    second_s3.put_object.assert_not_called()


def test_find_email_by_username_matches_exact_username():
    """The realistic case this function exists for: RoleSessionName is an
    Identity Store username, not necessarily an email (e.g. an AD
    sAMAccountName) -- matched here by username, independent of what the
    user's actual email looks like."""
    list_of_users = _users([{"UserId": "u-1", "UserName": "jsmith", "Emails": [{"Value": "j.smith@company.com", "Primary": True}]}])

    assert sso.find_email_by_username(list_of_users, "jsmith") == ("j.smith@company.com", "u-1")


def test_find_email_by_username_prefers_primary_email():
    list_of_users = _users(
        [
            {
                "UserId": "u-1",
                "UserName": "jsmith",
                "Emails": [
                    {"Value": "secondary@company.com", "Primary": False},
                    {"Value": "primary@company.com", "Primary": True},
                ],
            }
        ]
    )

    assert sso.find_email_by_username(list_of_users, "jsmith") == ("primary@company.com", "u-1")


def test_find_email_by_username_falls_back_to_first_email_if_none_marked_primary():
    list_of_users = _users([{"UserId": "u-1", "UserName": "jsmith", "Emails": [{"Value": "only@company.com", "Primary": False}]}])

    assert sso.find_email_by_username(list_of_users, "jsmith") == ("only@company.com", "u-1")


def test_find_email_by_username_returns_none_when_user_has_no_email():
    list_of_users = _users([{"UserId": "u-1", "UserName": "jsmith", "Emails": []}])

    assert sso.find_email_by_username(list_of_users, "jsmith") is None


def test_find_email_by_username_returns_none_when_no_user_matches():
    list_of_users = _users([{"UserId": "u-1", "UserName": "someone-else", "Emails": [{"Value": "x@company.com", "Primary": True}]}])

    assert sso.find_email_by_username(list_of_users, "jsmith") is None


def test_find_email_by_username_does_not_prefix_match_a_truncated_username():
    """A username truncated by RoleSessionName's 64-character limit is a
    known, accepted limitation -- this must not fall back to a fuzzy/prefix
    match, since that could resolve to the wrong person."""
    full_username = "jsmith.very.long.username.that.got.truncated@company.com"
    list_of_users = _users([{"UserId": "u-1", "UserName": full_username, "Emails": [{"Value": "jsmith@company.com", "Primary": True}]}])

    # RoleSessionName caps at 64 characters, so simulate a real truncation by
    # slicing rather than hardcoding a second near-duplicate literal.
    assert sso.find_email_by_username(list_of_users, full_username[:44]) is None


def test_find_email_by_username_refuses_to_pick_between_two_matching_users():
    """Regression test (#194 B9, resolved by mirroring
    find_user_principal_id_by_email_strict's own collect-and-refuse shape):
    previously returned whichever matching user happened to appear first in
    list_of_users -- silently resolving to a possibly-wrong person on any
    RoleSessionName collision -- instead of refusing to guess."""
    list_of_users = _users(
        [
            {"UserId": "u-1", "UserName": "jsmith", "Emails": [{"Value": "john.smith@company.com", "Primary": True}]},
            {"UserId": "u-2", "UserName": "jsmith", "Emails": [{"Value": "jane.smith@company.com", "Primary": True}]},
        ]
    )

    with pytest.raises(errors.AmbiguousSSOUser, match="jsmith"):
        sso.find_email_by_username(list_of_users, "jsmith")


def test_find_user_principal_id_by_email_strict_matches_case_insensitively():
    list_of_users = _users([{"UserId": "u-1", "Emails": [{"Value": "Jane.Smith@Company.com"}]}])

    assert sso.find_user_principal_id_by_email_strict("jane.smith@company.com", list_of_users) == "u-1"


def test_find_user_principal_id_by_email_strict_returns_none_when_no_match():
    list_of_users = _users([{"UserId": "u-1", "Emails": [{"Value": "someone@company.com"}]}])

    assert sso.find_user_principal_id_by_email_strict("nobody@company.com", list_of_users) is None


def test_find_user_principal_id_by_email_strict_refuses_to_pick_between_case_colliding_users():
    """Regression test: two different Identity Store users whose emails
    differ only by case must not resolve to whichever happens to come first
    in list_users' pagination order -- that would grant access based on
    iteration order rather than a genuine, unambiguous identity match."""
    list_of_users = _users(
        [
            {"UserId": "u-1", "Emails": [{"Value": "jane.smith@company.com"}]},
            {"UserId": "u-2", "Emails": [{"Value": "Jane.Smith@Company.com"}]},
        ]
    )

    with pytest.raises(errors.AmbiguousSSOUser):
        sso.find_user_principal_id_by_email_strict("jane.smith@company.com", list_of_users)


def test_get_user_principal_id_by_email_does_not_fall_through_to_secondary_domain_on_collision():
    """Regression test: a None return from find_user_principal_id_by_email_strict
    means "try the next secondary fallback domain" -- so before it was made
    to raise on a collision instead, get_user_principal_id_by_email would
    silently resolve an ambiguous primary-email lookup to a third, unrelated
    user via secondary_fallback_email_domains, rather than stopping at the
    ambiguity. This proves the fallback domain is never even queried."""
    client = MagicMock()
    paginator = MagicMock()
    client.get_paginator.return_value = paginator
    paginator.paginate.return_value = [
        {
            "Users": [
                {"UserId": "u-1", "Emails": [{"Value": "jane.smith@company.com", "Primary": True}]},
                {"UserId": "u-2", "Emails": [{"Value": "Jane.Smith@Company.com", "Primary": True}]},
                # The third, unrelated user a naive fallback could have
                # resolved to, if the collision above were ignored.
                {"UserId": "u-3", "Emails": [{"Value": "jane.smith@fallback.com", "Primary": True}]},
            ]
        }
    ]
    cfg = MagicMock(secondary_fallback_email_domains=["@fallback.com"])

    with pytest.raises(errors.AmbiguousSSOUser):
        sso.get_user_principal_id_by_email(client, "d-1234567890", "jane.smith@company.com", cfg)


def test_find_user_principal_id_by_email_strict_same_user_repeated_email_is_not_a_collision():
    """A single user with the same email listed twice (e.g. once as primary,
    once as an identical secondary) is not an ambiguity -- only genuinely
    different UserIds should trigger the refuse-to-guess path."""
    list_of_users = _users(
        [{"UserId": "u-1", "Emails": [{"Value": "jane.smith@company.com", "Primary": True}, {"Value": "jane.smith@company.com"}]}]
    )

    assert sso.find_user_principal_id_by_email_strict("jane.smith@company.com", list_of_users) == "u-1"


# ---------------------------------------------------------------------------
# Granting against a deadline
# ---------------------------------------------------------------------------

ASSIGNMENT = sso.UserAccountAssignment(instance_arn="i", account_id="111111111111", permission_set_arn="ps", user_principal_id="u-1")
GROUP_ASSIGNMENT = sso.GroupAssignment(group_name="g", group_id="g-1", user_principal_id="u-1", identity_store_id="d-1")


def _client_error(code: str, status: int, operation: str = "CreateAccountAssignment", **extra: str) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}, **extra}, operation)


def _status(status: str, request_id: str = "r-1", **overrides: str) -> dict:
    return {
        "Status": status,
        "RequestId": request_id,
        "TargetId": "111111111111",
        "TargetType": "AWS_ACCOUNT",
        "PermissionSetArn": "ps",
        "PrincipalType": "USER",
        "PrincipalId": "u-1",
        **overrides,
    }


@pytest.fixture
def deadline(monkeypatch):  # noqa: ANN001, ANN201
    """Sets the invocation deadline this many seconds ahead, without sleeping between polls."""
    monkeypatch.setattr(sso.time, "sleep", lambda _: None)

    def start(seconds: float) -> None:
        context = MagicMock(get_remaining_time_in_millis=lambda: (seconds + sso.DEADLINE_MARGIN_SECONDS) * 1000)
        sso.start_deadline(context)

    return start


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (_client_error("AccessDeniedException", 400), True),
        (_client_error("ThrottlingException", 400), True),
        (_client_error("ConflictException", 409), False),
        (_client_error("InternalServerException", 500), False),
        (RuntimeError("read timeout"), False),
    ],
)
def test_only_a_4xx_other_than_a_conflict_proves_a_create_was_refused(error, refused):  # noqa: ANN001
    assert sso.is_refusal(error) is refused


def test_start_deadline_keeps_the_margin_and_honours_a_shorter_budget():
    context = MagicMock(get_remaining_time_in_millis=lambda: 600_000)
    sso.start_deadline(context)
    assert 539 < sso.seconds_left() <= 540
    sso.start_deadline(context, budget_seconds=25)
    assert 24 < sso.seconds_left() <= 25


def test_without_a_context_nothing_waits():
    sso.start_deadline(None)
    assert sso.seconds_left() == 0


def test_grant_account_assignment_polls_until_it_succeeds(deadline):  # noqa: ANN001
    deadline(30)
    client = MagicMock()
    client.create_account_assignment.return_value = {"AccountAssignmentCreationStatus": _status("IN_PROGRESS")}
    client.describe_account_assignment_creation_status.side_effect = [
        {"AccountAssignmentCreationStatus": _status("IN_PROGRESS")},
        {"AccountAssignmentCreationStatus": _status("SUCCEEDED")},
    ]

    assert sso.grant_account_assignment(client, client, ASSIGNMENT).status == "SUCCEEDED"


def test_grant_account_assignment_with_no_time_left_skips_the_describe_call(deadline):  # noqa: ANN001
    """The CLI's budget may be spent by the time the create returns; one more call would only delay its answer."""
    deadline(0)
    client = MagicMock()
    client.create_account_assignment.return_value = {"AccountAssignmentCreationStatus": _status("IN_PROGRESS")}

    assert sso.grant_account_assignment(client, client, ASSIGNMENT).status == "IN_PROGRESS"
    client.describe_account_assignment_creation_status.assert_not_called()


@pytest.mark.parametrize("operation", ["creation", "deletion"])
def test_polling_starts_no_call_once_a_sleep_crosses_the_deadline(monkeypatch, operation):  # noqa: ANN001
    clock = [1000.0]
    sleeps: list[float] = []
    monkeypatch.setattr(sso.time, "monotonic", lambda: clock[0])

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += 5  # a slow sleep overshoots the 1.5 s that were left

    monkeypatch.setattr(sso.time, "sleep", sleep)
    sso.start_deadline(MagicMock(get_remaining_time_in_millis=lambda: (1.5 + sso.DEADLINE_MARGIN_SECONDS) * 1000))
    key = f"AccountAssignment{operation.capitalize()}Status"
    client = MagicMock()
    getattr(client, f"{'create' if operation == 'creation' else 'delete'}_account_assignment").return_value = {key: _status("IN_PROGRESS")}
    describe = getattr(client, f"describe_account_assignment_{operation}_status")
    describe.return_value = {key: _status("IN_PROGRESS")}

    if operation == "creation":
        assert sso.grant_account_assignment(client, client, ASSIGNMENT).status == "IN_PROGRESS"
    else:
        with pytest.raises(errors.AccountAssignmentError, match="IN_PROGRESS"):
            sso.delete_account_assignment_and_wait_for_result(client, ASSIGNMENT)
    assert describe.call_count == 1
    assert sleeps == [1]


def test_polling_caps_the_sleep_to_the_time_left(monkeypatch):  # noqa: ANN001
    clock = [1000.0]
    sleeps: list[float] = []
    monkeypatch.setattr(sso.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sso.time, "sleep", lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)))
    sso.start_deadline(MagicMock(get_remaining_time_in_millis=lambda: (0.25 + sso.DEADLINE_MARGIN_SECONDS) * 1000))
    client = MagicMock()
    client.create_account_assignment.return_value = {"AccountAssignmentCreationStatus": _status("IN_PROGRESS")}
    client.describe_account_assignment_creation_status.return_value = {"AccountAssignmentCreationStatus": _status("IN_PROGRESS")}

    assert sso.grant_account_assignment(client, client, ASSIGNMENT).status == "IN_PROGRESS"
    assert sleeps == [pytest.approx(0.25)]
    assert client.describe_account_assignment_creation_status.call_count == 1


def test_grant_account_assignment_rejects_a_failed_creation(deadline):  # noqa: ANN001
    deadline(30)
    client = MagicMock()
    client.create_account_assignment.return_value = {"AccountAssignmentCreationStatus": _status("FAILED", FailureReason="nope")}

    with pytest.raises(sso.GrantRejected, match="nope"):
        sso.grant_account_assignment(client, client, ASSIGNMENT)


def test_grant_account_assignment_rejects_a_refused_create():
    client = MagicMock()
    client.create_account_assignment.side_effect = _client_error("ValidationException", 400)

    with pytest.raises(sso.GrantRejected):
        sso.grant_account_assignment(client, client, ASSIGNMENT)


@pytest.mark.parametrize("error", [_client_error("ConflictException", 409), _client_error("InternalServerException", 500)])
def test_grant_account_assignment_leaves_an_unknown_create_outcome_unclassified(error):  # noqa: ANN001
    client = MagicMock()
    client.create_account_assignment.side_effect = error

    with pytest.raises(ClientError):
        sso.grant_account_assignment(client, client, ASSIGNMENT)


def test_grant_account_assignment_sends_the_create_through_the_create_client(deadline):  # noqa: ANN001
    deadline(30)
    create_client, client = MagicMock(), MagicMock()
    create_client.create_account_assignment.return_value = {"AccountAssignmentCreationStatus": _status("SUCCEEDED")}

    sso.grant_account_assignment(create_client, client, ASSIGNMENT)

    client.create_account_assignment.assert_not_called()


def test_deletion_still_in_progress_at_the_deadline_raises(deadline):  # noqa: ANN001
    """The revoker's async retries run the event again; the card must not say Access ended yet."""
    deadline(0)
    client = MagicMock()
    client.delete_account_assignment.return_value = {"AccountAssignmentDeletionStatus": _status("IN_PROGRESS")}
    client.describe_account_assignment_deletion_status.return_value = {"AccountAssignmentDeletionStatus": _status("IN_PROGRESS")}

    with pytest.raises(errors.AccountAssignmentError, match="IN_PROGRESS"):
        sso.delete_account_assignment_and_wait_for_result(client, ASSIGNMENT)


def test_grant_group_membership_counts_an_existing_membership_as_granted():
    client = MagicMock()
    client.get_group_membership_id.return_value = {"MembershipId": "m-1"}

    sso.grant_group_membership(client, client, GROUP_ASSIGNMENT)

    client.create_group_membership.assert_not_called()


def test_grant_group_membership_counts_a_uniqueness_conflict_as_granted():
    client = MagicMock()
    client.get_group_membership_id.side_effect = _client_error("ResourceNotFoundException", 400, "GetGroupMembershipId")
    client.create_group_membership.side_effect = _client_error(
        "ConflictException", 409, "CreateGroupMembership", Reason="UNIQUENESS_CONSTRAINT_VIOLATION"
    )

    sso.grant_group_membership(client, client, GROUP_ASSIGNMENT)


def test_grant_group_membership_leaves_a_concurrent_modification_unknown():
    client = MagicMock()
    client.get_group_membership_id.side_effect = _client_error("ResourceNotFoundException", 400, "GetGroupMembershipId")
    client.create_group_membership.side_effect = _client_error(
        "ConflictException", 409, "CreateGroupMembership", Reason="CONCURRENT_MODIFICATION"
    )

    with pytest.raises(ClientError):
        sso.grant_group_membership(client, client, GROUP_ASSIGNMENT)


def test_grant_group_membership_rejects_when_the_pre_check_fails():
    """Nothing was created yet, so the outcome is a confirmed failure."""
    client = MagicMock()
    client.get_group_membership_id.side_effect = _client_error("InternalServerException", 500, "GetGroupMembershipId")

    with pytest.raises(sso.GrantRejected):
        sso.grant_group_membership(client, client, GROUP_ASSIGNMENT)
    client.create_group_membership.assert_not_called()


def test_account_assignment_creation_in_flight_matches_only_this_assignment():
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [
        {"AccountAssignmentsCreationStatus": [{"RequestId": "a"}, {"RequestId": "b"}]}
    ]
    client.describe_account_assignment_creation_status.side_effect = [
        {"AccountAssignmentCreationStatus": _status("IN_PROGRESS", "a", PrincipalId="someone-else")},
        {"AccountAssignmentCreationStatus": _status("IN_PROGRESS", "b")},
    ]

    assert sso.account_assignment_creation_in_flight(client, ASSIGNMENT) is True


def test_account_assignment_creation_in_flight_is_false_with_nothing_matching():
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [{"AccountAssignmentsCreationStatus": [{"RequestId": "a"}]}]
    client.describe_account_assignment_creation_status.return_value = {
        "AccountAssignmentCreationStatus": _status("IN_PROGRESS", "a", PermissionSetArn="other")
    }

    assert sso.account_assignment_creation_in_flight(client, ASSIGNMENT) is False


def test_account_assignment_creation_in_flight_ignores_one_that_has_since_succeeded():
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [{"AccountAssignmentsCreationStatus": [{"RequestId": "a"}]}]
    client.describe_account_assignment_creation_status.return_value = {"AccountAssignmentCreationStatus": _status("SUCCEEDED", "a")}

    assert sso.account_assignment_creation_in_flight(client, ASSIGNMENT) is False


def test_account_assignment_creation_in_flight_skips_operations_missing_fields():
    """A listed operation without a RequestId, or a status without a target, cannot be this assignment's."""
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [{"AccountAssignmentsCreationStatus": [{}, {"RequestId": "a"}]}]
    client.describe_account_assignment_creation_status.return_value = {
        "AccountAssignmentCreationStatus": {"Status": "IN_PROGRESS", "RequestId": "a"}
    }

    assert sso.account_assignment_creation_in_flight(client, ASSIGNMENT) is False
    client.describe_account_assignment_creation_status.assert_called_once()


def test_access_key_ignores_names_and_compares_users():
    renamed = sso.GroupAssignment(group_name="renamed", group_id="g-1", user_principal_id="u-1", identity_store_id="d-1")
    other_user = sso.GroupAssignment(group_name="g", group_id="g-1", user_principal_id="u-2", identity_store_id="d-1")
    listed = sso.AccountAssignment(account_id="111111111111", permission_set_arn="ps", principal_id="u-1", principal_type="USER")

    assert sso.access_key(GROUP_ASSIGNMENT) == sso.access_key(renamed)
    assert sso.access_key(GROUP_ASSIGNMENT) != sso.access_key(other_user)
    assert sso.access_key(ASSIGNMENT) == sso.access_key(listed)
    assert sso.access_key(ASSIGNMENT) != sso.access_key(GROUP_ASSIGNMENT)
