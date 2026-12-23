"""Event source mappings: a queue or a table's stream invokes a function when the test calls `sim.poll()`.

Written as stories (mockkit): Given / When / Then."""
import io
import json
import zipfile

import boto3
import pytest
from botocore.exceptions import ClientError
from dynamodb_simulator import Simulator as Tables
from mockkit.story import feature
from sqs_simulator import Simulator as Queues

from lambda_simulator import NotSimulated, Simulator
from lambda_simulator.patterns import BadPattern, check_pattern, matches

pytestmark = feature("Queues and streams invoke a function")

KW = {"region_name": "us-east-1", "aws_access_key_id": "t", "aws_secret_access_key": "t"}
QUEUE = "arn:aws:sqs:us-east-1:123456789012:jobs"
# fails when a message says "bad"; names the bad ones when asked to report them; otherwise returns what it got
WORKER = """import json
import os


def handler(event, context):
    ids = [r["messageId"] for r in event["Records"] if r["body"] == "bad"]
    if os.environ.get("ANSWER"):
        return json.loads(os.environ["ANSWER"])
    if os.environ.get("REPORT"):
        return {"batchItemFailures": [{"itemIdentifier": i} for i in ids]}
    if ids:
        raise ValueError("a bad message")
    return event
"""
CHANGES = """def handler(event, context):
    if any(r["dynamodb"]["Keys"]["id"]["S"] == "bad" for r in event["Records"]):
        raise ValueError("a bad item")
    return event
"""


class World:
    """A queue `jobs`, a table `users` with a stream, a function `work`, and the simulators that hold them."""

    def __init__(self, sim, queues, tables):
        self.sim, self.queues = sim, queues
        self.sqs, self.ddb, self.lam = (boto3.client(n, **KW) for n in ("sqs", "dynamodb", "lambda"))
        self.url = self.sqs.create_queue(QueueName="jobs")["QueueUrl"]
        self.stream = self.ddb.create_table(
            TableName="users", BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"})["TableDescription"]["LatestStreamArn"]

    def function(self, source=WORKER, **env):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("app.py", source)
        self.lam.create_function(FunctionName="work", Runtime="python3.12", Handler="app.handler", Code={"ZipFile": buf.getvalue()},
                                 Role="arn:aws:iam::123456789012:role/r", Environment={"Variables": env} if env else {})

    def map(self, source=QUEUE, **settings) -> str:
        return self.lam.create_event_source_mapping(FunctionName="work", EventSourceArn=source, **settings)["UUID"]

    def send(self, *bodies):
        for body in bodies:
            self.sqs.send_message(QueueUrl=self.url, MessageBody=body)

    def waiting(self) -> tuple:
        """(messages that can be received, messages that are hidden)"""
        a = self.sqs.get_queue_attributes(QueueUrl=self.url, AttributeNames=["All"])["Attributes"]
        return int(a["ApproximateNumberOfMessages"]), int(a["ApproximateNumberOfMessagesNotVisible"])

    def put(self, *ids):
        for i in ids:
            self.ddb.put_item(TableName="users", Item={"id": {"S": i}, "photo": {"B": b"abc"}})

    def got(self) -> list:
        """The records of each invocation that returned its event."""
        return [json.loads(i["payload"])["Records"] for i in self.sim.engine.invocations if not i["error"]]


@pytest.fixture()
def world():
    with Queues() as queues, Tables() as tables, Simulator(sqs=queues, dynamodb=tables) as sim:
        yield World(sim, queues, tables)


# ------------------------------------------------------------------------------------------------------ queues
def test_a_message_invokes_the_function(story, world):
    """The function gets the message in Lambda's event format, and the message leaves the queue."""
    story.given("a queue with a message, and a function mapped to it")
    world.function()
    world.map()
    world.sqs.send_message(QueueUrl=world.url, MessageBody="hello", MessageAttributes={
        "kind": {"DataType": "String", "StringValue": "greeting"}, "raw": {"DataType": "Binary", "BinaryValue": b"abc"}})
    with story.when("the test calls sim.poll()") as poll:
        poll.value = world.sim.poll()
    with story.then("one batch with one record was delivered"):
        assert [(b["FunctionName"], b["Records"], b["Failed"]) for b in poll.value] == [("work", 1, [])]
    with story.then("the record has the fields of a real one"):
        ((record,),) = world.got()
        assert (record["body"], record["eventSource"], record["eventSourceARN"], record["awsRegion"]) == \
            ("hello", "aws:sqs", QUEUE, "us-east-1")
        assert record["attributes"]["ApproximateReceiveCount"] == "1"
        assert record["messageAttributes"]["kind"] == {"stringValue": "greeting", "stringListValues": [],
                                                       "binaryListValues": [], "dataType": "String"}
        assert record["messageAttributes"]["raw"]["binaryValue"] == "YWJj"
    with story.then("the queue is empty, and another poll does nothing"):
        assert world.waiting() == (0, 0) and world.sim.poll() == []


def test_a_failed_message_comes_back_and_ends_in_the_dead_letter_queue(story, world):
    """Retries and the dead-letter queue can be tested without waiting: the queue's clock is moved."""
    story.given("a queue that gives a message two attempts before its dead-letter queue, and a function that fails")
    dead = world.sqs.create_queue(QueueName="dead")["QueueUrl"]
    world.sqs.set_queue_attributes(QueueUrl=world.url, Attributes={"RedrivePolicy": json.dumps(
        {"deadLetterTargetArn": QUEUE.replace("jobs", "dead"), "maxReceiveCount": 2})})
    world.function()
    world.map()
    world.send("bad")
    with story.when("the queue is polled"):
        (batch,) = world.sim.poll()
    with story.then("the batch failed and the message is hidden, so another poll finds nothing"):
        assert len(batch["Failed"]) == 1 and world.waiting() == (0, 1) and world.sim.poll() == []
    with story.when("its visibility timeout ends and it is polled again"):
        world.queues.clock.advance(31)
        assert len(world.sim.poll()) == 1
    with story.when("the timeout ends once more"):
        world.queues.clock.advance(31)
        assert world.sim.poll() == []
    with story.then("the message is in the dead-letter queue"):
        assert world.sqs.receive_message(QueueUrl=dead)["Messages"][0]["Body"] == "bad"


def test_only_the_reported_messages_stay(story, world):
    """With ReportBatchItemFailures one bad message does not bring back the good ones."""
    story.given("a function that reports which messages failed")
    world.function(REPORT="1")
    world.map(FunctionResponseTypes=["ReportBatchItemFailures"])
    world.send("good", "bad", "good")
    with story.when("a batch with one bad message is delivered"):
        (batch,) = world.sim.poll()
    with story.then("only that one is still in the queue"):
        assert (batch["Records"], len(batch["Failed"]), world.waiting()) == (3, 1, (0, 1))


@pytest.mark.parametrize("answer, left", [
    ("{}", 0), ("null", 0), ('{"batchItemFailures": []}', 0), ('{"batchItemFailures": null}', 0),
    ('{"batchItemFailures": [{"itemIdentifier": ""}]}', 2), ('{"batchItemFailures": [{"itemIdentifier": "unknown"}]}', 2),
    ('{"batchItemFailures": ["x"]}', 2), ('"text"', 2)])
def test_what_a_report_means(story, world, answer, left):
    """An answer that Lambda cannot read counts as a failure of the whole batch; an empty one as success."""
    story.given(f"a function that reports failures and answers {answer}")
    world.function(ANSWER=answer)
    world.map(FunctionResponseTypes=["ReportBatchItemFailures"])
    world.send("a", "b")
    with story.when("two messages are delivered"):
        world.sim.poll()
    with story.then(f"{left} messages stay"):
        assert world.waiting() == (0, left)


def test_batches(story, world):
    """A batch holds at most BatchSize messages; above 10 they are collected by several receives."""
    story.given("25 messages and a batch size of 10")
    world.function()
    mapping = world.map(BatchSize=10)
    world.send(*map(str, range(25)))
    with story.when("the queue is polled") as poll:
        poll.value = [b["Records"] for b in world.sim.poll()]
    with story.then("the function was invoked with 10, 10 and 5"):
        assert poll.value == [10, 10, 5]
    with story.when("the batch size is raised to 20, and 25 more messages are polled"):
        world.lam.update_event_source_mapping(UUID=mapping, BatchSize=20, MaximumBatchingWindowInSeconds=1)
        world.send(*map(str, range(25)))
        poll.value = [b["Records"] for b in world.sim.poll()]
    with story.then("the function was invoked with 20 and 5"):
        assert poll.value == [20, 5]


def test_a_filter_drops_what_it_does_not_match(story, world):
    """The function sees only the messages it asked for. The others are deleted, as Lambda does."""
    story.given("a mapping that filters on the body")
    world.function()
    mapping = world.map(FilterCriteria={"Filters": [{"Pattern": json.dumps({"body": {"kind": ["order"], "total": [{"numeric": [">", 100]}]}})}]})
    world.send('{"kind": "order", "total": 150}', '{"kind": "order", "total": 50}', "plain text")
    with story.when("the queue is polled"):
        world.sim.poll()
    with story.then("one message was delivered and none is left"):
        assert [json.loads(r["body"])["total"] for r in world.got()[0]] == [150] and world.waiting() == (0, 0)
    with story.when("the filter is removed"):
        world.lam.update_event_source_mapping(UUID=mapping, FilterCriteria={})
        world.send("plain text")
        world.sim.poll()
    with story.then("every message is delivered"):
        assert world.got()[-1][0]["body"] == "plain text"


def test_a_mapping_can_be_switched_off(story, world):
    """While a mapping is disabled its messages wait."""
    story.given("a disabled mapping and a message")
    world.function()
    mapping = world.map(Enabled=False)
    world.send("a")
    with story.then("nothing is delivered"):
        assert world.sim.poll() == [] and world.lam.get_event_source_mapping(UUID=mapping)["State"] == "Disabled"
    with story.when("it is enabled"):
        state = world.lam.update_event_source_mapping(UUID=mapping, Enabled=True)["State"]
    with story.then("the message is delivered"):
        assert state == "Enabling" and len(world.sim.poll()) == 1
    with story.when("the mapping is deleted and a message sent"):
        world.lam.delete_event_source_mapping(UUID=mapping)
        world.send("b")
    with story.then("nothing is delivered"):
        assert world.sim.poll() == []


def test_a_throttled_function_leaves_the_messages(story, world):
    """Reserved concurrency 0 stops the processing without losing messages."""
    story.given("a function with reserved concurrency 0")
    world.function()
    world.map()
    world.lam.put_function_concurrency(FunctionName="work", ReservedConcurrentExecutions=0)
    world.send("a")
    with story.when("the queue is polled"):
        world.sim.poll()
    with story.then("the message is still there"):
        assert world.waiting() == (0, 1)


# ------------------------------------------------------------------------------------------------------ streams
def test_a_change_in_a_table_invokes_the_function(story, world):
    """The function gets the change with the item before and after, in Lambda's event format."""
    story.given("a table that has an item, and a function mapped to its stream from now on")
    world.put("old")
    world.function(CHANGES)
    world.map(world.stream, StartingPosition="LATEST")
    with story.when("an item is added and removed, and the stream polled"):
        world.put("new")
        world.ddb.delete_item(TableName="users", Key={"id": {"S": "new"}})
        world.sim.poll()
    with story.then("one batch tells both changes, in order, and nothing about the earlier item"):
        ((added, removed),) = world.got()
        assert [r["eventName"] for r in (added, removed)] == ["INSERT", "REMOVE"]
        assert added["dynamodb"]["NewImage"] == {"id": {"S": "new"}, "photo": {"B": "YWJj"}}
        assert (added["eventSource"], added["eventSourceARN"]) == ("aws:dynamodb", world.stream)
        assert isinstance(added["dynamodb"]["ApproximateCreationDateTime"], (int, float))
    with story.then("the same changes are not delivered again"):
        assert world.sim.poll() == []


def test_the_whole_stream_from_its_start(story, world):
    """TRIM_HORIZON also delivers what was written before the mapping; batches keep the order."""
    story.given("a table with three items, and a mapping from the start of its stream with batches of two")
    world.put("a", "b", "c")
    world.function(CHANGES)
    world.map(world.stream, StartingPosition="TRIM_HORIZON", BatchSize=2)
    with story.when("the stream is polled"):
        world.sim.poll()
    with story.then("the function was invoked with two changes, then one"):
        assert [[r["dynamodb"]["Keys"]["id"]["S"] for r in batch] for batch in world.got()] == [["a", "b"], ["c"]]


def test_a_failed_batch_holds_the_stream(story, world):
    """A stream keeps its order: what follows a failed batch waits until it succeeds or its retries are used up."""
    story.given("a function that fails for one item, with one retry")
    world.function(CHANGES)
    world.map(world.stream, StartingPosition="LATEST", BatchSize=1, MaximumRetryAttempts=1)
    world.put("bad", "good")
    with story.when("the stream is polled"):
        first = world.sim.poll()
    with story.then("the bad change failed and the good one waits"):
        assert [len(b["Failed"]) for b in first] == [1] and world.got() == []
    with story.when("it is polled again"):
        second = world.sim.poll()
    with story.then("the bad change failed for the last time, and the good one was delivered"):
        assert [len(b["Failed"]) for b in second] == [1, 0] and len(world.got()) == 1


def test_a_reported_change_restarts_the_batch_from_there(story, world):
    """With ReportBatchItemFailures the changes before the first failure are not delivered again."""
    story.given("a function that reports the change of one item as failed")
    world.function("""def handler(event, context):
    return {"batchItemFailures": [{"itemIdentifier": r["dynamodb"]["SequenceNumber"]} for r in event["Records"]
                                  if r["dynamodb"]["Keys"]["id"]["S"] == "bad"]}
""")
    world.map(world.stream, StartingPosition="LATEST", FunctionResponseTypes=["ReportBatchItemFailures"])
    world.put("a", "bad", "c")
    with story.when("the stream is polled twice"):
        sizes = [b["Records"] for _ in range(2) for b in world.sim.poll()]
    with story.then("the second batch starts with the failed change"):
        assert sizes == [3, 2]


# ------------------------------------------------------------------------------------------------------ mistakes
@pytest.mark.parametrize("settings, message", [
    ({"EventSourceArn": QUEUE + "-2"}, "NonExistentQueue"),
    ({"BatchSize": 11}, "batch window in seconds must be greater than 0"),
    ({"EventSourceArn": QUEUE + ".fifo", "BatchSize": 11}, "FIFO"),
    ({"FunctionResponseTypes": ["All"]}, "ReportBatchItemFailures"),
    ({"MaximumRetryAttempts": 1}, "MaximumRetryAttempts"),
    ({"FilterCriteria": {"Filters": [{"Pattern": "{}"}] * 6}}, "maximum of 5 filters"),
    ({"FilterCriteria": {"Filters": [{"Pattern": "kind=order"}]}}, "Invalid filter pattern"),
    ({"EventSourceArn": "stream", "StartingPosition": "AT_TIMESTAMP"}, "starting position"),
    ({"EventSourceArn": "stream-2", "StartingPosition": "LATEST"}, "Stream not found"),
], ids=["no-queue", "no-window", "fifo", "response-type", "retries-of-a-queue", "many-filters", "bad-filter", "position", "no-stream"])
def test_a_mapping_lambda_refuses(story, world, settings, message):
    """A mistake shows when the mapping is created, not as messages that never arrive."""
    story.given("a function and a queue")
    world.function()
    arn = {"stream": world.stream, "stream-2": world.stream + "9"}.get(settings.get("EventSourceArn"), settings.get("EventSourceArn", QUEUE))
    with story.when("the mapping is created") as creation:
        world.map(arn, **{k: v for k, v in settings.items() if k != "EventSourceArn"})
    with story.then("it is refused"):
        assert creation.raised(ClientError, match=message)


def test_a_queue_must_hide_a_message_as_long_as_the_function_runs(story, world):
    """Otherwise a second worker would get a message the first is still working on."""
    story.given("a function that may run for 60 seconds, and a queue that hides messages for 30")
    world.function()
    world.lam.update_function_configuration(FunctionName="work", Timeout=60)
    with story.when("the queue is mapped to it") as creation:
        world.map()
    with story.then("it is refused"):
        assert creation.raised(ClientError, match="Queue visibility timeout: 30 seconds is less than Function timeout: 60 seconds")


def test_the_same_mapping_twice(story, world):
    """A queue is mapped to a function once."""
    story.given("a mapping")
    world.function()
    world.map()
    with story.when("it is created again") as creation:
        world.map()
    with story.then("it is a conflict"):
        assert creation.raised(ClientError, match="ResourceConflictException")


def test_a_source_that_is_not_simulated(story, world):
    """Kinesis and Kafka are named as what is missing."""
    story.given("a function")
    world.function()
    with story.when("a Kinesis stream is mapped to it") as creation:
        world.map("arn:aws:kinesis:us-east-1:123456789012:stream/s", StartingPosition="LATEST")
    with story.then("NotSimulated is raised"):
        assert creation.raised(NotSimulated)


def test_poll_without_a_queue_simulator(story):
    """poll() cannot guess where the queues are."""
    with Simulator() as sim:
        story.given("a simulator made without sqs=, with a mapping")
        lam = boto3.client("lambda", **KW)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("app.py", WORKER)
        lam.create_function(FunctionName="work", Runtime="python3.12", Handler="app.handler", Code={"ZipFile": buf.getvalue()},
                            Role="arn:aws:iam::123456789012:role/r")
        lam.create_event_source_mapping(FunctionName="work", EventSourceArn=QUEUE)
        with story.when("the test calls poll()") as poll:
            sim.poll()
        with story.then("the error says what to pass"):
            assert poll.raised(NotSimulated, match=r"Simulator\(sqs=")
        with story.when("the simulator is reset"):
            sim.reset()
        with story.then("there is nothing to poll"):
            assert sim.poll() == []


# ------------------------------------------------------------------------------------------------------ patterns
@pytest.mark.parametrize("pattern, yes, no", [
    ({"a": ["x", "y"]}, {"a": "y"}, {"a": "z"}),
    ({"a": [None]}, {"a": None}, {"a": ""}),
    ({"a": [1]}, {"a": 1.0}, {"a": "1"}),
    ({"a": [True]}, {"a": True}, {"a": 1}),
    ({"a": [{"prefix": "x"}]}, {"a": "xy"}, {"a": 5}),
    ({"a": [{"suffix": "y"}]}, {"a": "xy"}, {"a": "yx"}),
    ({"a": [{"equals-ignore-case": "X"}]}, {"a": "x"}, {"a": "y"}),
    ({"a": [{"anything-but": ["x"]}]}, {"a": "y"}, {"a": "x"}),
    ({"a": [{"numeric": [">", 1, "<=", 5]}]}, {"a": 5}, {"a": 1}),
    ({"a": [{"exists": False}]}, {}, {"a": 1}),
    ({"a": {"b": ["x"]}}, {"a": {"b": ["w", "x"]}}, {"a": "x"}),
    ({"$or": [{"a": ["x"]}, {"b": ["x"]}]}, {"b": "x"}, {"c": "x"}),
    ({"body": ["text"]}, {"body": "text"}, {"body": '{"a": 1}'}),
], ids=lambda x: next(iter(x)) if isinstance(x, dict) and x else "none")
def test_filter_rules(story, pattern, yes, no):
    """Each rule of a filter pattern, with a record that matches it and one that does not."""
    story.given(f"the pattern {json.dumps(pattern)}")
    check_pattern(json.dumps(pattern))
    with story.then(f"{yes} matches"):
        assert matches(pattern, yes)
    with story.then(f"{no} does not"):
        assert not matches(pattern, no)


@pytest.mark.parametrize("text", [
    None, "[]", '{"a": "x"}', '{"a": []}', '{"a": [["x"]]}', '{"a": [{"wildcard": "*"}]}', '{"a": [{"numeric": [">"]}]}',
    '{"a": [{"exists": 1}]}', '{"a": [{"prefix": 1}]}', '{"$or": [{"a": ["x"]}]}'])
def test_patterns_that_are_refused(story, text):
    """A rule this simulator cannot match is refused, not skipped."""
    story.given(f"the pattern {text}")
    with story.when("it is checked") as check:
        check_pattern(text)
    with story.then("it is refused"):
        assert check.raised(BadPattern)
