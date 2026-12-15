import datetime
import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest

import access_control
import config
import entities
from access_control import (
    AccessRequestDecision,
    ApproveRequestDecision,
    DecisionReason,
    execute_decision,
    make_decision_on_access_request,
    make_decision_on_approve_request,
)
from statement import GroupStatement, Statement

from .fake_scheduler import FakeScheduler

# ruff: noqa: ANN201, ANN001


@pytest.fixture
def execute_decision_info():
    return {
        "permission_set_name": "1233321",
        "account_id": "1233321",
        "permission_duration": datetime.timedelta(days=1),
        "approver": entities.slack.User(email="email@email", id="123", real_name="123"),
        "requester": entities.slack.User(email="email@email", id="123", real_name="123"),
        "reason": "",
        # execute_decision no longer defaults these itself (#194 duplication
        # cleanup): both production call sites always pass them explicitly,
        # so the only place still relying on a default was this fixture --
        # baseline "slack"/"NA"/"NA" values here instead, matching what the
        # removed defaults used to provide. Tests exercising the "cli" path
        # override these via {**execute_decision_info, ...} rather than a
        # duplicate keyword argument (passing the same key both via **dict
        # and explicitly is a TypeError).
        "request_source": "slack",
        "verified_arn": "NA",
        "verified_user_id": "NA",
        "channel_id": "C123",
        "message_ts": "123.456",
        "start_granting": None,
    }


@pytest.fixture(
    params=[
        {
            "description": """If we have two statements, and one of them explicitly denies (with self_approval = False)
            while the other allows (with self_approval = True), then we should deny self_approval.""",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": [
                                    "CTO@test.com",
                                ],
                                "allow_self_approval": True,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": [
                                    "Approver2@test.com",
                                    "CTO@test.com",
                                ],
                                "allow_self_approval": False,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "CTO@test.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                approvers=frozenset(["Approver2@test.com"]),
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": [
                                    "CTO@test.com",
                                ],
                                "allow_self_approval": True,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["Approver2@test.com", "CTO@test.com"],
                                "allow_self_approval": False,
                            }
                        ),
                    ]
                ),
            ),
        },
        {
            "description": "Test where allow_self_approval is set to None",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": None,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "CTO@test.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": None,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "Test where allow_self_approval has mixed values of None and False",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": None,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": False,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "CTO@test.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": False,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": None,
                            }
                        ),
                    ]
                ),
            ),
        },
        {
            "description": "Test where allow_self_approval has mixed values of None and True",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": None,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": True,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "CTO@test.com",
            },
            "out": AccessRequestDecision(
                grant=True,
                reason=DecisionReason.SelfApproval,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["CTO@test.com"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "Test where approval_is_not_required is set to None",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": [
                                    "Approver2@test.com",
                                    "CTO@test.com",
                                ],
                                "approval_is_not_required": None,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "Approver2@test.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                approvers=frozenset(["CTO@test.com"]),
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": [
                                    "Approver2@test.com",
                                    "CTO@test.com",
                                ],
                                "approval_is_not_required": None,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "Test where approval_is_not_required has mixed values of None and False",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approval_is_not_required": None,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": False,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "anybody@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": False,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approval_is_not_required": None,
                            }
                        ),
                    ]
                ),
            ),
        },
        {
            "description": "Test where approval_is_not_required has mixed values of None and True",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approval_is_not_required": None,
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": True,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "anybody@example.com",
            },
            "out": AccessRequestDecision(
                grant=True,
                reason=DecisionReason.ApprovalNotRequired,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": True,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "test allow_self_approval and approval_is_not_required None values",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["anybody@example.com"],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "anybody@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["anybody@example.com"],
                                "approval_is_not_required": None,
                                "allow_self_approval": None,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "Grant access if approval is not required",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approval_is_not_required": True,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "anybody@example.com",
            },
            "out": AccessRequestDecision(
                grant=True,
                reason=DecisionReason.ApprovalNotRequired,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approval_is_not_required": True,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "Request requires approval if requester is not an approver",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["one@example.com"],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "second@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                approvers=frozenset(["one@example.com"]),
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["one@example.com"],
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "requester is not an approver and self approval is allowed - RequiresApproval",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["one@example.com"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "second@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                approvers=frozenset(["one@example.com"]),
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["one@example.com"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "requester is an approver, but self approval is not allowed, and there is other approver - RequiresApproval",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": [
                                    "approver@example.com",
                                    "approver2@example.com",
                                ],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "approver@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": [
                                    "approver@example.com",
                                    "approver2@example.com",
                                ],
                            }
                        )
                    ]
                ),
                approvers=frozenset({"approver2@example.com"}),
            ),
        },
        {
            "description": "self approval is allowed and requester is approver -SelfApproval",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["approver@example.com"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "approver@example.com",
            },
            "out": AccessRequestDecision(
                grant=True,
                reason=DecisionReason.SelfApproval,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "approvers": ["approver@example.com"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "no approvers - NoApprovers",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "example@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    frozenset(
                        [
                            Statement.model_validate(
                                {
                                    "resource_type": "Account",
                                    "resource": ["*"],
                                    "permission_set": ["*"],
                                }
                            )
                        ]
                    )
                ),
            ),
        },
        {
            "description": "requester is an approver, but self approval is not allowed - NoApprovers",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "approver@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "no approvers but self approval is allowed - NoApprovers",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["*"],
                                "permission_set": ["*"],
                                "allow_self_approval": True,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "example@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoApprovers,
                based_on_statements=frozenset(
                    frozenset(
                        [
                            Statement.model_validate(
                                {
                                    "resource_type": "Account",
                                    "resource": ["*"],
                                    "permission_set": ["*"],
                                    "allow_self_approval": True,
                                }
                            )
                        ]
                    )
                ),
            ),
        },
        {
            "description": "statement is not affected by the access request - NoStatements",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["ReadOnlyAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "requester@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.NoStatements,
                based_on_statements=frozenset([]),
            ),
        },
        {
            "description": "multiple statements affecting the access request, some require approval and some don't",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": True,
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "approver@example.com",
            },
            "out": AccessRequestDecision(
                grant=True,
                reason=DecisionReason.ApprovalNotRequired,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approval_is_not_required": True,
                            }
                        ),
                    ]
                ),
            ),
        },
        {
            "description": "multiple statements affecting the access request, with different sets of approvers.",
            "in": {
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver1@example.com"],
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver2@example.com"],
                            }
                        ),
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "requester@example.com",
            },
            "out": AccessRequestDecision(
                grant=False,
                reason=DecisionReason.RequiresApproval,
                approvers=frozenset(["approver1@example.com", "approver2@example.com"]),
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver1@example.com"],
                            }
                        ),
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver2@example.com"],
                            }
                        ),
                    ]
                ),
            ),
        },
    ],
    ids=lambda t: t["description"],
)
def test_cases_for_access_request_decision(request):
    return request.param


@pytest.fixture(
    params=[
        {
            "description": "approver is approver",
            "in": {
                "action": entities.ApproverAction.Approve,
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "requester@example.com",
                "approver_email": "approver@example.com",
            },
            "out": ApproveRequestDecision(
                grant=True,
                permit=True,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "approver is approver but self approval is not allowed",
            "in": {
                "action": entities.ApproverAction.Approve,
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                                "allow_self_approval": False,
                            }
                        )
                    ]
                ),
                "account_id": "111111111111",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "approver@example.com",
                "approver_email": "approver@example.com",
            },
            "out": ApproveRequestDecision(
                grant=False,
                permit=False,
                based_on_statements=frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                                "allow_self_approval": False,
                            }
                        )
                    ]
                ),
            ),
        },
        {
            "description": "approver is not an approver",
            "in": {
                "action": entities.ApproverAction.Approve,
                "statements": frozenset(
                    [
                        Statement.model_validate(
                            {
                                "resource_type": "Account",
                                "resource": ["111111111111"],
                                "permission_set": ["AdministratorAccess"],
                                "approvers": ["approver@example.com"],
                            }
                        )
                    ]
                ),
                "account_id": "222222222222",
                "permission_set_name": "AdministratorAccess",
                "requester_email": "requester@example.com",
                "approver_email": "notapprover@example.com",
            },
            "out": ApproveRequestDecision(
                grant=False,
                permit=False,
                based_on_statements=frozenset(),
            ),
        },
    ],
    ids=lambda t: t["description"],
)
def test_cases_for_approve_request_decision(request):
    return request.param


def test_make_decision_on_access_request(test_cases_for_access_request_decision):
    actual = make_decision_on_access_request(**test_cases_for_access_request_decision["in"])
    expected = test_cases_for_access_request_decision["out"]

    # Compare grant and reason attributes directly
    assert actual.grant == expected.grant
    assert actual.reason == expected.reason

    # Compare based_on_statements attributes as sets to ignore order
    assert set(actual.based_on_statements) == set(expected.based_on_statements)

    # Compare approvers attributes directly (assuming it is not a set/frozenset)
    assert actual.approvers == expected.approvers


def test_make_decision_on_approve_request(test_cases_for_approve_request_decision):
    assert (
        make_decision_on_approve_request(**test_cases_for_approve_request_decision["in"]) == test_cases_for_approve_request_decision["out"]
    )


@pytest.fixture(params=["account", "group"])
def overlapping_self_approval_policies(request):
    member_group_id = "11111111-1111-1111-1111-111111111111"
    if request.param == "account":
        model = Statement
        allow_resource = {"resource": ["*"], "permission_set": ["*"]}
        deny_resource = {"resource": ["111111111111"], "permission_set": ["AdministratorAccess"]}
        target = {"account_id": "111111111111", "permission_set_name": "AdministratorAccess"}
    else:
        model = GroupStatement
        allow_resource = {"resource": [member_group_id, "22222222-2222-2222-2222-222222222222"]}
        deny_resource = {"resource": [member_group_id]}
        target = {"group_id": member_group_id}
    allow = model.model_validate({**allow_resource, "approvers": ["CTO@test.com"], "allow_self_approval": True})
    deny = model.model_validate(
        {
            **deny_resource,
            "approvers": ["CTO@test.com", "Approver2@test.com"],
            "allow_self_approval": False,
            "allowed_groups": [member_group_id],
        }
    )
    return (
        allow,
        deny,
        {
            **target,
            "requester_email": "cto@test.com",
            "requester_group_ids": frozenset([member_group_id]),
        },
    )


@pytest.mark.parametrize(
    ("approver_email", "permitted"),
    [("CtO@test.com", False), ("approver2@test.com", True), ("outsider@test.com", False)],
    ids=["self-approval-denied", "independent-approval-allowed", "unlisted-approver-denied"],
)
def test_overlapping_self_approval_deny_from_intake_to_click(overlapping_self_approval_policies, approver_email, permitted):
    allow, deny, request = overlapping_self_approval_policies
    statements = frozenset([allow, deny])
    intake = make_decision_on_access_request(statements=statements, **request)
    assert intake.grant is False
    assert intake.reason == DecisionReason.RequiresApproval
    assert intake.approvers == frozenset(["Approver2@test.com"])
    assert intake.based_on_statements == statements

    click = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=statements,
        approver_email=approver_email,
        **request,
    )
    assert click.permit is permitted
    assert click.grant is permitted
    assert click.based_on_statements == (frozenset([deny]) if permitted else statements)


@pytest.mark.parametrize(
    "deny_overrides",
    [
        {"allow_self_approval": None},
        {"allowed_users": ["other@test.com"], "allowed_groups": []},
        {"allowed_groups": ["33333333-3333-3333-3333-333333333333"]},
        {"approvers": ["Approver2@test.com"]},
        {"resource": []},
    ],
    ids=["unset-not-explicit-deny", "ineligible-user", "ineligible-group", "requester-not-listed", "unaffected-resource"],
)
def test_self_approval_ignores_nonapplicable_denies(overlapping_self_approval_policies, deny_overrides):
    allow, deny, request = overlapping_self_approval_policies
    deny = type(deny).model_validate({**deny.model_dump(), **deny_overrides})
    statements = frozenset([allow, deny])
    intake = make_decision_on_access_request(statements=statements, **request)
    assert intake.grant is True
    assert intake.reason == DecisionReason.SelfApproval
    assert intake.based_on_statements == frozenset([allow])

    click = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=statements,
        approver_email="CtO@test.com",
        **request,
    )
    assert click.permit is True
    assert click.grant is True
    assert click.based_on_statements == frozenset([allow])


def test_make_decision_on_approve_request_recognizes_self_approval_despite_case_mismatch():
    """Regression test for a real self-approval bypass found in a final
    pre-delivery review: for a CLI-sourced request, requester_email passed
    in here is the pinned, verified Identity Center email
    (handle_button_click's eligibility_email), while approver_email is
    whoever clicked Approve's *current Slack profile* email -- two
    different identity sources for the same physical person. A raw `==`
    comparison made a same-person click that merely differed in case
    register as is_self_approval=False, which the decision's own boolean
    (`is_self_approval and allow_self_approval or not is_self_approval`)
    then treated as "a different, legitimate approver approved this" --
    silently permitting the grant even though allow_self_approval is
    explicitly false for this statement. The same person must be
    recognized as such regardless of case."""
    # Domain kept lowercase throughout, deliberately: pydantic's EmailStr
    # lowercases the *domain* part on its own (verified separately -- e.g.
    # "Alice@Corp.com" becomes "Alice@corp.com"), which would otherwise
    # make approver_email fail the `in statement.approvers` membership
    # check for an unrelated reason and never even reach the
    # is_self_approval comparison this test means to isolate. Only the
    # *local* part's case differs between approver_email and
    # requester_email here -- EmailStr leaves that alone, so this cleanly
    # exercises just the fix.
    statement = Statement.model_validate(
        {
            "resource_type": "Account",
            "resource": ["111111111111"],
            "permission_set": ["AdministratorAccess"],
            "approvers": ["Alice@corp.com"],
            "allow_self_approval": False,
        }
    )
    decision = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=frozenset([statement]),
        account_id="111111111111",
        permission_set_name="AdministratorAccess",
        # Exactly matches the statement's own approvers entry, so the
        # membership check passes regardless of normalization -- isolating
        # is_self_approval as the only thing left that can differ.
        approver_email="Alice@corp.com",
        # The requester's pinned, verified email differs from the approver
        # entry only by local-part case -- the same person, resolved via a
        # different identity source (exactly what a CLI request's
        # verified_email vs. a Slack profile email produces).
        requester_email="alice@corp.com",
    )
    assert decision.permit is False, "a case-differing self-approval must still be recognized as self-approval and denied"
    assert decision.grant is False


def test_make_decision_on_approve_request_still_allows_self_approval_when_permitted():
    """Companion to the test above: when allow_self_approval is true, a
    case-differing self-approval must still be *granted*, not accidentally
    denied by the same normalization fix -- this proves the fix correctly
    recognizes the match (not just happens to fail closed)."""
    statement = Statement.model_validate(
        {
            "resource_type": "Account",
            "resource": ["111111111111"],
            "permission_set": ["AdministratorAccess"],
            "approvers": ["Alice@corp.com"],
            "allow_self_approval": True,
        }
    )
    decision = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=frozenset([statement]),
        account_id="111111111111",
        permission_set_name="AdministratorAccess",
        approver_email="Alice@corp.com",
        requester_email="alice@corp.com",
    )
    assert decision.permit is True
    assert decision.grant is True


def test_make_decision_on_approve_request_still_denies_a_different_person_approving():
    """Companion test: normalizing case must not make two genuinely
    different people's emails collide -- only an exact case-insensitive
    match should be treated as the same person."""
    statement = Statement.model_validate(
        {
            "resource_type": "Account",
            "resource": ["111111111111"],
            "permission_set": ["AdministratorAccess"],
            "approvers": ["alice@corp.com", "bob@corp.com"],
            "allow_self_approval": False,
        }
    )
    decision = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=frozenset([statement]),
        account_id="111111111111",
        permission_set_name="AdministratorAccess",
        approver_email="Bob@corp.com",
        requester_email="alice@corp.com",
    )
    # Bob approving Alice's request is a normal, legitimate approval, not a
    # self-approval -- must still be permitted.
    assert decision.permit is True
    assert decision.grant is True


def test_execute_access_request_decision(
    test_cases_for_access_request_decision,
    execute_decision_info,
):
    if test_cases_for_access_request_decision["out"].grant is not True:
        # Terminal denials write a "declined" audit entry; keep S3 mocked.
        with patch.object(access_control.s3, "log_operation"):
            assert execute_decision(decision=test_cases_for_access_request_decision["out"], **execute_decision_info) is None


def test_execute_approve_request_decision(
    test_cases_for_approve_request_decision,
    execute_decision_info,
):
    if test_cases_for_approve_request_decision["out"].grant is not True:
        assert execute_decision(decision=test_cases_for_approve_request_decision["out"], **execute_decision_info) is None


def test_make_and_excute_access_request_decision(
    test_cases_for_access_request_decision,
    execute_decision_info,
):
    decision = make_decision_on_access_request(**test_cases_for_access_request_decision["in"])
    if decision.grant is not True:
        # Terminal denials write a "declined" audit entry; keep S3 mocked.
        with patch.object(access_control.s3, "log_operation"):
            assert execute_decision(decision=decision, **execute_decision_info) is None


def test_make_and_excute_approve_request_decision(
    test_cases_for_approve_request_decision,
    execute_decision_info,
):
    decision = make_decision_on_approve_request(**test_cases_for_approve_request_decision["in"])
    if decision.grant is not True:
        assert execute_decision(decision=decision, **execute_decision_info) is None


GRANTED = SimpleNamespace(request_id="req-1", status="SUCCEEDED")


def test_execute_decision_grants_against_verified_user_id_for_cli_requests_without_reresolving_email(execute_decision_info):
    """Regression test for the UserId-threading gap: a CLI request's
    identity is verified once, at submission time, against a specific
    UserId (cli_auth.extract_identity, cross-checked again by
    handle_cli_access_request's email round-trip) -- execute_decision must
    grant against that exact UserId, not re-resolve requester.email through
    a second, independent Identity Store lookup at approval time that could
    disagree with the one actually verified (a directory change in between,
    or a primary-email lookup that legitimately falls through to a
    different person via the secondary-domain fallback). Verified by
    asserting get_user_principal_id_by_email is never even called when a
    CLI verified_user_id is supplied, and that the account assignment and
    audit entry are both created against that exact UserId."""
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())
    verified_user_id = "u-verified-from-cli-session"

    with (
        patch.object(
            access_control.sso,
            "describe_sso_instance",
            return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
        ),
        patch.object(
            access_control.sso,
            "get_permission_set_by_name",
            return_value=SimpleNamespace(
                arn="arn:aws:sso:::permissionSet/ssoins-1/ps-1", name=execute_decision_info["permission_set_name"]
            ),
        ),
        patch.object(access_control.sso, "get_user_principal_id_by_email") as mock_resolve_by_email,
        patch.object(access_control.sso, "grant_account_assignment", return_value=GRANTED) as mock_create_assignment,
        patch.object(access_control.schedule, "create_revoke_schedule") as mock_schedule,
        patch.object(access_control.schedule, "replace_older_revokes", return_value=([], [])),
        patch.object(access_control.s3, "log_operation") as mock_log_operation,
    ):
        result = execute_decision(
            decision=decision,
            **{
                **execute_decision_info,
                "request_source": "cli",
                "verified_arn": "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin/req@example.com",
                "verified_user_id": verified_user_id,
            },
        )

    assert result is not None
    # The revoker's entry for the expiry records the source the schedule carries.
    assert mock_schedule.call_args.args[1].request_source == "cli"
    mock_resolve_by_email.assert_not_called()
    account_assignment = mock_create_assignment.call_args.args[2]
    assert account_assignment.user_principal_id == verified_user_id
    audit_entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert audit_entry.sso_user_principal_id == verified_user_id
    assert audit_entry.secondary_domain_was_used is False


def test_execute_decision_still_resolves_by_email_for_slack_requests(execute_decision_info):
    """Companion to the test above: a "slack" request has no submission-time
    -verified UserId to grant against -- execute_decision must fall back to
    the pre-existing email-based resolution unchanged, not silently skip the
    grant or use a placeholder UserId. See
    test_execute_decision_fails_closed_for_a_cli_request_missing_verified_user_id
    for why a "cli" request with no verified_user_id is handled differently
    (#194 B6): unlike a "slack" request, it must not silently fall back to
    this same email-based resolution."""
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())
    resolved_user_id = "u-resolved-by-email"

    with (
        patch.object(
            access_control.sso,
            "describe_sso_instance",
            return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
        ),
        patch.object(
            access_control.sso,
            "get_permission_set_by_name",
            return_value=SimpleNamespace(
                arn="arn:aws:sso:::permissionSet/ssoins-1/ps-1", name=execute_decision_info["permission_set_name"]
            ),
        ),
        patch.object(access_control.sso, "get_user_principal_id_by_email", return_value=(resolved_user_id, False)) as mock_resolve_by_email,
        patch.object(access_control.sso, "grant_account_assignment", return_value=GRANTED) as mock_create_assignment,
        patch.object(access_control.schedule, "create_revoke_schedule"),
        patch.object(access_control.schedule, "replace_older_revokes", return_value=([], [])),
        patch.object(access_control.s3, "log_operation"),
    ):
        result = execute_decision(decision=decision, **execute_decision_info)

    assert result is not None
    mock_resolve_by_email.assert_called_once()
    account_assignment = mock_create_assignment.call_args.args[2]
    assert account_assignment.user_principal_id == resolved_user_id


def test_execute_decision_fails_closed_for_a_cli_request_missing_verified_user_id(execute_decision_info):
    """Regression test (#194 B6): a request_source="cli" request with
    verified_user_id still "NA" -- the only way this combination occurs is a
    pending approval message posted before verified_user_id existed on this
    field -- must not silently fall back to the email-based resolution
    "slack" requests use. That fallback includes the secondary-domain
    fuzzy-match mechanism, which is exactly what the CLI's stricter,
    submission-time-verified identity path exists to avoid trusting; a
    message explicitly labeled "Source: CLI" silently using it anyway would
    defeat the whole point. Verified by asserting the grant is refused
    (raises) before either get_user_principal_id_by_email or
    grant_account_assignment is ever called -- nothing
    is granted through the weaker mechanism, not even accidentally."""
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())

    with (
        patch.object(
            access_control.sso,
            "describe_sso_instance",
            return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
        ),
        patch.object(
            access_control.sso,
            "get_permission_set_by_name",
            return_value=SimpleNamespace(
                arn="arn:aws:sso:::permissionSet/ssoins-1/ps-1", name=execute_decision_info["permission_set_name"]
            ),
        ),
        patch.object(access_control.sso, "get_user_principal_id_by_email") as mock_resolve_by_email,
        patch.object(access_control.sso, "grant_account_assignment") as mock_create_assignment,
        patch.object(access_control.s3, "log_operation") as mock_log_operation,
        pytest.raises(ValueError, match="no verified UserId"),
    ):
        execute_decision(
            decision=decision,
            **{
                **execute_decision_info,
                "request_source": "cli",
                "verified_arn": "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin/req@example.com",
                "verified_user_id": "NA",
            },
        )

    mock_resolve_by_email.assert_not_called()
    mock_create_assignment.assert_not_called()

    # A failure before access is live writes exactly one "incomplete" entry.
    mock_log_operation.assert_called_once()
    audit_entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert audit_entry.operation_type == "incomplete"
    assert audit_entry.request_id == "NA"
    assert audit_entry.sso_user_principal_id == "NA"
    assert "no verified UserId" in audit_entry.error_message


def test_get_requester_group_ids_uses_verified_user_id_directly_for_cli_requests():
    """Regression test (#194 B4 residual, found live by Andrey Devyatkin):
    when a CLI request's already-verified UserId is available, group
    membership must be looked up directly against that principal via
    sso.list_groups_for_user -- not re-derived by resolving requester_email
    through get_user_principal_id_by_email, which applies the same
    secondary-domain fuzzy-match fallback the CLI identity path elsewhere
    explicitly distrusts. Re-deriving could resolve to a *different*
    principal than verified_user_id, the one actually being granted access
    -- making the eligibility decision and the grant target evaluate two
    different people. Verified by asserting get_user_principal_id_by_email
    is never called at all, not just that the right groups come back."""
    expected_group_ids = frozenset({"g-1", "g-2"})

    with (
        patch.object(
            access_control.sso,
            "describe_sso_instance",
            return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
        ),
        patch.object(access_control.sso, "get_user_principal_id_by_email") as mock_resolve_by_email,
        patch.object(access_control.sso, "list_groups_for_user", return_value=expected_group_ids) as mock_list_groups,
    ):
        result = access_control.get_requester_group_ids("req@example.com", verified_user_id="u-verified-from-cli-session")

    assert result == expected_group_ids
    mock_resolve_by_email.assert_not_called()
    mock_list_groups.assert_called_once_with("d-1234", "u-verified-from-cli-session", access_control.identitystore_client)


def test_get_requester_group_ids_still_resolves_by_email_when_no_verified_user_id():
    """Companion to the test above: without a verified_user_id (the Slack
    modal path, which has no pre-verified identity of its own), group
    membership resolution must fall back to the pre-existing
    email-based lookup unchanged."""
    expected_group_ids = frozenset({"g-3"})
    resolved_user_id = "u-resolved-by-email"

    with (
        patch.object(
            access_control.sso,
            "describe_sso_instance",
            return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
        ),
        patch.object(access_control.sso, "get_user_principal_id_by_email", return_value=(resolved_user_id, False)) as mock_resolve_by_email,
        patch.object(access_control.sso, "list_groups_for_user", return_value=expected_group_ids) as mock_list_groups,
    ):
        result = access_control.get_requester_group_ids("req@example.com")

    assert result == expected_group_ids
    mock_resolve_by_email.assert_called_once()
    mock_list_groups.assert_called_once_with("d-1234", resolved_user_id, access_control.identitystore_client)


# ---------------------------------------------------------------------------
# Audit entries for declined and incomplete requests
# ---------------------------------------------------------------------------

TERMINAL_DENIAL_REASONS = [DecisionReason.NoStatements, DecisionReason.NoApprovers, DecisionReason.RequesterNotAllowed]
GROUP = entities.aws.SSOGroup(name="TestGroup", id="g-1234", description="test", identity_store_id="d-1234")


def _execute_group(decision, start_granting=None):  # noqa: ANN001, ANN202
    return access_control.execute_decision_on_group_request(
        decision=decision,
        group=GROUP,
        permission_duration=datetime.timedelta(days=1),
        approver=entities.slack.User(email="approver@email", id="U_APPROVER", real_name="approver"),
        requester=entities.slack.User(email="email@email", id="123", real_name="123"),
        reason="",
        identity_store_id="d-1234",
        channel_id="C123",
        message_ts="123.456",
        start_granting=start_granting,
    )


@pytest.mark.parametrize("denial_reason", TERMINAL_DENIAL_REASONS)
def test_execute_decision_logs_declined_entry_for_terminal_denial_reasons(denial_reason, execute_decision_info):
    """An auto-denied request (#98) leaves a "declined" entry; no human decided, so approver is NA."""
    decision = AccessRequestDecision(grant=False, reason=denial_reason, based_on_statements=frozenset())

    with patch.object(access_control.s3, "log_operation") as mock_log_operation:
        result = execute_decision(decision=decision, **execute_decision_info)

    assert result is None
    audit_entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert audit_entry.operation_type == "declined"
    assert audit_entry.decision_reason == denial_reason.value
    assert audit_entry.sso_user_principal_id == "NA"
    assert audit_entry.audit_entry_type == "account"
    assert (audit_entry.approver_slack_id, audit_entry.approver_email) == ("NA", "NA")


def test_execute_decision_declined_audit_failure_does_not_raise(execute_decision_info):
    decision = AccessRequestDecision(grant=False, reason=DecisionReason.NoApprovers, based_on_statements=frozenset())

    with patch.object(access_control.s3, "log_operation", side_effect=RuntimeError("s3 down")):
        assert execute_decision(decision=decision, **execute_decision_info) is None


def test_execute_decision_does_not_log_an_entry_for_requires_approval(execute_decision_info):
    """RequiresApproval is still pending a human; the later click writes the entry."""
    decision = AccessRequestDecision(grant=False, reason=DecisionReason.RequiresApproval, based_on_statements=frozenset())

    with patch.object(access_control.s3, "log_operation") as mock_log_operation:
        result = execute_decision(decision=decision, **execute_decision_info)

    assert result is None
    mock_log_operation.assert_not_called()


@pytest.mark.parametrize("denial_reason", TERMINAL_DENIAL_REASONS)
def test_execute_decision_on_group_request_logs_declined_entry_for_terminal_denial_reasons(denial_reason):
    """Group mirror of the account auto-deny test."""
    decision = AccessRequestDecision(grant=False, reason=denial_reason, based_on_statements=frozenset())

    with patch.object(access_control.s3, "log_operation") as mock_log_operation:
        result = _execute_group(decision)

    assert result is None
    audit_entry = mock_log_operation.call_args.kwargs["audit_entry"]
    assert audit_entry.operation_type == "declined"
    assert audit_entry.decision_reason == denial_reason.value
    assert audit_entry.audit_entry_type == "group"
    assert audit_entry.request_source == "slack"
    assert audit_entry.group_id == "g-1234"
    assert (audit_entry.approver_slack_id, audit_entry.approver_email) == ("NA", "NA")


def test_execute_decision_on_group_request_declined_audit_failure_does_not_raise():
    decision = AccessRequestDecision(grant=False, reason=DecisionReason.NoApprovers, based_on_statements=frozenset())

    with patch.object(access_control.s3, "log_operation", side_effect=RuntimeError("s3 down")):
        assert _execute_group(decision) is None


@pytest.fixture
def account_grant_mocks():
    """Mocks every AWS dependency of a successful account grant, keyed by function name."""
    with ExitStack() as stack:
        yield {
            "describe_sso_instance": stack.enter_context(
                patch.object(
                    access_control.sso,
                    "describe_sso_instance",
                    return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
                )
            ),
            "get_permission_set_by_name": stack.enter_context(
                patch.object(
                    access_control.sso,
                    "get_permission_set_by_name",
                    return_value=SimpleNamespace(arn="arn:aws:sso:::permissionSet/ssoins-1/ps-1", name="ResolvedPermissionSet"),
                )
            ),
            "get_user_principal_id_by_email": stack.enter_context(
                patch.object(access_control.sso, "get_user_principal_id_by_email", return_value=("u-resolved", False))
            ),
            "grant": stack.enter_context(patch.object(access_control.sso, "grant_account_assignment", return_value=GRANTED)),
            **_schedule_and_audit_mocks(stack),
        }


@pytest.fixture
def group_grant_mocks():
    """Mocks every AWS dependency of a successful group grant, keyed by function name."""
    with ExitStack() as stack:
        yield {
            "describe_sso_instance": stack.enter_context(
                patch.object(
                    access_control.sso,
                    "describe_sso_instance",
                    return_value=SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234"),
                )
            ),
            "get_user_principal_id_by_email": stack.enter_context(
                patch.object(access_control.sso, "get_user_principal_id_by_email", return_value=("u-resolved", False))
            ),
            "grant": stack.enter_context(patch.object(access_control.sso, "grant_group_membership", return_value="m-1")),
            **_schedule_and_audit_mocks(stack),
        }


def _schedule_and_audit_mocks(stack: ExitStack) -> dict:
    return {
        "create_revoke_schedule": stack.enter_context(patch.object(access_control.schedule, "create_revoke_schedule")),
        "replace_older_revokes": stack.enter_context(patch.object(access_control.schedule, "replace_older_revokes", return_value=([], []))),
        "delete_schedule": stack.enter_context(patch.object(access_control.schedule, "delete_schedule")),
        "log_operation": stack.enter_context(patch.object(access_control.s3, "log_operation")),
    }


@pytest.fixture(params=["account", "group"])
def grant_path(request, execute_decision_info):
    """Account or group grant: its mocks, and a function that runs it."""
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())
    if request.param == "account":
        mocks = request.getfixturevalue("account_grant_mocks")
        return SimpleNamespace(
            kind="account",
            run=lambda start_granting=None: execute_decision(
                decision=decision, **execute_decision_info | {"start_granting": start_granting}
            ),
            **mocks,
        )
    mocks = request.getfixturevalue("group_grant_mocks")
    return SimpleNamespace(kind="group", run=lambda start_granting=None: _execute_group(decision, start_granting), **mocks)


def _entries(log_operation: MagicMock) -> list:
    return [c.kwargs["audit_entry"] for c in log_operation.call_args_list]


def _new_schedule_name(grant_path) -> str:
    return grant_path.create_revoke_schedule.call_args.args[1].schedule_name


def test_a_confirmed_grant_schedules_first_then_replaces_older_revokes(grant_path):
    old_event = object()
    grant_path.replace_older_revokes.return_value = ([old_event], [])
    calls = MagicMock()
    for name in ("create_revoke_schedule", "grant", "log_operation", "replace_older_revokes"):
        calls.attach_mock(getattr(grant_path, name), name)

    result = grant_path.run()

    assert [c[0] for c in calls.mock_calls] == ["create_revoke_schedule", "grant", "log_operation", "replace_older_revokes"]
    client, revoke_event, ends_at = grant_path.create_revoke_schedule.call_args.args
    assert client is access_control.schedule_create_client  # one attempt: a retry would fail as "already exists"
    assert (revoke_event.channel_id, revoke_event.message_ts) == ("C123", "123.456")
    assert grant_path.replace_older_revokes.call_args.args[1:] == (revoke_event, ends_at)
    assert result == access_control.GrantResult(ends_at=ends_at, replaced=[old_event])
    assert [e.operation_type for e in _entries(grant_path.log_operation)] == ["grant"]
    grant_path.delete_schedule.assert_not_called()


def test_a_failed_revoke_schedule_grants_nothing(grant_path):
    grant_path.create_revoke_schedule.side_effect = RuntimeError("scheduler throttled")

    with pytest.raises(RuntimeError, match="scheduler throttled"):
        grant_path.run()

    grant_path.grant.assert_not_called()
    (entry,) = _entries(grant_path.log_operation)
    assert (entry.operation_type, entry.error_message) == ("incomplete", "scheduler throttled")


def test_the_click_lock_starts_granting_just_before_the_revoke_is_scheduled(grant_path):
    calls = MagicMock()
    for name in ("get_user_principal_id_by_email", "create_revoke_schedule", "grant"):
        calls.attach_mock(getattr(grant_path, name), name)

    grant_path.run(calls.start_granting)

    assert [c[0] for c in calls.mock_calls] == ["get_user_principal_id_by_email", "start_granting", "create_revoke_schedule", "grant"]


def test_a_lost_click_lock_schedules_and_grants_nothing(grant_path):
    with pytest.raises(RuntimeError, match="lock lost"):
        grant_path.run(MagicMock(side_effect=RuntimeError("lock lost")))

    grant_path.create_revoke_schedule.assert_not_called()
    grant_path.grant.assert_not_called()


def test_a_confirmed_refusal_deletes_only_the_new_schedule(grant_path):
    grant_path.grant.side_effect = access_control.sso.GrantRejected("AccessDeniedException")

    with pytest.raises(access_control.sso.GrantRejected):
        grant_path.run()

    grant_path.delete_schedule.assert_called_once_with(access_control.schedule_client, _new_schedule_name(grant_path))
    grant_path.replace_older_revokes.assert_not_called()
    (entry,) = _entries(grant_path.log_operation)
    assert (entry.operation_type, entry.error_message) == ("incomplete", "AccessDeniedException")
    assert entry.sso_user_principal_id == "u-resolved"


def test_a_refusal_still_raises_when_its_schedule_cannot_be_deleted(grant_path):
    grant_path.grant.side_effect = access_control.sso.GrantRejected("AccessDeniedException")
    grant_path.delete_schedule.side_effect = RuntimeError("scheduler down")

    with pytest.raises(access_control.sso.GrantRejected):
        grant_path.run()


@pytest.mark.parametrize(
    "error",
    [
        botocore.exceptions.ReadTimeoutError(endpoint_url="https://sso"),
        botocore.exceptions.ClientError(
            {"Error": {"Code": "InternalServerException"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "Create"
        ),
        botocore.exceptions.ClientError({"Error": {"Code": "ConflictException"}, "ResponseMetadata": {"HTTPStatusCode": 409}}, "Create"),
    ],
)
def test_an_unknown_outcome_keeps_every_revoke(grant_path, error):
    """The create may have gone through behind a lost response, so no schedule may go."""
    grant_path.grant.side_effect = error

    result = grant_path.run()

    assert result.unconfirmed == str(error)
    assert not result.provisioning
    grant_path.delete_schedule.assert_not_called()
    grant_path.replace_older_revokes.assert_not_called()
    (entry,) = _entries(grant_path.log_operation)
    assert entry.operation_type == "incomplete"
    assert entry.error_message == f"grant outcome unknown: {error}"


def test_a_message_less_error_still_leaves_the_outcome_unknown(grant_path):
    """str(TimeoutError()) is empty; an empty reason must not read as a confirmed grant."""
    grant_path.grant.side_effect = TimeoutError()

    result = grant_path.run()

    assert result.unconfirmed == "TimeoutError"
    grant_path.delete_schedule.assert_not_called()
    (entry,) = _entries(grant_path.log_operation)
    assert entry.error_message == "grant outcome unknown: TimeoutError"


def test_failing_to_delete_older_revokes_keeps_the_grant_and_warns(grant_path):
    grant_path.replace_older_revokes.side_effect = RuntimeError("scheduler down")

    result = grant_path.run()

    assert result.unconfirmed is None
    assert result.replaced == []
    assert result.warnings == [
        "an earlier revoke of this access could not be removed, so access may end at that earlier time: scheduler down"
    ]


def test_a_partly_failed_replacement_marks_the_deleted_revokes_and_warns_about_the_rest(grant_path):
    old_event = object()
    grant_path.replace_older_revokes.return_value = ([old_event], [RuntimeError("scheduler down")])

    result = grant_path.run()

    assert result.replaced == [old_event]
    assert result.warnings == [
        "an earlier revoke of this access could not be removed, so access may end at that earlier time: scheduler down"
    ]


@pytest.mark.parametrize("incomplete_write_fails", [False, True])
def test_a_grant_audit_failure_still_replaces_older_revokes(grant_path, incomplete_write_fails):
    """#238: an S3 failure costs the audit record, never the expiry; the grant stays (fail-open)."""
    old_event = object()
    grant_path.replace_older_revokes.return_value = ([old_event], [])
    grant_path.log_operation.side_effect = [RuntimeError("s3 down on grant"), RuntimeError("s3 down") if incomplete_write_fails else None]

    result = grant_path.run()

    assert result.replaced == [old_event]
    assert result.warnings == ["the audit record could not be written: s3 down on grant"]
    entries = _entries(grant_path.log_operation)
    assert [e.operation_type for e in entries] == ["grant", "incomplete"]
    assert entries[1].error_message == "granted but grant audit write failed: s3 down on grant"


def test_a_failure_before_the_schedule_falls_back_to_the_requested_permission_set_name(execute_decision_info, account_grant_mocks):
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())
    account_grant_mocks["get_permission_set_by_name"].side_effect = RuntimeError("permission set not found")

    with pytest.raises(RuntimeError, match="permission set not found"):
        execute_decision(decision=decision, **execute_decision_info)

    account_grant_mocks["create_revoke_schedule"].assert_not_called()
    (entry,) = _entries(account_grant_mocks["log_operation"])
    assert entry.role_name == execute_decision_info["permission_set_name"]
    assert entry.secondary_domain_was_used is False


def test_group_revoke_events_carry_no_membership_id(group_grant_mocks):
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())

    _execute_group(decision)

    revoke_event = group_grant_mocks["create_revoke_schedule"].call_args.args[1]
    assert "membership_id" not in json.loads(revoke_event.json())["group_assignment"]
    (entry,) = _entries(group_grant_mocks["log_operation"])
    assert entry.group_membership_id == "m-1"


# ---------------------------------------------------------------------------
# Fault injection against Identity Center itself, with the real sso grant calls
# ---------------------------------------------------------------------------


def _client_error(code: str, status: int, **extra: str) -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}, **extra}, "Op")


def _creation(status: str) -> dict:
    return {
        "AccountAssignmentCreationStatus": {
            "Status": status,
            "RequestId": "req-1",
            "TargetId": "1233321",
            "TargetType": "AWS_ACCOUNT",
            "PermissionSetArn": "arn:aws:sso:::permissionSet/ssoins-1/ps-1",
            "PrincipalType": "USER",
            "PrincipalId": "u-resolved",
            "FailureReason": "denied by Identity Center" if status == "FAILED" else None,
        }
    }


@pytest.fixture
def identity_center(monkeypatch):
    """The real grant flow over mocked sso-admin and identitystore clients and an in-memory scheduler, 30 s before the deadline."""
    clients = SimpleNamespace(sso=MagicMock(), identitystore=MagicMock(), scheduler=FakeScheduler(), log=MagicMock())
    for name in ("sso_client", "sso_create_client"):
        monkeypatch.setattr(access_control, name, clients.sso)
    for name in ("identitystore_client", "identitystore_create_client"):
        monkeypatch.setattr(access_control, name, clients.identitystore)
    monkeypatch.setattr(access_control, "schedule_client", clients.scheduler)
    monkeypatch.setattr(access_control, "schedule_create_client", clients.scheduler)
    instance = SimpleNamespace(arn="arn:aws:sso:::instance/ssoins-1", identity_store_id="d-1234")
    monkeypatch.setattr(access_control.sso, "describe_sso_instance", lambda *_: instance)
    permission_set = SimpleNamespace(arn="arn:aws:sso:::permissionSet/ssoins-1/ps-1", name="ps")
    monkeypatch.setattr(access_control.sso, "get_permission_set_by_name", lambda *_: permission_set)
    monkeypatch.setattr(access_control.sso, "get_user_principal_id_by_email", lambda **_: ("u-resolved", False))
    monkeypatch.setattr(access_control.s3, "log_operation", clients.log)
    monkeypatch.setattr(access_control.sso.time, "sleep", lambda _: None)
    access_control.sso.start_deadline(MagicMock(get_remaining_time_in_millis=lambda: 90_000))

    clients.sso.create_account_assignment.return_value = _creation("IN_PROGRESS")
    clients.sso.describe_account_assignment_creation_status.return_value = _creation("SUCCEEDED")
    clients.identitystore.get_group_membership_id.side_effect = _client_error("ResourceNotFoundException", 404)
    return clients


def _grant(kind: str, execute_decision_info: dict):  # noqa: ANN202
    decision = AccessRequestDecision(grant=True, reason=DecisionReason.SelfApproval, based_on_statements=frozenset())
    if kind == "account":
        return execute_decision(decision=decision, **execute_decision_info)
    return _execute_group(decision)


def _earlier_revoke(identity_center, kind: str, execute_decision_info: dict) -> str:
    """Seeds the revoke of an earlier grant of the same access, ending now, well before the new one."""
    with patch.object(
        access_control.schedule, "revoke_ends_at", return_value=access_control.schedule.revoke_ends_at(datetime.timedelta(0))
    ):
        _grant(kind, execute_decision_info)
    identity_center.log.reset_mock()
    return next(iter(identity_center.scheduler.schedules))


ACCOUNT_FAULTS = {
    "granted": ({}, "granted"),
    "response lost": ({"create_account_assignment": botocore.exceptions.ReadTimeoutError(endpoint_url="https://sso")}, "unconfirmed"),
    "5xx": ({"create_account_assignment": _client_error("InternalServerException", 500)}, "unconfirmed"),
    "conflict": ({"create_account_assignment": _client_error("ConflictException", 409)}, "unconfirmed"),
    "polling error": ({"describe_account_assignment_creation_status": _client_error("InternalServerException", 500)}, "unconfirmed"),
    "deadline reached": ({"describe_account_assignment_creation_status": _creation("IN_PROGRESS")}, "provisioning"),
    "refused": ({"create_account_assignment": _client_error("AccessDeniedException", 400)}, "rejected"),
    "failed status": ({"describe_account_assignment_creation_status": _creation("FAILED")}, "rejected"),
}
GROUP_FAULTS = {
    "granted": ({}, "granted"),
    "already a member": ({"get_group_membership_id": {"MembershipId": "m-1"}}, "granted"),
    "uniqueness conflict": (
        {"create_group_membership": _client_error("ConflictException", 409, Reason="UNIQUENESS_CONSTRAINT_VIOLATION")},
        "granted",
    ),
    "response lost": (
        {"create_group_membership": botocore.exceptions.ReadTimeoutError(endpoint_url="https://identitystore")},
        "unconfirmed",
    ),
    "concurrent modification": (
        {"create_group_membership": _client_error("ConflictException", 409, Reason="CONCURRENT_MODIFICATION")},
        "unconfirmed",
    ),
    "refused": ({"create_group_membership": _client_error("ValidationException", 400)}, "rejected"),
}
CASES = [("account", *case) for case in ACCOUNT_FAULTS.values()] + [("group", *case) for case in GROUP_FAULTS.values()]
CASE_IDS = [f"account-{name}" for name in ACCOUNT_FAULTS] + [f"group-{name}" for name in GROUP_FAULTS]


@pytest.mark.parametrize(("kind", "faults", "outcome"), CASES, ids=CASE_IDS)
def test_grant_fault_injection(identity_center, execute_decision_info, kind, faults, outcome):  # noqa: PLR0913
    """Only a confirmed grant replaces the earlier revoke; only a confirmed failure removes the new one."""
    earlier = _earlier_revoke(identity_center, kind, execute_decision_info)
    client = identity_center.sso if kind == "account" else identity_center.identitystore
    if outcome == "provisioning":
        access_control.sso.start_deadline(None)
    for method, effect in faults.items():
        mock = getattr(client, method)
        mock.side_effect, mock.return_value = (effect, None) if isinstance(effect, Exception) else (None, effect)

    if outcome == "rejected":
        with pytest.raises(access_control.sso.GrantRejected):
            _grant(kind, execute_decision_info)
        assert list(identity_center.scheduler.schedules) == [earlier]
        return
    result = _grant(kind, execute_decision_info)

    schedules = set(identity_center.scheduler.schedules)
    entries = _entries(identity_center.log)
    if outcome == "granted":
        assert earlier not in schedules and len(schedules) == 1
        assert [e.schedule_name for e in result.replaced] == [earlier]
        assert [e.operation_type for e in entries] == ["grant"]
        return
    assert earlier in schedules and len(schedules) == 2  # noqa: PLR2004
    assert result.replaced == []
    assert [e.operation_type for e in entries] == ["incomplete"]
    if outcome == "provisioning":
        assert result.provisioning
        assert entries[0].error_message == "provisioning still in progress at deadline"
    else:
        assert result.unconfirmed
        assert entries[0].error_message.startswith("grant outcome unknown: ")


@pytest.mark.parametrize("kind", ["account", "group"])
def test_two_racing_grants_of_the_same_access_leave_exactly_one_revoke(identity_center, execute_decision_info, kind):
    """The second grant runs entirely inside the first one's create call, so both schedules exist before either replaces."""
    client, method = (
        (identity_center.sso, "create_account_assignment")
        if kind == "account"
        else (identity_center.identitystore, "create_group_membership")
    )
    first_response = getattr(client, method).return_value
    calls = []

    def create(**_kwargs):  # noqa: ANN202
        calls.append(1)
        if len(calls) == 1:
            _grant(kind, execute_decision_info)
        return first_response

    getattr(client, method).side_effect = create

    _grant(kind, execute_decision_info)

    assert len(calls) == 2  # noqa: PLR2004
    assert len(identity_center.scheduler.schedules) == 1


@pytest.mark.parametrize("kind", ["account", "group"])
def test_of_two_sequential_grants_ending_in_the_same_second_the_later_keeps_its_revoke(identity_center, execute_decision_info, kind):
    ends_at = access_control.schedule.revoke_ends_at(datetime.timedelta(hours=1))
    with (
        patch.object(access_control.schedule, "revoke_ends_at", return_value=ends_at),
        patch.object(access_control.schedule.secrets, "token_hex", side_effect=["ffffffff", "00000000"]),
    ):
        first = _grant(kind, execute_decision_info)
        second = _grant(kind, execute_decision_info)

    assert first.replaced == []
    (survivor,) = identity_center.scheduler.schedules
    assert survivor.endswith("00000000")
    assert [e.schedule_name[-8:] for e in second.replaced] == ["ffffffff"]


@pytest.mark.parametrize("kind", ["account", "group"])
def test_failing_to_delete_the_earlier_revoke_keeps_it(identity_center, execute_decision_info, kind):
    earlier = _earlier_revoke(identity_center, kind, execute_decision_info)
    identity_center.scheduler.fail_delete.add(earlier)

    result = _grant(kind, execute_decision_info)

    assert earlier in identity_center.scheduler.schedules
    assert result.warnings and "may end at that earlier time" in result.warnings[0]


def test_audit_s3_client_is_bounded_well_inside_the_lambda_timeout():
    client_config = access_control.s3.s3.meta.config
    assert (client_config.connect_timeout, client_config.read_timeout) == (2, 3)
    assert client_config.retries == {"mode": "standard", "total_max_attempts": 2}


def test_best_effort_audit_failure_logs_the_full_entry():
    """CloudWatch is the only record of an entry S3 rejected."""
    entry = access_control.s3.AuditEntry(
        reason="r", operation_type="revoke", permission_duration="NA", sso_user_principal_id="u-1", audit_entry_type="account"
    )
    with (
        patch.object(access_control.s3, "log_operation", side_effect=RuntimeError("s3 down")),
        patch.object(access_control.s3, "logger") as mock_logger,
    ):
        error = access_control.s3.log_operation_best_effort(entry)

    assert str(error) == "s3 down"
    logged = mock_logger.exception.call_args.kwargs["extra"]["audit_entry"]
    assert logged["sso_user_principal_id"] == "u-1"
    assert logged["operation_type"] == "revoke"
    assert "timestamp" in logged


def test_log_operation_serializes_schema_version_and_new_fields():
    with patch.object(access_control.s3.s3, "put_object") as mock_put_object:
        access_control.s3.log_operation(
            access_control.s3.AuditEntry(
                reason="r",
                operation_type="incomplete",
                permission_duration=datetime.timedelta(hours=1),
                sso_user_principal_id="u-1",
                audit_entry_type="account",
                decision_reason="Expired",
                error_message="granted but revoke scheduling failed: boom",
            ),
            bucket_name="bucket",
            bucket_prefix="prefix",
        )

    body = json.loads(mock_put_object.call_args.kwargs["Body"])
    assert body["version"] == 2
    assert body["decision_reason"] == "Expired"
    assert body["error_message"] == "granted but revoke scheduling failed: boom"


def _unmentioned_statement(approvers, unmentioned=(), resource="111111111111"):
    return config.parse_statement(
        {
            "ResourceType": "Account",
            "Resource": resource,
            "PermissionSet": "Admin",
            "Approvers": list(approvers),
            "ApproversWithoutMention": list(unmentioned),
        }
    )


def _unmentioned_decision(*statements, requester="requester@example.com"):
    return make_decision_on_access_request(
        statements=frozenset(statements), requester_email=requester, account_id="111111111111", permission_set_name="Admin"
    )


def test_approvers_without_mention_can_approve_but_are_not_notified():
    decision = _unmentioned_decision(_unmentioned_statement(["approver@example.com"], ["UNMENTIONED@example.com"]))

    assert decision.reason == DecisionReason.RequiresApproval
    assert decision.approvers == frozenset(["approver@example.com", "UNMENTIONED@example.com"])
    assert decision.approvers_without_mention == frozenset(["unmentioned@example.com"])
    click = make_decision_on_approve_request(
        action=entities.ApproverAction.Approve,
        statements=frozenset(decision.based_on_statements),
        account_id="111111111111",
        permission_set_name="Admin",
        approver_email="unmentioned@example.com",
        requester_email="requester@example.com",
    )
    assert click.permit is True


def test_an_approver_notified_by_any_matching_statement_is_mentioned():
    decision = _unmentioned_decision(
        _unmentioned_statement([], ["approver@example.com", "unmentioned@example.com"], resource="*"),
        _unmentioned_statement(["APPROVER@example.com"]),
    )

    assert decision.approvers_without_mention == frozenset(["unmentioned@example.com"])


def test_approvers_without_mention_stay_unmentioned_when_the_requester_is_the_only_other_approver():
    decision = _unmentioned_decision(
        _unmentioned_statement(["approver@example.com"], ["unmentioned@example.com"]), requester="approver@example.com"
    )

    assert decision.reason == DecisionReason.RequiresApproval
    assert decision.approvers == frozenset(["unmentioned@example.com"])
    assert decision.approvers_without_mention == frozenset(["unmentioned@example.com"])


def test_an_approver_in_both_lists_of_one_statement_is_mentioned():
    decision = _unmentioned_decision(_unmentioned_statement(["approver@example.com"], ["approver@example.com", "unmentioned@example.com"]))

    assert decision.approvers_without_mention == frozenset(["unmentioned@example.com"])


def test_only_approvers_without_mention_still_require_approval():
    decision = _unmentioned_decision(_unmentioned_statement([], ["unmentioned@example.com"]))

    assert decision.reason == DecisionReason.RequiresApproval
    assert decision.approvers == frozenset(["unmentioned@example.com"])
    assert decision.approvers_without_mention == frozenset(["unmentioned@example.com"])
