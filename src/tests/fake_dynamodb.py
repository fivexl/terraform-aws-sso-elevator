"""An in-memory stand-in for the requester's DynamoDB table: the low-level get_item, put_item, update_item
and delete_item, with the condition expressions the code uses evaluated as DynamoDB would."""

import re
from typing import Callable

import botocore.exceptions

TOKEN = re.compile(r"\s*(attribute_not_exists\(|\(|\)|AND\b|OR\b|=|<|[#:]?\w+)")


def _error(code: str, operation: str, item: dict | None = None) -> botocore.exceptions.ClientError:
    response = {"Error": {"Code": code, "Message": code}} | ({"Item": item} if item else {})
    return botocore.exceptions.ClientError(response, operation)


class _Condition:
    """Recursive descent over OR, AND, parentheses, attribute_not_exists(), = and <."""

    def __init__(self, expression: str, names: dict, values: dict, item: dict | None) -> None:
        self.tokens = [t.strip() for t in TOKEN.findall(expression)]
        self.names, self.values, self.item = names, values, item or {}

    def evaluate(self) -> bool:
        result = self._or()
        assert not self.tokens, f"unparsed: {self.tokens}"
        return result

    def _or(self) -> bool:
        result = self._and()
        while self.tokens[:1] == ["OR"]:
            self.tokens.pop(0)
            result = self._and() or result
        return result

    def _and(self) -> bool:
        result = self._factor()
        while self.tokens[:1] == ["AND"]:
            self.tokens.pop(0)
            result = self._factor() and result
        return result

    def _factor(self) -> bool:
        token = self.tokens.pop(0)
        if token == "(":
            result = self._or()
            assert self.tokens.pop(0) == ")"
            return result
        if token == "attribute_not_exists(":
            name = self._name(self.tokens.pop(0))
            assert self.tokens.pop(0) == ")"
            return name not in self.item
        left, op, right = self._operand(token), self.tokens.pop(0), self._operand(self.tokens.pop(0))
        if left is None or right is None:
            return False
        (left_type, left_value), (right_type, right_value) = next(iter(left.items())), next(iter(right.items()))
        if left_type != right_type:
            return False
        if left_type == "N":
            left_value, right_value = float(left_value), float(right_value)
        return left_value == right_value if op == "=" else left_value < right_value

    def _name(self, token: str) -> str:
        return self.names[token] if token.startswith("#") else token

    def _operand(self, token: str) -> dict | None:
        return self.values[token] if token.startswith(":") else self.item.get(self._name(token))


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.put_error = None
        # Called before each write, so a test can make one fail.
        self.before_write = None
        # The operation whose next write lands but whose response is lost, so the client sends it again.
        self.lose_response_of: str | None = None
        self.gets: list[dict] = []

    def _check(self, operation: str, key: str, call: dict) -> None:
        """Validates and evaluates call's condition as DynamoDB would, against the item at key."""
        if self.before_write:
            self.before_write(operation, key)
        names, values = call.get("ExpressionAttributeNames"), call.get("ExpressionAttributeValues")
        if names == {} or values == {}:
            raise _error("ValidationException", operation)
        condition = call.get("ConditionExpression")
        if condition is None:
            return
        used = {t.strip() for t in TOKEN.findall(f"{condition} {call.get('UpdateExpression', '')}")}
        if any(k not in used for k in (*(names or {}), *(values or {}))):
            raise _error("ValidationException", operation)
        item = self.items.get(key)
        if not _Condition(condition, names or {}, values or {}, item).evaluate():
            old = item if call.get("ReturnValuesOnConditionCheckFailure") == "ALL_OLD" else None
            raise _error("ConditionalCheckFailedException", operation, old)

    def _write(self, operation: str, key: str, call: dict, apply: Callable[[], dict | None]) -> dict | None:
        self._check(operation, key, call)
        result = apply()
        if self.lose_response_of == operation:
            self.lose_response_of = None
            # botocore's retry of the same call, against the item the first attempt wrote.
            self._check(operation, key, call)
            result = apply()
        return result

    def get_item(self, **call) -> dict:  # noqa: ANN003
        self.gets.append(call)
        item = self.items.get(call["Key"]["pk"]["S"])
        return {"Item": item} if item else {}

    def put_item(self, **call) -> None:  # noqa: ANN003
        if self.put_error:
            raise self.put_error
        key = call["Item"]["pk"]["S"]
        self._write("PutItem", key, call, lambda: self.items.__setitem__(key, call["Item"]))

    def update_item(self, **call) -> None:  # noqa: ANN003
        key = call["Key"]["pk"]["S"]
        ((target, value),) = re.findall(r"SET (#?\w+) = (:\w+)", call["UpdateExpression"])
        name = call.get("ExpressionAttributeNames", {}).get(target, target)

        def _apply() -> None:
            self.items.setdefault(key, dict(call["Key"]))[name] = call["ExpressionAttributeValues"][value]

        self._write("UpdateItem", key, call, _apply)

    def delete_item(self, **call) -> dict:  # noqa: ANN003
        key = call["Key"]["pk"]["S"]

        def _apply() -> dict:
            item = self.items.pop(key, None)
            return {"Attributes": item} if call.get("ReturnValues") == "ALL_OLD" and item else {}

        return self._write("DeleteItem", key, call, _apply)
