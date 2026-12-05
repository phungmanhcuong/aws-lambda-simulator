"""The simulator as code uses it: a handler that uses boto3 itself is out of scope, plain handlers run."""
import io
import json
import zipfile

import boto3
import pytest

from lambda_simulator import NotSimulated, Simulator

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


def test_handler_gets_event_context_and_environment(lam):
    create(lam, source="import os\n\ndef handler(event, context):\n    return [event['n'] * 2, os.environ['STAGE'], "
                       "context.function_name, context.get_remaining_time_in_millis() > 0, context.aws_request_id != '']\n",
           Environment={"Variables": {"STAGE": "test"}})
    out = lam.invoke(FunctionName="fn", Payload=json.dumps({"n": 21}))
    assert json.loads(out["Payload"].read()) == [42, "test", "fn", True, True] and "FunctionError" not in out


def test_packages_and_modules_in_the_zip(lam):
    lam.create_function(FunctionName="fn", Runtime="python3.12", Role=ROLE, Handler="app.main.handler",
                        Code={"ZipFile": package(app____init__="", app__main="from app.util import double\n\n"
                                                 "def handler(event, context):\n    return double(event)\n",
                                                 app__util="def double(x):\n    return x * 2\n")})
    assert lam.invoke(FunctionName="fn", Payload=b"4")["Payload"].read() == b"8"


def test_log_tail_holds_what_the_handler_printed(lam):
    import base64
    create(lam, source="def handler(event, context):\n    print('working on', event)\n")
    out = lam.invoke(FunctionName="fn", Payload=b'"job"', LogType="Tail")
    log = base64.b64decode(out["LogResult"]).decode()
    assert "working on job" in log and log.startswith("START RequestId: ") and "REPORT RequestId: " in log


def test_asynchronous_invocations_are_kept_for_assertions(lam):
    create(lam)
    assert lam.invoke(FunctionName="fn", InvocationType="Event", Payload=b'{"a": 1}')["StatusCode"] == 202
    seen = lam.simulator.engine.invocations[-1]
    assert seen["InvocationType"] == "Event" and json.loads(seen["payload"]) == {"a": 1}


def test_modeled_exceptions(lam):
    with pytest.raises(lam.exceptions.ResourceNotFoundException):
        lam.get_function(FunctionName="missing")
    create(lam)
    with pytest.raises(lam.exceptions.ResourceConflictException):
        create(lam)
    with pytest.raises(lam.exceptions.InvalidParameterValueException):
        lam.update_function_code(FunctionName="fn", ZipFile=b"junk")


def test_two_simulators_do_not_share_state():
    client = boto3.client("lambda", **KW)
    with Simulator():
        create(client)
    with Simulator():
        assert client.list_functions()["Functions"] == []


def test_outside_the_scope_says_so(lam):
    with pytest.raises(NotSimulated, match="nodejs"):
        lam.create_function(FunctionName="js", Runtime="nodejs22.x", Role=ROLE, Handler="index.handler",
                            Code={"ZipFile": package(index="x")})
    with pytest.raises(NotSimulated, match="CreateCodeSigningConfig"):
        lam.create_code_signing_config(AllowedPublishers={"SigningProfileVersionArns": ["arn:aws:signer:us-east-1:123456789012:/signing-profiles/p/1"]})


def test_asynchronous_invocation_retries_and_destination():
    """An Event invocation that fails is retried, then its record goes to the OnFailure destination."""
    import io
    import json
    import zipfile

    import boto3

    from lambda_simulator import Simulator
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("handler.py", "def handler(event, context):\n    raise ValueError('no: ' + str(event['n']))\n")
    got = []
    queue = "arn:aws:sqs:us-east-1:123456789012:failures"
    with Simulator() as sim:
        sim.add_destination(queue, got.append)
        lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        lam.create_function(FunctionName="worker", Runtime="python3.12", Role="arn:aws:iam::123456789012:role/r",
                            Handler="handler.handler", Code={"ZipFile": buf.getvalue()})
        lam.put_function_event_invoke_config(FunctionName="worker", MaximumRetryAttempts=1,
                                             DestinationConfig={"OnFailure": {"Destination": queue}})
        assert lam.invoke(FunctionName="worker", InvocationType="Event", Payload=json.dumps({"n": 7}))["StatusCode"] == 202
        attempts = [i for i in sim.engine.invocations if i["InvocationType"] == "Event"]
        assert [i["Attempt"] for i in attempts] == [1, 2]
        assert len(got) == 1
        record = got[0]
        assert record["requestContext"]["condition"] == "RetriesExhausted"
        assert record["requestContext"]["approximateInvokeCount"] == 2
        assert record["requestPayload"] == {"n": 7}
        assert record["responsePayload"]["errorMessage"] == "no: 7"


def test_warm_environment_keeps_module_state_and_tmp():
    """As on real Lambda: module state and /tmp stay between invocations; a configuration change starts afresh."""
    import json

    import boto3

    from lambda_simulator import Simulator
    source = ("import os\nCOUNT = 0\n\n\ndef handler(event, context):\n    global COUNT\n    COUNT += 1\n"
              "    with open('/tmp/mark', 'a') as f:\n        f.write('x')\n"
              "    return [COUNT, os.path.getsize('/tmp/mark')]\n")
    with Simulator():
        lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        lam.create_function(FunctionName="warm", Runtime="python3.12", Role=ROLE, Handler="handler.handler",
                            Code={"ZipFile": package(handler=source)})
        seen = [json.loads(lam.invoke(FunctionName="warm")["Payload"].read()) for _ in range(3)]
        assert seen == [[1, 1], [2, 2], [3, 3]]
        lam.update_function_configuration(FunctionName="warm", Description="changed")
        assert json.loads(lam.invoke(FunctionName="warm")["Payload"].read()) == [1, 1]
