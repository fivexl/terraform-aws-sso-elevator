from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import organizations
import sso
from entities.aws import Account

MANAGEMENT = "111111111111"
MEMBER = "222222222222"
DELEGATED = MEMBER


def _arn(account_id: str, owner: str = MANAGEMENT, partition: str = "aws") -> str:
    return f"arn:{partition}:organizations::{owner}:account/o-abc123/{account_id}"


def _org_client(management_arn: str | None = None, member_arn: str | None = None) -> MagicMock:
    management = {"Id": MANAGEMENT, "Name": "management", "Arn": management_arn or _arn(MANAGEMENT)}
    member = {"Id": MEMBER, "Name": "member", "Arn": member_arn or _arn(MEMBER)}
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [{"Accounts": [management, member]}]
    return client


def _cfg(accounts: set[str], deployment_account_id: str = DELEGATED) -> SimpleNamespace:
    return SimpleNamespace(accounts=frozenset(accounts), deployment_account_id=deployment_account_id)


def _accounts(*arns: str | None) -> list[Account]:
    return [Account(id=f"{i:012d}", name="a", arn=arn) for i, arn in enumerate(arns)]


def test_list_accounts_keeps_the_arn():
    (management, _) = organizations.list_accounts(_org_client())
    assert management.arn == _arn(MANAGEMENT)


@pytest.mark.parametrize("partition", ["aws", "aws-us-gov", "aws-cn"])
def test_management_account_comes_from_the_arn_in_any_partition(partition):
    accounts = _accounts(_arn(MANAGEMENT, partition=partition), _arn(MEMBER, partition=partition))
    assert organizations.delegated_management_account_id(accounts, _cfg({"*"})) == MANAGEMENT


@pytest.mark.parametrize(
    "arns",
    [
        (_arn(MANAGEMENT), None),  # cached before the field existed
        (_arn(MANAGEMENT), "not-an-arn"),
        (_arn(MANAGEMENT), "arn:aws:iam::111111111111:role/x"),
        (_arn(MANAGEMENT), "arn:aws:organizations::short:account/o-abc123/222222222222"),
        (_arn(MANAGEMENT), _arn(MEMBER, owner="333333333333")),  # ARNs disagree
        (),
    ],
    ids=["missing", "malformed", "other-service", "bad-owner", "disagreeing", "empty"],
)
def test_unknown_management_account_means_no_check(arns):
    assert organizations.delegated_management_account_id(_accounts(*arns), _cfg({"*"})) is None


def test_deployment_in_the_management_account_is_not_delegated():
    accounts = _accounts(_arn(MANAGEMENT), _arn(MEMBER))
    assert organizations.delegated_management_account_id(accounts, _cfg({"*"}, deployment_account_id=MANAGEMENT)) is None


def test_unknown_deployment_account_means_no_check():
    accounts = _accounts(_arn(MANAGEMENT), _arn(MEMBER))
    assert organizations.delegated_management_account_id(accounts, _cfg({"*"}, deployment_account_id="")) is None


def test_wildcard_leaves_out_the_management_account_of_a_delegated_deployment():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({"*"}))

    assert [ac.id for ac in accounts] == [MEMBER]


def test_listed_management_account_is_left_out_of_a_delegated_deployment():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({MANAGEMENT, MEMBER}))

    assert [ac.id for ac in accounts] == [MEMBER]


def test_management_account_stays_when_elevator_runs_in_it():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({"*"}, deployment_account_id=MANAGEMENT))

    assert [ac.id for ac in accounts] == [MANAGEMENT, MEMBER]


def test_management_account_stays_when_the_arns_are_unreadable():
    accounts = organizations.get_accounts_from_config(_org_client(management_arn="garbage"), _cfg({"*"}))

    assert [ac.id for ac in accounts] == [MANAGEMENT, MEMBER]


def test_cached_lookup_keeps_the_management_account_and_names_it():
    with patch.object(organizations, "list_accounts_with_cache", return_value=organizations.list_accounts(_org_client())):
        accounts, management_account_id = organizations.get_accounts_from_config_with_cache(MagicMock(), MagicMock(), _cfg({"*"}))

    assert [ac.id for ac in accounts] == [MANAGEMENT, MEMBER]
    assert management_account_id == MANAGEMENT


def test_cached_lookup_names_the_management_account_even_when_config_leaves_it_out():
    with patch.object(organizations, "list_accounts_with_cache", return_value=organizations.list_accounts(_org_client())):
        accounts, management_account_id = organizations.get_accounts_from_config_with_cache(MagicMock(), MagicMock(), _cfg({MEMBER}))

    assert [ac.id for ac in accounts] == [MEMBER]
    assert management_account_id == MANAGEMENT


@pytest.mark.parametrize(("deployment_account_id", "swept"), [(DELEGATED, [MEMBER]), (MANAGEMENT, [MANAGEMENT, MEMBER])])
def test_revoker_sweep_skips_the_management_account_of_a_delegated_deployment(deployment_account_id, swept):
    cfg = SimpleNamespace(**vars(_cfg({"*"}, deployment_account_id)), sso_instance_arn="x")
    with (
        patch.object(sso, "get_permission_sets_from_config", return_value=[]),
        patch.object(sso, "list_user_account_assignments", return_value=[]) as list_assignments,
    ):
        sso.get_account_assignment_information(MagicMock(), cfg, _org_client())

    assert list_assignments.call_args.args[2] == swept
