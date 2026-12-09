"""What the engine and its operation mixins share: the account, the errors Lambda answers with and their builders."""
from __future__ import annotations

import json

ACCOUNT = "123456789012"
RETIRED = {"python2.7", "python3.6", "python3.7", "nodejs", "nodejs4.3", "nodejs6.10", "nodejs8.10", "nodejs10.x",
           "nodejs12.x", "nodejs14.x", "nodejs16.x", "ruby2.5", "ruby2.7", "dotnetcore2.1", "dotnetcore3.1", "go1.x",
           "java8", "provided"}
MISSING = "The resource you requested does not exist."


class LambdaError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, kind: str = "User"):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status, self.kind = code, message, status, kind


class NotSimulated(NotImplementedError):
    """The operation or option is outside what this simulator covers (see docs/limits.md)."""


def invalid(message: str) -> LambdaError:
    return LambdaError("InvalidParameterValueException", message)


def constraint(value, field: str, rule: str) -> LambdaError:
    return LambdaError("ValidationException", f"1 validation error detected: Value '{value}' at '{field}' failed to "
                                              f"satisfy constraint: {rule}")


def not_found(what: str) -> LambdaError:
    return LambdaError("ResourceNotFoundException", what, 404)


def policy_document(policy: dict) -> dict:
    """GetPolicy and GetLayerVersionPolicy: the statements as one compact policy document, with its revision."""
    document = {"Version": "2012-10-17", "Id": "default", "Statement": policy["Statement"]}
    return {"Policy": json.dumps(document, separators=(",", ":")), "RevisionId": policy["RevisionId"]}
