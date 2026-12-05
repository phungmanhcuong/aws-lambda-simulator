"""The check Lambda makes on an Invoke payload before anything else: is its first JSON value well formed.

Lambda parses with Jackson and reports Jackson's messages, so the same messages are produced here for what was
recorded: the offending character, the non-standard tokens, the column. Only the first value is read: text after it
is the runtime's problem (Runtime.UnmarshalError), as on real Lambda.
"""
from __future__ import annotations

from typing import Optional

SOURCE = "[Source: REDACTED (`StreamReadFeature.INCLUDE_SOURCE_IN_LOCATION` disabled); line: {line}, column: {column}]"
EXPECTED = "(JSON String, Number, Array, Object or token 'null', 'true' or 'false')"
WORD = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$"


class Bad(Exception):
    def __init__(self, message: str, at: Optional[int] = None):
        super().__init__(message)
        self.message, self.at = message, at


def shown(ch: str) -> str:
    return f"('{ch}' (code {ord(ch)}))" if ord(ch) >= 32 else f"((CTRL-CHAR, code {ord(ch)}))"


def check(raw: bytes) -> Optional[str]:
    """None when Lambda accepts the payload, else the text after "Could not parse payload into json: "."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        return f"Invalid UTF-8 middle byte 0x{raw[e.start]:x}"
    if text.startswith("﻿"):
        text = " " + text[1:]                      # a byte order mark is skipped; columns count from after it
    try:
        at = skip(text, 0)
        if at >= len(text):
            return "No payload content found"
        value(text, at)
    except Bad as e:
        if e.at is None:
            return e.message
        before = text[:e.at]
        line = before.count("\n") + 1
        column = e.at - (before.rfind("\n") + 1) + 1
        return e.message + "\n at " + SOURCE.format(line=line, column=column)
    return None


def skip(text: str, at: int) -> int:
    while at < len(text) and text[at] in " \t\r\n":
        at += 1
    return at


def end_of_input(text: str, what: str, start: int):
    before = text[:start]
    where = SOURCE.format(line=before.count("\n") + 1, column=start - (before.rfind("\n") + 1) + 1)
    raise Bad(f"Unexpected end-of-input: expected close marker for {what} (start marker at {where})", len(text))


def value(text: str, at: int) -> int:
    ch = text[at]
    if ch == "{":
        start, at = at, skip(text, at + 1)
        if at < len(text) and text[at] == "}":
            return at + 1
        while True:
            if at >= len(text):
                end_of_input(text, "Object", start)
            if text[at] != '"':
                raise Bad(f"Unexpected character {shown(text[at])}: was expecting double-quote to start field name", at)
            at = skip(text, string(text, at))
            if at >= len(text):
                end_of_input(text, "Object", start)
            if text[at] != ":":
                raise Bad(f"Unexpected character {shown(text[at])}: was expecting a colon to separate field name and value", at)
            at = skip(text, at + 1)
            if at >= len(text):
                end_of_input(text, "Object", start)
            at = skip(text, value(text, at))
            if at >= len(text):
                end_of_input(text, "Object", start)
            if text[at] == "}":
                return at + 1
            if text[at] != ",":
                raise Bad(f"Unexpected character {shown(text[at])}: was expecting comma to separate Object entries", at)
            at = skip(text, at + 1)
    if ch == "[":
        start, at = at, skip(text, at + 1)
        if at < len(text) and text[at] == "]":
            return at + 1
        while True:
            if at >= len(text):
                end_of_input(text, "Array", start)
            if text[at] == "]":
                raise Bad(f"Unexpected character {shown(']')}: expected a value", at)
            at = skip(text, value(text, at))
            if at >= len(text):
                end_of_input(text, "Array", start)
            if text[at] == "]":
                return at + 1
            if text[at] != ",":
                raise Bad(f"Unexpected character {shown(text[at])}: was expecting comma to separate Array entries", at)
            at = skip(text, at + 1)
    if ch == '"':
        return string(text, at)
    if ch == "-" or ch.isdigit():
        return number(text, at)
    if ch == "/":
        raise Bad(f"Unexpected character {shown(ch)}: maybe a (non-standard) comment? (not recognized as one since Feature "
                  "'ALLOW_COMMENTS' not enabled for parser)", at)
    if ch.isalpha() or ch in "_$":
        end = at
        while end < len(text) and text[end] in WORD:
            end += 1
        word = text[at:end]
        if word in ("true", "false", "null"):
            return end
        if word in ("NaN", "Infinity"):
            raise Bad(f"Non-standard token '{word}': enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow", end)
        raise Bad(f"Unrecognized token '{word}': was expecting {EXPECTED}", at)
    raise Bad(f"Unexpected character {shown(ch)}: expected a valid value {EXPECTED}", at)


def string(text: str, at: int) -> int:
    at += 1
    while at < len(text):
        ch = text[at]
        if ch == '"':
            return at + 1
        if ch == "\\":
            at += 1
            if at >= len(text):
                break
            if text[at] == "u":
                digits = text[at + 1:at + 5]
                if len(digits) < 4 or any(d not in "0123456789abcdefABCDEF" for d in digits):
                    bad = next((n for n, d in enumerate(digits) if d not in "0123456789abcdefABCDEF"), len(digits))
                    if at + 1 + bad >= len(text):
                        break
                    raise Bad(f"Unexpected character {shown(text[at + 1 + bad])}: expected a hex-digit for character escape "
                              "sequence", at + 1 + bad)
                at += 4
            elif text[at] not in '"\\/bfnrt':
                raise Bad(f"Unrecognized character escape {shown(text[at])[1:-1]}", at)
        elif ord(ch) < 32:
            raise Bad(f"Illegal unquoted character {shown(ch)}: has to be escaped using backslash to be included in string "
                      "value", at)
        at += 1
    raise Bad("Unexpected end-of-input: was expecting closing quote for a string value", len(text))


def number(text: str, at: int) -> int:
    start = at
    if text[at] == "-":
        at += 1
        if text.startswith("Infinity", at):
            raise Bad("Non-standard token '-Infinity': enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow", at + 8)
        if at >= len(text) or not text[at].isdigit():
            if at >= len(text):
                raise Bad("Unexpected end-of-input: No digit following minus sign", at)
            raise Bad(f"Unexpected character {shown(text[at])}: expected digit (0-9) to follow minus sign, for valid "
                      "numeric value", at)
    if text[at] == "0" and at + 1 < len(text) and text[at + 1].isdigit():
        raise Bad("Invalid numeric value: Leading zeroes not allowed", at + 1)
    while at < len(text) and text[at].isdigit():
        at += 1
    if at < len(text) and text[at] == ".":
        at += 1
        if at >= len(text) or not text[at].isdigit():
            if at >= len(text):
                raise Bad("Unexpected end-of-input: Decimal point not followed by a digit", at)
            raise Bad(f"Unexpected character {shown(text[at])}: Decimal point not followed by a digit", at)
        while at < len(text) and text[at].isdigit():
            at += 1
    if at < len(text) and text[at] in "eE":
        at += 1
        if at < len(text) and text[at] in "+-":
            at += 1
        if at >= len(text) or not text[at].isdigit():
            if at >= len(text):
                raise Bad("Unexpected end-of-input: Exponent indicator not followed by a digit", at)
            raise Bad(f"Unexpected character {shown(text[at])}: Exponent indicator not followed by a digit", at)
        while at < len(text) and text[at].isdigit():
            at += 1
    del start
    return at
