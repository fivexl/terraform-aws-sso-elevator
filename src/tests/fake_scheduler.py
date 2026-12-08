"""An in-memory EventBridge Scheduler client, for tests where schedules must outlive one call.

Models what the revoke flow relies on: unique names, one-time at() expressions, NotFound on a
missing schedule. Not modelled: schedule groups, firing, ActionAfterCompletion and paging."""

import re

from botocore.exceptions import ClientError

# ruff: noqa: ANN001, ANN003, ANN101, ANN201, ARG002, N803

AT_EXPRESSION = re.compile(r"at\(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\)")


class FakeScheduler:
    def __init__(self, fail_delete: set[str] | None = None) -> None:
        self.schedules: dict[str, dict] = {}
        self.fail_delete = fail_delete or set()

    def create_schedule(self, Name, ScheduleExpression, Target, **_):
        if not AT_EXPRESSION.fullmatch(ScheduleExpression):
            raise ClientError({"Error": {"Code": "ValidationException"}}, "CreateSchedule")
        if Name in self.schedules:
            raise ClientError({"Error": {"Code": "ConflictException"}}, "CreateSchedule")
        self.schedules[Name] = {"Name": Name, "ScheduleExpression": ScheduleExpression, "Target": Target}

    def delete_schedule(self, Name, **_):
        if Name in self.fail_delete:
            raise ClientError({"Error": {"Code": "InternalServerException"}}, "DeleteSchedule")
        if Name not in self.schedules:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DeleteSchedule")
        del self.schedules[Name]

    def get_schedule(self, Name, **_):
        if Name not in self.schedules:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetSchedule")
        return self.schedules[Name]

    def get_paginator(self, name):
        assert name == "list_schedules"
        fake = self

        class Paginator:
            def paginate(self, **_):
                return [{"Schedules": [{"Name": name} for name in list(fake.schedules)]}]

        return Paginator()
