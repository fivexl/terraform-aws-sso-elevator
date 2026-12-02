from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import organizations

MANAGEMENT = "111111111111"
MEMBER = "222222222222"


def _org_client() -> MagicMock:
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Accounts": [{"Id": MANAGEMENT, "Name": "management"}, {"Id": MEMBER, "Name": "member"}]}
    ]
    return client


def _cfg(accounts: set[str], excluded_management_account_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(accounts=frozenset(accounts), excluded_management_account_id=excluded_management_account_id)


def test_wildcard_leaves_out_the_management_account_of_a_delegated_deployment():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({"*"}, MANAGEMENT))

    assert [ac.id for ac in accounts] == [MEMBER]


def test_listed_management_account_is_left_out_of_a_delegated_deployment():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({MANAGEMENT, MEMBER}, MANAGEMENT))

    assert [ac.id for ac in accounts] == [MEMBER]


def test_management_account_stays_when_elevator_runs_in_it():
    accounts = organizations.get_accounts_from_config(_org_client(), _cfg({"*"}))

    assert [ac.id for ac in accounts] == [MANAGEMENT, MEMBER]


def test_cached_lookup_leaves_out_the_management_account_too():
    with patch.object(organizations, "list_accounts_with_cache", return_value=organizations.list_accounts(_org_client())):
        accounts = organizations.get_accounts_from_config_with_cache(MagicMock(), MagicMock(), _cfg({"*"}, MANAGEMENT))

    assert [ac.id for ac in accounts] == [MEMBER]
