from typing import Optional

from .model import BaseModel


class Account(BaseModel):
    id: str
    name: str
    # None for accounts cached before the field existed.
    arn: str | None = None


class PermissionSet(BaseModel):
    name: str
    arn: str
    description: Optional[str]


class SSOGroup(BaseModel):
    name: str
    id: str
    description: Optional[str]
    identity_store_id: str


class GroupMembership(BaseModel):
    user_principal_id: str
    group_id: str
    identity_store_id: str
