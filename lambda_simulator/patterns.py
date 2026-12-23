"""The filter patterns of event source mappings: https://docs.aws.amazon.com/lambda/latest/dg/invocation-eventfiltering.html"""
from __future__ import annotations

import json

RULES = ("prefix", "suffix", "anything-but", "numeric", "exists", "equals-ignore-case")
COMPARE = {"=": lambda a, b: a == b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
           ">=": lambda a, b: a >= b}


class BadPattern(ValueError):
    pass


def check_pattern(text):
    """Raise BadPattern unless the text is a pattern this simulator can match."""
    try:
        pattern = json.loads(text or "")
    except ValueError:
        raise BadPattern("It is not JSON.") from None
    if not isinstance(pattern, dict):
        raise BadPattern("It is not a JSON object.")
    _check(pattern)


def _check(pattern: dict):
    for key, want in pattern.items():
        if key == "$or":
            if not isinstance(want, list) or len(want) < 2 or not all(isinstance(w, dict) for w in want):
                raise BadPattern("$or needs a list of at least two patterns.")
            for w in want:
                _check(w)
        elif isinstance(want, dict):
            _check(want)
        elif not isinstance(want, list) or not want:
            raise BadPattern(f"The value of {key} must be an object or a list that is not empty.")
        else:
            for rule in want:
                _check_rule(rule)


def _check_rule(rule):
    if isinstance(rule, list):
        raise BadPattern("A list of values holds no list.")
    if not isinstance(rule, dict):
        return
    if len(rule) != 1 or next(iter(rule)) not in RULES:
        raise BadPattern(f"Unknown match type {', '.join(rule)}.")
    (name, value), = rule.items()
    if name == "numeric":
        pairs = list(zip(value[::2], value[1::2])) if isinstance(value, list) and value and len(value) % 2 == 0 else []
        if not pairs or any(o not in COMPARE or not _number(v) for o, v in pairs):
            raise BadPattern("numeric needs operators and numbers.")
    if name == "exists" and not isinstance(value, bool):
        raise BadPattern("exists is true or false.")
    if name in ("prefix", "suffix", "equals-ignore-case") and not isinstance(value, str):
        raise BadPattern(f"{name} needs a text.")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def matches(pattern: dict, record: dict) -> bool:
    """Whether a record matches. The body of an SQS message is compared as JSON when it is a JSON object."""
    if "body" in pattern and isinstance(record.get("body"), str):
        try:
            body = json.loads(record["body"])
        except ValueError:
            body = None
        if isinstance(pattern["body"], dict):
            if not isinstance(body, dict):
                return False                            # a pattern for JSON never matches plain text, nor the reverse
            record = {**record, "body": body}
        elif isinstance(body, dict):
            return False
    return _match(pattern, record)


def _match(pattern: dict, value) -> bool:
    if not isinstance(value, dict):
        value = {}
    for key, want in pattern.items():
        if key == "$or":
            if not any(_match(w, value) for w in want):
                return False
        elif isinstance(want, dict):
            if not _match(want, value.get(key)):
                return False
        elif not any(_rule(rule, key in value, value.get(key)) for rule in want):
            return False
    return True


def _rule(rule, present: bool, value) -> bool:
    if isinstance(rule, dict) and "exists" in rule:
        return present == rule["exists"]
    if not present:
        return False
    if isinstance(value, list):                          # a list matches when one of its members does
        return any(_rule(rule, True, v) for v in value)
    if not isinstance(rule, dict):
        return type(rule) is type(value) and rule == value or (_number(rule) and _number(value) and rule == value)
    (name, want), = rule.items()
    if name == "numeric":
        return _number(value) and all(COMPARE[o](value, v) for o, v in zip(want[::2], want[1::2]))
    if name == "anything-but":
        return not any(_rule(w, True, value) for w in (want if isinstance(want, list) else [want]))
    if not isinstance(value, str):
        return False
    if name == "equals-ignore-case":
        return value.lower() == want.lower()
    return value.startswith(want) if name == "prefix" else value.endswith(want)
