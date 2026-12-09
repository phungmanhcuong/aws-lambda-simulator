"""The Simulator object and the answers of calls no recording covers: its life cycle, the pytest fixtures, layer
permissions, recursion and runtime management configs, function code from S3, and an execution environment whose
process ended."""
import io
import json
import os
import sys
import zipfile

import boto3
import botocore.client
import botocore.exceptions
import pytest
from botocore.stub import Stubber

from lambda_simulator import Simulator
from lambda_simulator.engine import Sandbox

KW = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
ROLE = "arn:aws:iam::123456789012:role/lambda-basic"
ECHO = "def handler(event, context):\n    return event\n"
MISSING = "The resource you requested does not exist."
NO_POLICY = "No policy is associated with the given resource."


def zipped(source: str = ECHO) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("handler.py", source)
    return buf.getvalue()


def create(lam, source: str = ECHO, **kw):
    return lam.create_function(FunctionName="fn", Runtime="python3.12", Role=ROLE, Handler="handler.handler",
                               **{"Code": {"ZipFile": zipped(source)}, **kw})


def refused(call, **kw) -> tuple:
    """(error code, HTTP status, message) of a call that Lambda refuses."""
    with pytest.raises(botocore.exceptions.ClientError) as caught:
        call(**kw)
    response = caught.value.response
    return response["Error"]["Code"], response["ResponseMetadata"]["HTTPStatusCode"], response["Error"]["Message"]


# ------------------------------------------------------------------------------------------------- life cycle
def test_a_version_that_is_not_simulated_is_refused():
    with pytest.raises(ValueError, match="Python 2.7 is not simulated: choose one of 3.11, 3.12, 3.13, 3.14"):
        Simulator(version="2.7")
    assert Simulator(version="python3.13").version == "3.13"


def test_start_and_stop_can_be_repeated():
    original = botocore.client.BaseClient._make_api_call
    sim = Simulator()
    assert sim.start() is sim
    patched = botocore.client.BaseClient._make_api_call
    assert patched is not original
    assert sim.start() is sim and botocore.client.BaseClient._make_api_call is patched
    client = boto3.client("lambda", **KW)
    assert client.list_functions()["Functions"] == [] and client.__dict__["_lambda_simulator"] is sim
    sim.stop()
    assert botocore.client.BaseClient._make_api_call is original and "_lambda_simulator" not in client.__dict__
    sim.stop()
    assert botocore.client.BaseClient._make_api_call is original


def test_reset_keeps_the_options_of_the_simulator():
    s3 = object()
    with Simulator(version="3.13", role_can_invoke=True) as sim:
        sim.engine.s3 = s3
        lam = boto3.client("lambda", **KW)
        lam.create_function(FunctionName="fn", Role=ROLE, Handler="handler.handler", Runtime="python3.13",
                            Code={"ZipFile": zipped()})
        before = sim.engine
        sim.reset()
        assert sim.engine is not before and sim.calls == [] and sim.engine.functions == {}
        assert (sim.engine.version, sim.engine.role_can_invoke, sim.engine.s3) == ("3.13", True, s3)
        assert sim.engine.python == before.python


def test_clients_of_other_services_are_not_answered():
    with Simulator() as sim:
        s3 = boto3.client("s3", **KW)
        with Stubber(s3) as stub:
            stub.add_response("list_buckets", {"Buckets": []})
            assert s3.list_buckets()["Buckets"] == []
            stub.assert_no_pending_responses()
        assert sim.calls == [] and "_lambda_simulator" not in s3.__dict__


def test_calls_are_recorded_with_their_parameters_and_errors_carry_the_status(lam):
    assert refused(lam.get_function, FunctionName="missing")[:2] == ("ResourceNotFoundException", 404)
    assert lam.simulator.calls == [("GetFunction", {"FunctionName": "missing"})]


def test_fixtures_hide_the_callers_aws_settings(monkeypatch, request):
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"):
        monkeypatch.setenv(name, "http://localhost:1" if name.endswith("URL") else "someone")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    sim = request.getfixturevalue("lambda_simulator")
    assert not {"AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"} & set(os.environ)
    assert [os.environ[k] for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "AWS_REGION")] \
        == ["testing", "testing", "us-east-1", "us-east-1"]
    own = boto3.client("lambda")                       # a client made by the code under test, with no arguments
    assert own.meta.region_name == "us-east-1" and own.list_functions()["Functions"] == []
    assert sim.calls == [("ListFunctions", {})]
    assert request.getfixturevalue("lambda_client").meta.region_name == "us-east-1"


# ----------------------------------------------------------------------------- recursion, runtime management
def test_recursion_config(lam):
    create(lam)
    assert lam.get_function_recursion_config(FunctionName="fn")["RecursiveLoop"] == "Terminate"
    assert lam.put_function_recursion_config(FunctionName="fn", RecursiveLoop="Allow")["RecursiveLoop"] == "Allow"
    assert lam.get_function_recursion_config(FunctionName="fn")["RecursiveLoop"] == "Allow"
    code, status, message = refused(lam.put_function_recursion_config, FunctionName="fn", RecursiveLoop="Maybe")
    assert (code, status) == ("ValidationException", 400)
    assert message == ("1 validation error detected: Value 'Maybe' at 'recursiveLoop' failed to satisfy constraint: "
                       "Member must satisfy enum value set: [Terminate, Allow]")
    code, _, message = refused(lam.get_function_recursion_config, FunctionName="fn:1")
    assert code == "ValidationException" and message.startswith("1 validation error detected: Value 'fn:1' at 'functionName'")
    assert refused(lam.get_function_recursion_config, FunctionName="other") == ("ResourceNotFoundException", 404, MISSING)


def test_runtime_management_config_rules(lam):
    create(lam)
    arn = "arn:aws:lambda:ap-southeast-1::runtime:0123456789abcdef"
    fn_arn = "arn:aws:lambda:ap-southeast-1:123456789012:function:fn"
    got = lam.get_runtime_management_config(FunctionName="fn")
    assert (got["UpdateRuntimeOn"], got["FunctionArn"], "RuntimeVersionArn" in got) == ("Auto", fn_arn, False)
    assert refused(lam.put_runtime_management_config, FunctionName="fn", UpdateRuntimeOn="Manual") == (
        "InvalidParameterValueException", 400, "RuntimeVersionArn must be provided when UpdateRuntimeOn is Manual.")
    assert refused(lam.put_runtime_management_config, FunctionName="fn", UpdateRuntimeOn="Auto", RuntimeVersionArn=arn) \
        == ("InvalidParameterValueException", 400, "RuntimeVersionArn can only be provided when UpdateRuntimeOn is Manual.")
    code, _, message = refused(lam.put_runtime_management_config, FunctionName="fn", UpdateRuntimeOn="Manual",
                               RuntimeVersionArn="arn:aws:lambda:ap-southeast-1:runtime:x")
    assert code == "ValidationException" and "Value 'arn:aws:lambda:ap-southeast-1:runtime:x' at 'runtimeVersionArn'" in message
    code, _, message = refused(lam.put_runtime_management_config, FunctionName="fn", UpdateRuntimeOn="Sometimes")
    assert code == "ValidationException" and message.endswith("enum value set: [Auto, Manual, FunctionUpdate]")
    assert lam.get_runtime_management_config(FunctionName="fn")["UpdateRuntimeOn"] == "Auto"      # nothing was kept

    put = lam.put_runtime_management_config(FunctionName="fn", Qualifier="$LATEST", UpdateRuntimeOn="Manual",
                                            RuntimeVersionArn=arn)
    assert (put["UpdateRuntimeOn"], put["RuntimeVersionArn"], put["FunctionArn"]) == ("Manual", arn, fn_arn + ":$LATEST")
    got = lam.get_runtime_management_config(FunctionName="fn")
    assert (got["UpdateRuntimeOn"], got["RuntimeVersionArn"]) == ("Manual", arn)
    put = lam.put_runtime_management_config(FunctionName="fn", UpdateRuntimeOn="FunctionUpdate")
    assert put["UpdateRuntimeOn"] == "FunctionUpdate" and "RuntimeVersionArn" not in put
    assert refused(lam.get_runtime_management_config, FunctionName="fn", Qualifier="7")[:2] == (
        "ResourceNotFoundException", 404)


# ----------------------------------------------------------------------------------------------------- layers
def test_layer_version_by_arn(lam):
    arn = lam.publish_layer_version(LayerName="lib", Content={"ZipFile": zipped()})["LayerVersionArn"]
    assert arn == "arn:aws:lambda:ap-southeast-1:123456789012:layer:lib:1"
    assert lam.get_layer_version_by_arn(Arn=arn)["Version"] == 1
    for bad in (arn.rsplit(":", 1)[0], arn.replace(":layer:", ":function:"), arn[:-1] + "x", arn + ":2"):
        assert refused(lam.get_layer_version_by_arn, Arn=bad) == ("InvalidParameterValueException", 400, "Invalid Layer ARN")
    assert refused(lam.get_layer_version_by_arn, Arn=arn[:-1] + "2") == ("ResourceNotFoundException", 404, MISSING)
    assert refused(lam.get_layer_version_by_arn, Arn=arn.replace(":lib:", ":other:"))[1] == 404


def test_layer_version_permissions(lam):
    lam.publish_layer_version(LayerName="lib", Content={"ZipFile": zipped()})
    layer = dict(LayerName="lib", VersionNumber=1)
    grant = dict(layer, Action="lambda:GetLayerVersion", Principal="*")
    assert refused(lam.get_layer_version_policy, **layer) == ("ResourceNotFoundException", 404, NO_POLICY)
    code, _, message = refused(lam.add_layer_version_permission, **{**grant, "Action": "lambda:Everything"}, StatementId="a")
    assert code == "ValidationException" and "Value 'lambda:Everything' at 'action'" in message
    code, _, message = refused(lam.add_layer_version_permission, **grant, StatementId="not valid")
    assert code == "ValidationException" and "Value 'not valid' at 'statementId'" in message
    assert refused(lam.add_layer_version_permission, **{**grant, "VersionNumber": 2}, StatementId="a")[1] == 404

    first = lam.add_layer_version_permission(**grant, StatementId="a", RevisionId="ignored-while-there-is-no-policy")
    assert first["ResponseMetadata"]["HTTPStatusCode"] == 201
    assert json.loads(first["Statement"]) == {
        "Sid": "a", "Effect": "Allow", "Principal": "*", "Action": "lambda:GetLayerVersion",
        "Resource": "arn:aws:lambda:ap-southeast-1:123456789012:layer:lib:1"}
    code, status, message = refused(lam.add_layer_version_permission, **grant, StatementId="a")
    assert (code, status) == ("ResourceConflictException", 409) and message.startswith("The statement id (a) provided already exists.")
    code, status, message = refused(lam.add_layer_version_permission, **grant, StatementId="b", RevisionId="stale")
    assert (code, status) == ("PreconditionFailedException", 412) and message.startswith("The Revision Id provided does not match")
    second = lam.add_layer_version_permission(**grant, StatementId="org", OrganizationId="o-abc123",
                                              RevisionId=first["RevisionId"])
    assert json.loads(second["Statement"])["Condition"] == {"StringEquals": {"aws:PrincipalOrgID": "o-abc123"}}

    policy = lam.get_layer_version_policy(**layer)
    document = json.loads(policy["Policy"])
    assert policy["RevisionId"] == second["RevisionId"] != first["RevisionId"]
    assert (document["Version"], document["Id"], [s["Sid"] for s in document["Statement"]]) == ("2012-10-17", "default", ["a", "org"])

    assert refused(lam.remove_layer_version_permission, **layer, StatementId="a", RevisionId="stale")[:2] == (
        "PreconditionFailedException", 412)
    assert refused(lam.remove_layer_version_permission, **layer, StatementId="unknown") == (
        "ResourceNotFoundException", 404, NO_POLICY)
    assert lam.remove_layer_version_permission(**layer, StatementId="a")["ResponseMetadata"]["HTTPStatusCode"] == 204
    assert [s["Sid"] for s in json.loads(lam.get_layer_version_policy(**layer)["Policy"])["Statement"]] == ["org"]
    lam.remove_layer_version_permission(**layer, StatementId="org")
    assert refused(lam.get_layer_version_policy, **layer) == ("ResourceNotFoundException", 404, NO_POLICY)
    assert refused(lam.remove_layer_version_permission, **layer, StatementId="org")[1] == 404


def test_list_layers_gives_the_newest_version_that_fits(lam):
    lam.publish_layer_version(LayerName="a", Content={"ZipFile": zipped()}, CompatibleRuntimes=["python3.12"],
                              Description="first")
    lam.publish_layer_version(LayerName="a", Content={"ZipFile": zipped()}, CompatibleRuntimes=["python3.13"],
                              CompatibleArchitectures=["arm64"])
    lam.publish_layer_version(LayerName="b", Content={"ZipFile": zipped()})

    def latest(**kw) -> dict:
        return {row["LayerName"]: row["LatestMatchingVersion"]["Version"] for row in lam.list_layers(**kw)["Layers"]}

    assert latest() == {"a": 2, "b": 1}
    assert latest(CompatibleRuntime="python3.12") == {"a": 1}
    assert latest(CompatibleArchitecture="arm64") == {"a": 2}
    assert latest(CompatibleRuntime="python3.12", CompatibleArchitecture="arm64") == {}
    row = lam.list_layers(CompatibleRuntime="python3.12")["Layers"][0]
    assert row["LayerArn"] == "arn:aws:lambda:ap-southeast-1:123456789012:layer:a"
    assert row["LatestMatchingVersion"]["Description"] == "first"


# ----------------------------------------------------------------------------------------------- code from S3
class Bucket:
    """An S3 client with one object; it keeps the arguments of every read."""

    def __init__(self, body: bytes = b"", error: Exception = None):
        self.body, self.error, self.reads = body, error, []

    def get_object(self, **kw):
        self.reads.append(kw)
        if self.error is not None:
            raise self.error
        return {"Body": io.BytesIO(self.body)}


def test_function_code_is_read_from_s3(lam):
    bucket = lam.simulator.engine.s3 = Bucket(zipped("def handler(event, context):\n    return 'from s3'\n"))
    create(lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})
    assert lam.invoke(FunctionName="fn")["Payload"].read() == b'"from s3"'
    bucket.body = zipped("def handler(event, context):\n    return 'second'\n")
    lam.update_function_code(FunctionName="fn", S3Bucket="code", S3Key="fn.zip", S3ObjectVersion="v2")
    assert lam.invoke(FunctionName="fn")["Payload"].read() == b'"second"'
    assert bucket.reads == [{"Bucket": "code", "Key": "fn.zip"}, {"Bucket": "code", "Key": "fn.zip", "VersionId": "v2"}]


def test_code_from_s3_uses_a_boto3_client_when_none_is_given(lam, monkeypatch):
    bucket = Bucket(zipped())
    asked = []
    monkeypatch.setattr(boto3, "client", lambda name, **kw: asked.append(name) or bucket)
    create(lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})
    assert asked == ["s3"] and bucket.reads == [{"Bucket": "code", "Key": "fn.zip"}]


def test_code_from_s3_errors(lam):
    required = "S3 Bucket and Key are required for uploading with S3 parameters."
    assert refused(create, lam=lam, Code={"S3Bucket": "code"}) == ("InvalidParameterValueException", 400, required)
    assert refused(create, lam=lam, Code={"S3Key": "fn.zip"}) == ("InvalidParameterValueException", 400, required)
    missing = botocore.exceptions.ClientError({"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}},
                                              "GetObject")
    lam.simulator.engine.s3 = Bucket(error=missing)
    assert refused(create, lam=lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})[2] == (
        "Error occurred while GetObject. S3 Error Code: NoSuchKey. S3 Error Message: The specified key does not exist.")
    lam.simulator.engine.s3 = Bucket(error=ConnectionError("no route"))
    assert refused(create, lam=lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})[2] == (
        "Error occurred while GetObject. S3 Error Code: InternalError. S3 Error Message: no route")
    assert lam.list_functions()["Functions"] == []
    create(lam)
    assert refused(lam.update_function_code, FunctionName="fn", S3Bucket="code", S3Key="fn.zip")[0] == \
        "InvalidParameterValueException"
    assert lam.invoke(FunctionName="fn", Payload=b"1")["Payload"].read() == b"1"      # the function is as it was


# ------------------------------------------------------------------------------------------------------ /tmp
TEMPFILES = """import os
import tempfile


def handler(event, context):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("kept")
    with open(f.name) as g:
        text = g.read()
    with tempfile.TemporaryDirectory() as d:
        os.mkdir(os.path.join(d, "sub"))
        inner = os.listdir(d)
    return [text, os.path.basename(f.name) in os.listdir("/tmp"), inner]
"""


def test_tempfile_works_in_the_function(lam):
    # tempfile gives paths in the local folder behind /tmp, which on Linux is itself under /tmp
    create(lam, TEMPFILES)
    out = lam.invoke(FunctionName="fn")
    assert (out.get("FunctionError"), json.loads(out["Payload"].read())) == (None, ["kept", True, ["sub"]])


# ------------------------------------------------------------------------ an environment whose process ended
STATEFUL = """import os
import sys
import time
COUNT = 0


def handler(event, context):
    global COUNT
    COUNT += 1
    with open('/tmp/mark', 'a') as f:
        f.write('x')
    if event == 'sleep':
        time.sleep(30)
    if event == 'exit':
        sys.exit(0)
    if event == 'status':
        os._exit(3)
    if event == 'kill':
        os.kill(os.getpid(), 9)
    return [COUNT, os.path.getsize('/tmp/mark')]
"""


def ask(lam, event: str) -> tuple:
    out = lam.invoke(FunctionName="fn", Payload=json.dumps(event))
    return out.get("FunctionError"), json.loads(out["Payload"].read())


def test_environment_starts_again_after_a_timeout(lam):
    create(lam, STATEFUL, Timeout=1)
    assert ask(lam, "go") == (None, [1, 1])
    error, body = ask(lam, "sleep")
    assert error == "Unhandled" and body["errorType"] == "Sandbox.Timedout"
    assert body["errorMessage"].endswith("Error: Task timed out after 1.00 seconds")
    assert ask(lam, "go") == (None, [1, 3])            # a new process (the count starts again) with the same /tmp
    assert ask(lam, "go") == (None, [2, 4])


@pytest.mark.parametrize("event,reason", [("exit", "Runtime exited without providing a reason"),
                                          ("status", "Runtime exited with error: exit status 3"),
                                          ("kill", "Runtime exited with error: signal: killed")])
def test_environment_starts_again_after_its_process_ended(lam, event, reason):
    create(lam, STATEFUL)
    assert ask(lam, "go") == (None, [1, 1])
    error, body = ask(lam, event)
    assert error == "Unhandled" and body["errorType"] == "Runtime.ExitError"
    assert body["errorMessage"].endswith("Error: " + reason)
    assert ask(lam, "go") == (None, [1, 3])


def test_a_process_that_does_not_answer_is_stopped(tmp_path):
    silent = tmp_path / "silent.py"
    silent.write_text("import time\ntime.sleep(60)\n")
    box = Sandbox()
    try:
        box.start(sys.executable, str(silent), str(tmp_path), "handler.handler", dict(os.environ))
        assert box.call({"payload": ""}, 0.3) == (None, "")
        assert box.proc.returncode == "hung" and box.proc.poll() == "hung"
    finally:
        box.close()
    assert not os.path.exists(box.tmp) and not os.path.exists(box.work) and box.done is None
