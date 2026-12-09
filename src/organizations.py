from mypy_boto3_organizations import OrganizationsClient, type_defs
from mypy_boto3_s3 import S3Client

import cache as cache_module
import config
from entities.aws import Account

logger = config.get_logger(service="organizations")


def parse_account(td: type_defs.AccountTypeDef) -> Account:
    return Account.model_validate({"id": td.get("Id"), "name": td.get("Name"), "arn": td.get("Arn")})


def list_accounts(client: OrganizationsClient) -> list[Account]:
    accounts = []
    paginator = client.get_paginator("list_accounts")
    for page in paginator.paginate():
        accounts.extend(page["Accounts"])
    return [parse_account(account) for account in accounts]


def list_accounts_with_cache(
    org_client: OrganizationsClient,
    s3_client: S3Client,
    cfg: config.Config,
) -> list[Account]:
    """List all accounts with cache resilience.

    This function calls both the Organizations API and S3 cache in parallel.
    If the API call succeeds, it compares with cached data and updates if different.
    If the API call fails, it falls back to cached data.

    Args:
        org_client: Organizations client
        s3_client: S3 client for cache
        cfg: Application configuration

    Returns:
        List of all accounts
    """
    cache_config = cache_module.CacheConfig.from_config(cfg)

    return cache_module.with_cache_resilience(
        cache_getter=lambda: cache_module.get_cached_accounts(s3_client, cache_config),
        api_getter=lambda: list_accounts(org_client),
        cache_setter=lambda accounts: cache_module.set_cached_accounts(s3_client, cache_config, accounts),
        resource_name="accounts",
    )


def describe_account(client: OrganizationsClient, account_id: str) -> Account:
    account = client.describe_account(AccountId=account_id)["Account"]
    return parse_account(account)


def _arn_owner(arn: str | None) -> str | None:
    parts = (arn or "").split(":")
    if len(parts) < 6 or parts[0] != "arn" or parts[2] != "organizations" or not (parts[4].isdigit() and len(parts[4]) == 12):  # noqa: PLR2004
        return None
    return parts[4]


def delegated_management_account_id(accounts: list[Account], cfg: config.Config) -> str | None:
    """The management account of a deployment in a delegated administrator account, which cannot create
    assignments there; None otherwise or when unsure. ListAccounts ARNs are owned by the management account:
    arn:<partition>:organizations::<management-account-id>:account/o-<org-id>/<account-id>."""
    owners = {_arn_owner(ac.arn) for ac in accounts}
    if len(owners) != 1 or None in owners:
        return None
    (management_account_id,) = owners
    if not cfg.deployment_account_id or management_account_id == cfg.deployment_account_id:
        return None
    return management_account_id


def _accounts_in_config(accounts: list[Account], cfg: config.Config, excluded: str | None = None) -> list[Account]:
    return [ac for ac in accounts if ac.id != excluded and ("*" in cfg.accounts or ac.id in cfg.accounts)]


def get_accounts_from_config(client: OrganizationsClient, cfg: config.Config) -> list[Account]:
    """The configured accounts, without the management account of a delegated deployment."""
    accounts = list_accounts(client)
    return _accounts_in_config(accounts, cfg, delegated_management_account_id(accounts, cfg))


def get_accounts_from_config_with_cache(
    org_client: OrganizationsClient,
    s3_client: S3Client,
    cfg: config.Config,
) -> tuple[list[Account], str | None]:
    """The configured accounts, through the cache (see list_accounts_with_cache), and the management
    account ID of a delegated deployment. The list keeps that account: the Slack form still offers it,
    so the requester learns on Submit why it cannot be requested."""
    accounts = list_accounts_with_cache(org_client, s3_client, cfg)
    return _accounts_in_config(accounts, cfg), delegated_management_account_id(accounts, cfg)
