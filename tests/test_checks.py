"""What a request may say, and what happens to an option that is not simulated.

Written as stories (mockkit): Given / When / Then."""
import io
import json
import threading
import zipfile

import boto3
import pytest
from botocore.exceptions import ClientError
from mockkit.story import feature

from lambda_simulator import NotSimulated, Simulator

pytestmark = feature("Nothing is ignored silently")

ROLE = "arn:aws:iam::123456789012:role/lambda-basic"
QUEUE = "arn:aws:sqs:ap-southeast-1:123456789012:jobs"


def zipped(source: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("app.py", source)
    return buf.getvalue()


def create(lam, name="fn", source="def handler(event, context):\n    return event\n", **more):
    return lam.create_function(FunctionName=name, Runtime="python3.12", Role=ROLE, Handler="app.handler",
                               Code={"ZipFile": zipped(source)}, **more)


@pytest.mark.parametrize("call, params", [
    ("update_function_configuration", {"DeadLetterConfig": {"TargetArn": QUEUE}}),
    ("update_function_configuration", {"KMSKeyArn": "arn:aws:kms:ap-southeast-1:123456789012:key/1"}),
    ("update_function_configuration", {"SnapStart": {"ApplyOn": "PublishedVersions"}}),
    ("update_function_configuration", {"VpcConfig": {"SubnetIds": ["subnet-1"]}}),
    ("invoke", {"TenantId": "t"}),
    ("create_event_source_mapping", {"EventSourceArn": QUEUE, "ScalingConfig": {"MaximumConcurrency": 2}}),
    ("create_event_source_mapping", {"EventSourceArn": QUEUE, "DestinationConfig": {"OnFailure": {"Destination": QUEUE}}}),
], ids=lambda x: x if isinstance(x, str) else "-".join(x))
def test_an_option_that_is_not_simulated(story, lam, call, params):
    """An option without an effect here stops the test, so nobody relies on it by mistake."""
    story.given("a function")
    create(lam)
    with story.when(f"{call} is called with {', '.join(params)}") as answer:
        getattr(lam, call)(FunctionName="fn", **params)
    with story.then("NotSimulated is raised"):
        assert answer.raised(NotSimulated)


def test_an_empty_option_asks_for_nothing(story, lam):
    """Frameworks send empty structures; they do not change the function."""
    story.given("a function")
    create(lam)
    with story.when("it is updated without subnets, without a dead-letter target and with SnapStart off") as update:
        lam.update_function_configuration(FunctionName="fn", VpcConfig={"SubnetIds": [], "SecurityGroupIds": []},
                                          DeadLetterConfig={"TargetArn": ""}, SnapStart={"ApplyOn": "None"}, Timeout=9)
    with story.then("the update is made"):
        assert not update.raised(NotSimulated)
        assert lam.get_function_configuration(FunctionName="fn")["Timeout"] == 9


@pytest.mark.parametrize("call, params, field", [
    ("invoke", {"InvocationType": "Later"}, "invocationType"),
    ("invoke", {"LogType": "Head"}, "logType"),
    ("update_function_configuration", {"LoggingConfig": {"LogFormat": "XML"}}, "loggingConfig.logFormat"),
    ("update_function_configuration", {"TracingConfig": {"Mode": "On"}}, "tracingConfig.mode"),
    ("update_function_code", {"ZipFile": zipped("x = 1"), "Architectures": ["i386"]}, "architectures"),
], ids=lambda x: x if isinstance(x, str) else None)
def test_a_value_lambda_does_not_know(story, lam, call, params, field):
    """A misspelled value is refused, as Lambda refuses it."""
    story.given("a function")
    create(lam)
    with story.when(f"{call} is called with an unknown value for {field}") as answer:
        getattr(lam, call)(FunctionName="fn", **params)
    with story.then("it is a ValidationException that names the field"):
        assert answer.raised(ClientError, match=rf"ValidationException.*at '{field}' failed")


@pytest.mark.parametrize("call, params, field", [
    ("get_function", {"FunctionName": "arn:aws:s3:::bucket"}, "functionName"),
    ("invoke", {"FunctionName": QUEUE}, "functionName"),
    ("list_layer_versions", {"LayerName": "arn:aws:lambda:x"}, "layerName"),
], ids=["of-a-bucket", "of-a-queue", "layer-name"])
def test_an_arn_of_something_else(story, lam, call, params, field):
    """An ARN that names no function or layer is the caller's mistake, not an error of the simulator."""
    story.given("no functions")
    with story.when(f"{call} is called with {list(params.values())[0]}") as answer:
        getattr(lam, call)(**params)
    with story.then("it is a ValidationException"):
        assert answer.raised(ClientError, match=f"ValidationException.*at '{field}' failed")


def test_a_weighted_alias_shares_its_invocations(story):
    """A canary release can be tested: a share of the calls runs the new version, the same calls on every run."""
    def run(sim) -> list:
        lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="t", aws_secret_access_key="t")
        create(lam, Publish=True)
        lam.update_function_configuration(FunctionName="fn", Description="new")
        lam.publish_version(FunctionName="fn")
        lam.create_alias(FunctionName="fn", Name="live", FunctionVersion="1",
                         RoutingConfig={"AdditionalVersionWeights": {"2": 0.25}})
        return [lam.invoke(FunctionName="fn:live")["ExecutedVersion"] for _ in range(40)]

    story.given("an alias on version 1 that sends a quarter of its invocations to version 2, and a seed")
    with Simulator(seed=7) as sim:
        with story.when("it is invoked 40 times, and again after a reset"):
            first = run(sim)
            sim.reset()
            again = run(sim)
    with story.then("some invocations ran version 2, most ran version 1"):
        assert set(first) == {"1", "2"} and 2 <= first.count("2") <= 20
    with story.then("the second run made the same choices"):
        assert again == first


def test_log_levels_of_the_json_format(story, lam):
    """The configuration shows the levels that apply, also when none was given."""
    story.given("a function with the JSON log format and one level")
    with story.when("it is created") as created:
        created.value = create(lam, LoggingConfig={"LogFormat": "JSON", "SystemLogLevel": "WARN"})["LoggingConfig"]
    with story.then("the level that was not given is INFO"):
        assert (created.value["ApplicationLogLevel"], created.value["SystemLogLevel"]) == ("INFO", "WARN")


def test_functions_are_listed_in_pages_and_with_their_versions(story, lam):
    """A paginator sees every function."""
    story.given("three functions, one with a published version")
    create(lam, "a", Publish=True)
    create(lam, "b")
    create(lam, "c")
    with story.when("they are listed two at a time"):
        pages = [[f["FunctionName"] for f in page["Functions"]]
                 for page in lam.get_paginator("list_functions").paginate(PaginationConfig={"PageSize": 2})]
    with story.then("there are two pages"):
        assert pages == [["a", "b"], ["c"]]
    with story.when("all versions are asked for"):
        rows = lam.list_functions(FunctionVersion="ALL")["Functions"]
    with story.then("the published version is listed too"):
        assert [(f["FunctionName"], f["Version"]) for f in rows] == \
            [("a", "$LATEST"), ("a", "1"), ("b", "$LATEST"), ("c", "$LATEST")]


def test_mappings_of_one_queue(story, lam):
    """The mappings of a queue can be found by its ARN."""
    story.given("a function with mappings for two queues")
    create(lam)
    for arn in (QUEUE, QUEUE + "-2"):
        lam.create_event_source_mapping(FunctionName="fn", EventSourceArn=arn)
    with story.when("the mappings of the first queue are listed"):
        rows = lam.list_event_source_mappings(EventSourceArn=QUEUE)["EventSourceMappings"]
    with story.then("only that one is returned"):
        assert [m["EventSourceArn"] for m in rows] == [QUEUE]


def test_removing_a_permission_with_an_old_revision(story, lam):
    """Two people who edit a policy do not overwrite each other."""
    story.given("a function whose policy changed since it was read")
    create(lam)
    grant = {"FunctionName": "fn", "Action": "lambda:InvokeFunction", "Principal": "s3.amazonaws.com"}
    lam.add_permission(**grant, StatementId="a")
    old = lam.get_policy(FunctionName="fn")["RevisionId"]
    lam.add_permission(**grant, StatementId="b")
    with story.when("a statement is removed with the revision that was read") as removal:
        lam.remove_permission(FunctionName="fn", StatementId="a", RevisionId=old)
    with story.then("it is refused and the statement stays"):
        assert removal.raised(ClientError, match="PreconditionFailedException")
        assert len(json.loads(lam.get_policy(FunctionName="fn")["Policy"])["Statement"]) == 2


def test_threads_get_their_own_answers(story, lam):
    """Code that invokes from a thread pool gets each result where it belongs."""
    story.given("a function that returns its event")
    create(lam)
    got = {}

    def ask(n):
        got[n] = [json.loads(lam.invoke(FunctionName="fn", Payload=json.dumps([n, i]))["Payload"].read()) for i in range(10)]

    with story.when("eight threads invoke it ten times each"):
        threads = [threading.Thread(target=ask, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    with story.then("each thread read the answers to its own events"):
        assert got == {n: [[n, i] for i in range(10)] for n in range(8)}
