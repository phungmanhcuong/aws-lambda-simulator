"""boto3 inside a handler reaches the simulators of the test: `Simulator(handler_services=[...])`.

Written as stories (mockkit): Given / When / Then."""
import datetime
import decimal
import io
import json
import socket
import zipfile

import boto3
import pytest
from dynamodb_simulator import Simulator as Tables
from mockkit.story import feature
from s3_simulator import Simulator as Buckets

from lambda_simulator import NotSimulated, Simulator
from lambda_simulator.services import pack, unpack

pytestmark = feature("boto3 inside a handler")

KW = {"region_name": "us-east-1", "aws_access_key_id": "t", "aws_secret_access_key": "t"}


def function(lam, source, name="fn", **more):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("app.py", source)
    lam.create_function(FunctionName=name, Runtime="python3.12", Handler="app.handler", Code={"ZipFile": buf.getvalue()},
                        Role="arn:aws:iam::123456789012:role/r", **more)


def ask(lam, event=None, name="fn"):
    return json.loads(lam.invoke(FunctionName=name, Payload=json.dumps(event))["Payload"].read())


def test_a_handler_reads_and_writes(story):
    """The function under test can use its table and its bucket, and the test sees what it did."""
    with Tables() as tables, Buckets(), Simulator(handler_services=["dynamodb", "s3"]) as sim:
        lam, s3 = boto3.client("lambda", **KW), boto3.client("s3", **KW)
        story.given("a table, an object of 200,000 bytes, and a function that counts the object's bytes into the table")
        boto3.client("dynamodb", **KW).create_table(
            TableName="sizes", BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
        s3.create_bucket(Bucket="docs")
        s3.put_object(Bucket="docs", Key="a", Body=b"x" * 200_000)
        function(lam, """import boto3
table = boto3.resource("dynamodb").Table("sizes")
s3 = boto3.client("s3")


def handler(event, context):
    data = s3.get_object(Bucket="docs", Key=event)["Body"].read()
    table.put_item(Item={"id": event, "size": len(data)})
    s3.put_object(Bucket="docs", Key="copy", Body=data)
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket="docs", PaginationConfig={"PageSize": 1})
    return [str(table.get_item(Key={"id": event})["Item"]["size"]), [o["Key"] for page in pages for o in page["Contents"]]]
""")
        with story.when("the function is invoked") as call:
            call.value = ask(lam, "a")
        with story.then("it read back what it wrote; resources and paginators work"):
            assert call.value == ["200000", ["a", "copy"]]
        with story.then("the test finds the item and the copy"):
            assert tables.items("sizes") == [{"id": "a", "size": decimal.Decimal(200_000)}]
            assert s3.get_object(Bucket="docs", Key="copy")["Body"].read() == b"x" * 200_000
        with story.then("it still works after a reset"):
            sim.reset()
            function(lam, "import boto3\n\ndef handler(e, c):\n    return len(boto3.client('s3').list_buckets()['Buckets'])\n")
            assert ask(lam) == 1


def test_errors_are_the_ones_of_the_service(story):
    """The handler's own error handling is tested with the exceptions boto3 raises."""
    with Buckets(), Simulator(handler_services=["s3"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that catches NoSuchBucket")
        function(lam, """import boto3
s3 = boto3.client("s3")


def handler(event, context):
    try:
        s3.list_objects_v2(Bucket="missing")
    except s3.exceptions.NoSuchBucket as e:
        return [e.response["Error"]["Code"], e.response["ResponseMetadata"]["HTTPStatusCode"]]
""")
        with story.when("it lists a bucket that does not exist") as call:
            call.value = ask(lam)
        with story.then("it got the exception S3 gives"):
            assert call.value == ["NoSuchBucket", 404]


def test_nothing_reaches_aws(story, monkeypatch):
    """A simulator that was forgotten is an error of the test, even when the handler catches every exception."""
    connections = []
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: connections.append(address))
    with Simulator(handler_services=["sqs"]) as sim:
        lam = boto3.client("lambda", **KW)
        story.given("a function that calls SQS and ignores errors, and no SQS simulator")
        function(lam, """import boto3


def handler(event, context):
    try:
        return boto3.client("sqs").list_queues()
    except BaseException:
        return "ignored"
""")
        with story.when("it is invoked") as call:
            ask(lam)
        with story.then("the test gets an error that names the service"):
            assert call.raised(NotSimulated, match="sqs.ListQueues, and no simulator of sqs is running")
        with story.then("no connection was opened, and the simulator still works"):
            assert connections == [] and sim.engine.depth == 0
            function(lam, "def handler(event, context):\n    return event\n", name="other")
            assert ask(lam, 1, "other") == 1


def test_a_handler_invokes_another_function(story):
    """Functions can call each other."""
    with Simulator(handler_services=["lambda"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that invokes another one and adds to its answer")
        function(lam, "def handler(event, context):\n    return event * 2\n", name="double")
        function(lam, """import boto3
import json


def handler(event, context):
    answer = boto3.client("lambda").invoke(FunctionName="double", Payload=json.dumps(event))
    return json.loads(answer["Payload"].read()) + 1
""")
        with story.when("it is invoked with 20") as call:
            call.value = ask(lam, 20)
        with story.then("the answer is 41"):
            assert call.value == 41


SELF = """import boto3
import json


def handler(event, context):
    if event:
        boto3.client("lambda").invoke(FunctionName="fn", InvocationType="%s", Payload=json.dumps(event - %d))
    return event
"""


def test_a_function_that_invokes_itself_and_waits(story):
    """One environment runs one invocation: this would wait for itself forever."""
    with Simulator(handler_services=["lambda"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that invokes itself and waits for the answer")
        function(lam, SELF % ("RequestResponse", 1))
        with story.when("it is invoked") as call:
            ask(lam, 2)
        with story.then("NotSimulated is raised, at once"):
            assert call.raised(NotSimulated, match="invoked while it was running")


def test_a_function_that_goes_on_by_an_event(story):
    """A long job can hand its rest to a new invocation of the same function."""
    with Simulator(handler_services=["lambda"]) as sim:
        lam = boto3.client("lambda", **KW)
        story.given("a function that counts down, one Event invocation of itself per step")
        function(lam, SELF % ("Event", 1))
        with story.when("it is invoked with 3") as call:
            call.value = ask(lam, 3)
        with story.then("the later invocations ran after the first had answered"):
            assert call.value == 3
            assert [i["payload"] for i in sim.engine.invocations] == [b"3", b"2", b"1", b"0"]


def test_an_endless_chain_of_events(story):
    """A function that starts itself without end does not hang the test."""
    with Simulator(handler_services=["lambda"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that always starts itself again")
        function(lam, SELF % ("Event", 0))
        with story.when("it is invoked") as call:
            ask(lam, 1)
        with story.then("NotSimulated is raised after 100 steps"):
            assert call.raised(NotSimulated, match="more than 100 Event invocations")


def test_calls_from_threads_of_the_handler(story):
    """A handler may use a thread pool for its calls."""
    with Buckets(), Simulator(handler_services=["s3"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that writes 20 objects from 5 threads")
        boto3.client("s3", **KW).create_bucket(Bucket="docs")
        function(lam, """import boto3
from concurrent.futures import ThreadPoolExecutor
s3 = boto3.client("s3")


def handler(event, context):
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda n: s3.put_object(Bucket="docs", Key=f"{n:02}", Body=b"x"), range(20)))
    return len(s3.list_objects_v2(Bucket="docs")["Contents"])
""", Timeout=60)
        with story.when("it is invoked") as call:
            call.value = ask(lam)
        with story.then("all 20 are there"):
            assert call.value == 20


def test_many_calls_of_one_invocation(story, monkeypatch):
    """Many calls stay far from the function's timeout: only the first one to a service has to make a client."""
    made, client = [], boto3.session.Session.client
    with Buckets(), Simulator(handler_services=["s3"]):
        lam = boto3.client("lambda", **KW)
        story.given("a function that writes 20 objects")
        boto3.client("s3", **KW).create_bucket(Bucket="docs")
        function(lam, """import boto3
s3 = boto3.client("s3")


def handler(event, context):
    for n in range(20):
        s3.put_object(Bucket="docs", Key=str(n), Body=b"x")
    return len(s3.list_objects_v2(Bucket="docs")["Contents"])
""", Timeout=60)
        monkeypatch.setattr(boto3.session.Session, "client", lambda *a, **k: made.append(a[1]) or client(*a, **k))
        with story.when("it is invoked twice") as call:
            call.value = [ask(lam), ask(lam)]
        with story.then("all objects are there"):
            assert call.value == [20, 20]
        with story.then("each invocation made one client"):
            assert made == ["s3", "s3"]


@pytest.mark.parametrize("services", ["s3", ["s4"]], ids=["a-text", "unknown"])
def test_names_that_are_no_services(story, services):
    """A misspelled service would silently go to AWS; it is refused."""
    story.given("nothing")
    with story.when(f"a simulator is made with handler_services={services!r}") as made:
        Simulator(handler_services=services)
    with story.then("it is a ValueError"):
        assert made.raised(ValueError, match="handler_services")


def test_values_keep_their_types_on_the_way(story):
    """What boto3 gets and gives is the same on both sides of the process boundary."""
    story.given("a value of every type a boto3 call can hold")
    value = {"text": "é", "n": 1, "x": 1.5, "none": None, "yes": True, "raw": b"\x00\xff", "list": [1, {"a": b"b"}], "d": decimal.Decimal("1.10"),
             "set": {"a", "b"}, "when": datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc), "__lambda_simulator__": "map"}
    with story.when("it is sent as JSON and read back") as sent:
        sent.value = unpack(json.loads(json.dumps(pack(value))))
    with story.then("it is equal"):
        assert sent.value == value
    with story.then("a stream arrives as a stream"):
        assert unpack(pack(io.BytesIO(b"abc"))).read() == b"abc" and unpack(pack(io.StringIO("é"))).read() == "é".encode()
    with story.when("an object of another type is sent") as other:
        pack(object())
    with story.then("it is a TypeError"):
        assert other.raised(TypeError)
