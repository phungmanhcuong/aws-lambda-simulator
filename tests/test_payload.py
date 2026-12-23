"""The payload check alone: every message it can give, with the line and column it reports.

Written as stories (mockkit): Given / When / Then."""
import pytest
from mockkit.story import feature

from lambda_simulator import payload

pytestmark = feature("The payload of Invoke")

VALUE = "(JSON String, Number, Array, Object or token 'null', 'true' or 'false')"
NON_NUMERIC = "enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow"


def at(line: int, column: int) -> str:
    return "\n at " + payload.SOURCE.format(line=line, column=column)


def unclosed(what: str, column: int) -> str:
    start = payload.SOURCE.format(line=1, column=1)
    return f"Unexpected end-of-input: expected close marker for {what} (start marker at {start})" + at(1, column)


@pytest.mark.parametrize("raw", [
    b"{}", b"[]", b"true", b"false", b"null", b"0", b"-1.5E+10", b'"text"', b'"\\u00e9\\n\\"\\/"',
    b'{"a":[1,2.5e-3,{"b":"x"}],"c":null}',
    b' \r\n\t{ "a" : [ 1 , 2 ] , "b" : { } } ',
    b'{"a":1} trailing',                       # only the first value is read: the rest is the runtime's problem
    b'\xef\xbb\xbf{"a":1}',                    # a byte order mark is skipped
])
def test_well_formed_payloads_are_accepted(story, raw):
    """What Lambda's JSON parser accepts reaches the function."""
    story.given(f"the payload {raw!r}")
    with story.when("it is checked") as check:
        check.value = payload.check(raw)
    with story.then("there is no complaint"):
        assert check.value is None


@pytest.mark.parametrize("raw,message", [
    (b"\xff", "Invalid UTF-8 middle byte 0xff"),
    (b'{"a":"\xc3("}', "Invalid UTF-8 middle byte 0xc3"),
    (b"", "No payload content found"),
    (b"  \n ", "No payload content found"),
])
def test_problems_reported_without_a_location(story, raw, message):
    """Bytes that are no UTF-8, and a payload without content, are named."""
    story.given(f"the payload {raw!r}")
    with story.when("it is checked") as check:
        check.value = payload.check(raw)
    with story.then(f"the answer is {message!r}"):
        assert check.value == message


@pytest.mark.parametrize("raw,message", [
    # tokens that are not JSON
    (b"// c", "Unexpected character ('/' (code 47)): maybe a (non-standard) comment? (not recognized as one since "
              "Feature 'ALLOW_COMMENTS' not enabled for parser)" + at(1, 1)),
    (b"NaN", f"Non-standard token 'NaN': {NON_NUMERIC}" + at(1, 4)),
    (b"Infinity", f"Non-standard token 'Infinity': {NON_NUMERIC}" + at(1, 9)),
    (b"-Infinity", f"Non-standard token '-Infinity': {NON_NUMERIC}" + at(1, 10)),
    (b"[NaN]", f"Non-standard token 'NaN': {NON_NUMERIC}" + at(1, 5)),
    (b"tru", f"Unrecognized token 'tru': was expecting {VALUE}" + at(1, 1)),
    (b"_x$", f"Unrecognized token '_x$': was expecting {VALUE}" + at(1, 1)),
    (b"@", f"Unexpected character ('@' (code 64)): expected a valid value {VALUE}" + at(1, 1)),
    (b"\x01", f"Unexpected character ((CTRL-CHAR, code 1)): expected a valid value {VALUE}" + at(1, 1)),
    # the column counts from after a byte order mark, and from the start of the line
    (b"\xef\xbb\xbfx", f"Unrecognized token 'x': was expecting {VALUE}" + at(1, 2)),
    (b'{\n "a": ?}', f"Unexpected character ('?' (code 63)): expected a valid value {VALUE}" + at(2, 7)),
    (b'[\n1,\n  {"k": "v"]', "Unexpected character (']' (code 93)): was expecting comma to separate Object entries"
                             + at(3, 12)),
    # numbers
    (b"01", "Invalid numeric value: Leading zeroes not allowed" + at(1, 2)),
    (b"-01", "Invalid numeric value: Leading zeroes not allowed" + at(1, 3)),
    (b"-", "Unexpected end-of-input: No digit following minus sign" + at(1, 2)),
    (b"-x", "Unexpected character ('x' (code 120)): expected digit (0-9) to follow minus sign, for valid numeric value"
            + at(1, 2)),
    (b"1.", "Unexpected end-of-input: Decimal point not followed by a digit" + at(1, 3)),
    (b"1.x", "Unexpected character ('x' (code 120)): Decimal point not followed by a digit" + at(1, 3)),
    (b"1e", "Unexpected end-of-input: Exponent indicator not followed by a digit" + at(1, 3)),
    (b"1e+", "Unexpected end-of-input: Exponent indicator not followed by a digit" + at(1, 4)),
    (b"1ex", "Unexpected character ('x' (code 120)): Exponent indicator not followed by a digit" + at(1, 3)),
    # strings
    (b'"\\u12G4"', "Unexpected character ('G' (code 71)): expected a hex-digit for character escape sequence"
                   + at(1, 6)),
    (b'"\\x"', "Unrecognized character escape 'x' (code 120)" + at(1, 3)),
    (b'"a\tb"', "Illegal unquoted character ((CTRL-CHAR, code 9)): has to be escaped using backslash to be included "
                "in string value" + at(1, 3)),
    (b'"abc', "Unexpected end-of-input: was expecting closing quote for a string value" + at(1, 5)),
    (b'"abc\\', "Unexpected end-of-input: was expecting closing quote for a string value" + at(1, 6)),
    (b'"\\u12', "Unexpected end-of-input: was expecting closing quote for a string value" + at(1, 6)),
    # objects
    (b"{", unclosed("Object", 2)),
    (b'{"a"', unclosed("Object", 5)),
    (b'{"a":', unclosed("Object", 6)),
    (b'{"a":1', unclosed("Object", 7)),
    (b'{"a":1,', unclosed("Object", 8)),
    (b"{a:1}", "Unexpected character ('a' (code 97)): was expecting double-quote to start field name" + at(1, 2)),
    (b'{"a" 1}', "Unexpected character ('1' (code 49)): was expecting a colon to separate field name and value"
                 + at(1, 6)),
    (b'{"a":1 "b":2}', "Unexpected character ('\"' (code 34)): was expecting comma to separate Object entries"
                       + at(1, 8)),
    # arrays
    (b"[", unclosed("Array", 2)),
    (b"[1", unclosed("Array", 3)),
    (b"[1,", unclosed("Array", 4)),
    (b"[1 2]", "Unexpected character ('2' (code 50)): was expecting comma to separate Array entries" + at(1, 4)),
    (b"[1,]", "Unexpected character (']' (code 93)): expected a value" + at(1, 4)),
])
def test_problems_reported_with_their_location(story, raw, message):
    """A payload that is no JSON is refused with the words, line and column of Lambda's parser."""
    story.given(f"the payload {raw!r}")
    with story.when("it is checked") as check:
        check.value = payload.check(raw)
    with story.then("the message says what is wrong, and where"):
        assert check.value == message


def test_a_nested_unclosed_value_names_its_own_start(story):
    """The message points at the innermost value that is open, not at the whole payload."""
    story.given("an object with an array that is not closed on its second line")
    with story.when("it is checked") as check:
        check.value = payload.check(b'{"a":\n  [1')
    with story.then("the array's start is named"):
        start = payload.SOURCE.format(line=2, column=3)
        assert check.value == f"Unexpected end-of-input: expected close marker for Array (start marker at {start})" + at(2, 5)
