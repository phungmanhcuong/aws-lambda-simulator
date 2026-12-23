"""The simulator as code uses it: functions are created, invoked and inspected through boto3.

Written as stories (mockkit): Given / When / Then."""
import base64
import io
import json
import zipfile

import boto3
from mockkit.story import feature

from lambda_simulator import NotSimulated, Simulator

pytestmark = feature("Functions and invocations")

KW = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
ROLE = "arn:aws:iam::123456789012:role/lambda-basic"


def package(**files) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, source in files.items():
            z.writestr(name.replace("__", "/") + ".py", source)
    return buf.getvalue()


def create(lam, name="fn", source="def handler(event, context):\n    return event\n", **kw):
    return lam.create_function(FunctionName=name, Runtime="python3.12", Role=ROLE, Handler="handler.handler",
                               Code={"ZipFile": package(handler=source)}, **kw)


def test_handler_gets_event_context_and_environment(story, lam):
    """The handler runs with its event, a context object and its environment variables."""
    story.given("a function that uses all three")
    create(lam, source="import os\n\ndef handler(event, context):\n    return [event['n'] * 2, os.environ['STAGE'], "
                       "context.function_name, context.get_remaining_time_in_millis() > 0, context.aws_request_id != '']\n",
           Environment={"Variables": {"STAGE": "test"}})
    with story.when("it is invoked with n = 21") as call:
        call.value = lam.invoke(FunctionName="fn", Payload=json.dumps({"n": 21}))
    with story.then("the answer shows each of them, and no error"):
        assert json.loads(call.value["Payload"].read()) == [42, "test", "fn", True, True]
        assert "FunctionError" not in call.value


def test_packages_and_modules_in_the_zip(story, lam):
    """A handler in a package can import its neighbours."""
    story.given("a function whose handler is app.main.handler and uses app.util")
    lam.create_function(FunctionName="fn", Runtime="python3.12", Role=ROLE, Handler="app.main.handler",
                        Code={"ZipFile": package(app____init__="", app__main="from app.util import double\n\n"
                                                 "def handler(event, context):\n    return double(event)\n",
                                                 app__util="def double(x):\n    return x * 2\n")})
    with story.when("it is invoked with 4") as call:
        call.value = lam.invoke(FunctionName="fn", Payload=b"4")["Payload"].read()
    with story.then("the answer is 8"):
        assert call.value == b"8"


def test_log_tail_holds_what_the_handler_printed(story, lam):
    """LogType Tail returns the log of the invocation."""
    story.given("a function that prints")
    create(lam, source="def handler(event, context):\n    print('working on', event)\n")
    with story.when("it is invoked with LogType=Tail") as call:
        call.value = base64.b64decode(lam.invoke(FunctionName="fn", Payload=b'"job"', LogType="Tail")["LogResult"]).decode()
    with story.then("the log has the printed line between START and REPORT"):
        assert "working on job" in call.value
        assert call.value.startswith("START RequestId: ") and "REPORT RequestId: " in call.value


def test_asynchronous_invocations_are_kept_for_assertions(story, lam):
    """A test can check that code under test started a function."""
    story.given("a function")
    create(lam)
    with story.when("it is invoked as an Event") as call:
        call.value = lam.invoke(FunctionName="fn", InvocationType="Event", Payload=b'{"a": 1}')["StatusCode"]
    with story.then("the answer is 202, and the simulator kept the invocation"):
        seen = lam.simulator.engine.invocations[-1]
        assert call.value == 202 and seen["InvocationType"] == "Event" and json.loads(seen["payload"]) == {"a": 1}


def test_modeled_exceptions(story, lam):
    """Errors are the exception classes of the boto3 client."""
    story.given("no functions")
    with story.when("a missing function is read") as missing:
        lam.get_function(FunctionName="missing")
    with story.then("it is ResourceNotFoundException"):
        assert missing.raised(lam.exceptions.ResourceNotFoundException)
    with story.when("a function is created twice") as twice:
        create(lam)
        create(lam)
    with story.then("it is ResourceConflictException"):
        assert twice.raised(lam.exceptions.ResourceConflictException)
    with story.when("its code is replaced by something that is no zip") as junk:
        lam.update_function_code(FunctionName="fn", ZipFile=b"junk")
    with story.then("it is InvalidParameterValueException"):
        assert junk.raised(lam.exceptions.InvalidParameterValueException)


def test_two_simulators_do_not_share_state(story):
    """Each test starts empty, even with a client made earlier."""
    story.given("a client, and a function made in one simulator")
    client = boto3.client("lambda", **KW)
    with Simulator():
        create(client)
    with story.when("the client is used in another simulator") as listed:
        with Simulator():
            listed.value = client.list_functions()["Functions"]
    with story.then("there are no functions"):
        assert listed.value == []


def test_outside_the_scope_says_so(story, lam):
    """Another runtime, or an operation that is not simulated, never returns a guess."""
    story.given("a simulator")
    with story.when("a Node.js function is created") as node:
        lam.create_function(FunctionName="js", Runtime="nodejs22.x", Role=ROLE, Handler="index.handler",
                            Code={"ZipFile": package(index="x")})
    with story.then("NotSimulated names the runtime"):
        assert node.raised(NotSimulated, match="nodejs")
    with story.when("a code signing config is created") as signing:
        lam.create_code_signing_config(AllowedPublishers={
            "SigningProfileVersionArns": ["arn:aws:signer:us-east-1:123456789012:/signing-profiles/p/1"]})
    with story.then("NotSimulated names the operation"):
        assert signing.raised(NotSimulated, match="CreateCodeSigningConfig")


def test_asynchronous_invocation_retries_and_destination(story, lam):
    """An Event invocation that fails is retried, then its record goes to the OnFailure destination."""
    got = []
    queue = "arn:aws:sqs:us-east-1:123456789012:failures"
    story.given("a function that always fails, with one retry and a destination for failures")
    lam.simulator.add_destination(queue, got.append)
    create(lam, source="def handler(event, context):\n    raise ValueError('no: ' + str(event['n']))\n")
    lam.put_function_event_invoke_config(FunctionName="fn", MaximumRetryAttempts=1,
                                         DestinationConfig={"OnFailure": {"Destination": queue}})
    with story.when("it is invoked as an Event") as call:
        call.value = lam.invoke(FunctionName="fn", InvocationType="Event", Payload=json.dumps({"n": 7}))["StatusCode"]
    with story.then("it was accepted and ran twice"):
        attempts = [i["Attempt"] for i in lam.simulator.engine.invocations if i["InvocationType"] == "Event"]
        assert call.value == 202 and attempts == [1, 2]
    with story.then("the destination got one record with the request, the error and the count"):
        (record,) = got
        assert record["requestContext"]["condition"] == "RetriesExhausted"
        assert record["requestContext"]["approximateInvokeCount"] == 2
        assert record["requestPayload"] == {"n": 7} and record["responsePayload"]["errorMessage"] == "no: 7"


def test_warm_environment_keeps_module_state_and_tmp(story, lam):
    """As on real Lambda: module state and /tmp stay between invocations; a configuration change starts afresh."""
    story.given("a function that counts its invocations in a global variable and in /tmp")
    create(lam, source="import os\nCOUNT = 0\n\n\ndef handler(event, context):\n    global COUNT\n    COUNT += 1\n"
                       "    with open('/tmp/mark', 'a') as f:\n        f.write('x')\n"
                       "    return [COUNT, os.path.getsize('/tmp/mark')]\n")

    def ask():
        return json.loads(lam.invoke(FunctionName="fn")["Payload"].read())

    with story.when("it is invoked three times") as calls:
        calls.value = [ask() for _ in range(3)]
    with story.then("both counts go up"):
        assert calls.value == [[1, 1], [2, 2], [3, 3]]
    with story.when("its configuration is changed"):
        lam.update_function_configuration(FunctionName="fn", Description="changed")
    with story.then("both start again"):
        assert ask() == [1, 1]
