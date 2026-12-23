"""The Simulator object and the answers of calls no recording covers: its life cycle, the pytest fixtures, layer
permissions, recursion and runtime management configs, function code from S3, and an execution environment whose
process ended.

Written as stories (mockkit): Given / When / Then."""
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
from mockkit.story import feature

from lambda_simulator import Simulator
from lambda_simulator.engine import Sandbox

pytestmark = feature("The simulator in a test")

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
def test_a_version_that_is_not_simulated_is_refused(story):
    """The error names the versions there are."""
    story.given("the versions 2.7 and python3.13")
    with story.when("a simulator is made for 2.7") as made:
        Simulator(version="2.7")
    with story.then("it is refused, with the list"):
        assert made.raised(ValueError, match="Python 2.7 is not simulated: choose one of 3.11, 3.12, 3.13, 3.14")
    with story.then("the name of a runtime works as a version"):
        assert Simulator(version="python3.13").version == "3.13"


def test_start_and_stop_can_be_repeated(story):
    """After the test boto3 is as it was, however often start and stop are called."""
    story.given("a simulator that is started twice")
    original = botocore.client.BaseClient._make_api_call
    sim = Simulator()
    assert sim.start() is sim
    patched = botocore.client.BaseClient._make_api_call
    assert patched is not original
    assert sim.start() is sim and botocore.client.BaseClient._make_api_call is patched
    client = boto3.client("lambda", **KW)
    with story.then("it answers a client"):
        assert client.list_functions()["Functions"] == [] and client.__dict__["_lambda_simulator"] is sim
    with story.when("it is stopped"):
        sim.stop()
    with story.then("botocore and the client are as before"):
        assert botocore.client.BaseClient._make_api_call is original and "_lambda_simulator" not in client.__dict__
    with story.when("it is stopped again"):
        sim.stop()
    with story.then("nothing changes"):
        assert botocore.client.BaseClient._make_api_call is original


def test_reset_keeps_the_options_of_the_simulator(story):
    """reset() removes what the test made, not how the simulator was set up."""
    with Simulator(version="3.13", role_can_invoke=True) as sim:
        story.given("a simulator with options, an S3 client and a function")
        s3 = sim.engine.s3 = object()
        lam = boto3.client("lambda", **KW)
        lam.create_function(FunctionName="fn", Role=ROLE, Handler="handler.handler", Runtime="python3.13",
                            Code={"ZipFile": zipped()})
        before = sim.engine
        with story.when("it is reset"):
            sim.reset()
        with story.then("calls and functions are gone"):
            assert sim.engine is not before and sim.calls == [] and sim.engine.functions == {}
        with story.then("version, options, S3 client and Python are the same"):
            assert (sim.engine.version, sim.engine.role_can_invoke, sim.engine.s3) == ("3.13", True, s3)
            assert sim.engine.python == before.python


def test_clients_of_other_services_are_not_answered(story):
    """Only Lambda is simulated."""
    with Simulator() as sim:
        story.given("an S3 client with a stubbed answer")
        s3 = boto3.client("s3", **KW)
        with Stubber(s3) as stub:
            stub.add_response("list_buckets", {"Buckets": []})
            with story.when("it is called while the simulator runs") as call:
                call.value = s3.list_buckets()["Buckets"]
            with story.then("the stub answered, and the simulator saw nothing"):
                stub.assert_no_pending_responses()
                assert call.value == [] and sim.calls == [] and "_lambda_simulator" not in s3.__dict__


def test_calls_are_recorded_with_their_parameters_and_errors_carry_the_status(story, lam):
    """A test can check which calls were made, also those that failed."""
    story.given("no functions")
    with story.when("a missing function is read") as read:
        read.value = refused(lam.get_function, FunctionName="missing")
    with story.then("the answer is 404"):
        assert read.value[:2] == ("ResourceNotFoundException", 404)
    with story.then("the call is in sim.calls"):
        assert lam.simulator.calls == [("GetFunction", {"FunctionName": "missing"})]


def test_fixtures_hide_the_callers_aws_settings(story, monkeypatch, request):
    """Code under test that makes its own client gets dummy credentials and a fixed region."""
    story.given("a shell with a profile, a session token, an endpoint and a region")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"):
        monkeypatch.setenv(name, "http://localhost:1" if name.endswith("URL") else "someone")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    with story.when("a test asks for lambda_simulator") as asked:
        asked.value = request.getfixturevalue("lambda_simulator")
    with story.then("those settings are gone and dummy ones are there"):
        assert not {"AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"} & set(os.environ)
        assert [os.environ[k] for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "AWS_REGION")] \
            == ["testing", "testing", "us-east-1", "us-east-1"]
    with story.then("a client made without arguments is answered"):
        own = boto3.client("lambda")
        assert own.meta.region_name == "us-east-1" and own.list_functions()["Functions"] == []
        assert asked.value.calls == [("ListFunctions", {})]
        assert request.getfixturevalue("lambda_client").meta.region_name == "us-east-1"


# ----------------------------------------------------------------------------- recursion, runtime management
def test_recursion_config(story, lam):
    """Whether Lambda stops a function that calls itself is a setting with two values."""
    story.given("a function")
    create(lam)
    with story.then("loops are terminated by default"):
        assert lam.get_function_recursion_config(FunctionName="fn")["RecursiveLoop"] == "Terminate"
    with story.when("they are allowed") as put:
        put.value = lam.put_function_recursion_config(FunctionName="fn", RecursiveLoop="Allow")["RecursiveLoop"]
    with story.then("that is returned and kept"):
        assert put.value == "Allow" and lam.get_function_recursion_config(FunctionName="fn")["RecursiveLoop"] == "Allow"
    with story.then("another value is refused, with the two there are"):
        assert refused(lam.put_function_recursion_config, FunctionName="fn", RecursiveLoop="Maybe") == (
            "ValidationException", 400, "1 validation error detected: Value 'Maybe' at 'recursiveLoop' failed to satisfy "
                                        "constraint: Member must satisfy enum value set: [Terminate, Allow]")
    with story.then("a name with a version is refused"):
        code, _, message = refused(lam.get_function_recursion_config, FunctionName="fn:1")
        assert code == "ValidationException"
        assert message.startswith("1 validation error detected: Value 'fn:1' at 'functionName'")
    with story.then("a missing function is not found"):
        assert refused(lam.get_function_recursion_config, FunctionName="other") == ("ResourceNotFoundException", 404, MISSING)


def test_runtime_management_config_rules(story, lam):
    """A runtime version belongs to the mode Manual, and only to it."""
    story.given("a function")
    create(lam)
    arn = "arn:aws:lambda:ap-southeast-1::runtime:0123456789abcdef"
    fn_arn = "arn:aws:lambda:ap-southeast-1:123456789012:function:fn"
    get, put = lam.get_runtime_management_config, lam.put_runtime_management_config
    with story.then("updates are automatic by default"):
        got = get(FunctionName="fn")
        assert (got["UpdateRuntimeOn"], got["FunctionArn"], "RuntimeVersionArn" in got) == ("Auto", fn_arn, False)
    with story.then("Manual without a runtime version is refused"):
        assert refused(put, FunctionName="fn", UpdateRuntimeOn="Manual") == (
            "InvalidParameterValueException", 400, "RuntimeVersionArn must be provided when UpdateRuntimeOn is Manual.")
    with story.then("Auto with a runtime version is refused"):
        assert refused(put, FunctionName="fn", UpdateRuntimeOn="Auto", RuntimeVersionArn=arn) == (
            "InvalidParameterValueException", 400, "RuntimeVersionArn can only be provided when UpdateRuntimeOn is Manual.")
    with story.then("a malformed runtime version and an unknown mode are refused"):
        code, _, message = refused(put, FunctionName="fn", UpdateRuntimeOn="Manual",
                                   RuntimeVersionArn="arn:aws:lambda:ap-southeast-1:runtime:x")
        assert code == "ValidationException"
        assert "Value 'arn:aws:lambda:ap-southeast-1:runtime:x' at 'runtimeVersionArn'" in message
        code, _, message = refused(put, FunctionName="fn", UpdateRuntimeOn="Sometimes")
        assert code == "ValidationException" and message.endswith("enum value set: [Auto, Manual, FunctionUpdate]")
    with story.then("none of the refused calls changed anything"):
        assert get(FunctionName="fn")["UpdateRuntimeOn"] == "Auto"
    with story.when("Manual is set with a runtime version") as manual:
        manual.value = put(FunctionName="fn", Qualifier="$LATEST", UpdateRuntimeOn="Manual", RuntimeVersionArn=arn)
    with story.then("both are returned and kept"):
        assert (manual.value["UpdateRuntimeOn"], manual.value["RuntimeVersionArn"], manual.value["FunctionArn"]) == \
            ("Manual", arn, fn_arn + ":$LATEST")
        got = get(FunctionName="fn")
        assert (got["UpdateRuntimeOn"], got["RuntimeVersionArn"]) == ("Manual", arn)
    with story.when("FunctionUpdate is set") as update:
        update.value = put(FunctionName="fn", UpdateRuntimeOn="FunctionUpdate")
    with story.then("the runtime version is gone"):
        assert update.value["UpdateRuntimeOn"] == "FunctionUpdate" and "RuntimeVersionArn" not in update.value
    with story.then("a missing version of the function is not found"):
        assert refused(get, FunctionName="fn", Qualifier="7")[:2] == ("ResourceNotFoundException", 404)


# ----------------------------------------------------------------------------------------------------- layers
def test_layer_version_by_arn(story, lam):
    """A layer version is found by its full ARN only."""
    story.given("a layer lib with one version")
    arn = lam.publish_layer_version(LayerName="lib", Content={"ZipFile": zipped()})["LayerVersionArn"]
    assert arn == "arn:aws:lambda:ap-southeast-1:123456789012:layer:lib:1"
    with story.when("it is read by its ARN") as read:
        read.value = lam.get_layer_version_by_arn(Arn=arn)["Version"]
    with story.then("it is version 1"):
        assert read.value == 1
    with story.then("an ARN without a version, of a function, or with more parts is refused"):
        for bad in (arn.rsplit(":", 1)[0], arn.replace(":layer:", ":function:"), arn[:-1] + "x", arn + ":2"):
            assert refused(lam.get_layer_version_by_arn, Arn=bad) == ("InvalidParameterValueException", 400, "Invalid Layer ARN")
    with story.then("another version and another layer are not found"):
        assert refused(lam.get_layer_version_by_arn, Arn=arn[:-1] + "2") == ("ResourceNotFoundException", 404, MISSING)
        assert refused(lam.get_layer_version_by_arn, Arn=arn.replace(":lib:", ":other:"))[1] == 404


def test_layer_version_permissions(story, lam):
    """The policy of a layer version: statements are added and removed one by one, guarded by a revision id."""
    story.given("a layer version without a policy")
    lam.publish_layer_version(LayerName="lib", Content={"ZipFile": zipped()})
    layer = dict(LayerName="lib", VersionNumber=1)
    grant = dict(layer, Action="lambda:GetLayerVersion", Principal="*")
    add, remove = lam.add_layer_version_permission, lam.remove_layer_version_permission
    with story.then("there is no policy to read"):
        assert refused(lam.get_layer_version_policy, **layer) == ("ResourceNotFoundException", 404, NO_POLICY)
    with story.then("another action, a malformed statement id and a missing version are refused"):
        code, _, message = refused(add, **{**grant, "Action": "lambda:Everything"}, StatementId="a")
        assert code == "ValidationException" and "Value 'lambda:Everything' at 'action'" in message
        code, _, message = refused(add, **grant, StatementId="not valid")
        assert code == "ValidationException" and "Value 'not valid' at 'statementId'" in message
        assert refused(add, **{**grant, "VersionNumber": 2}, StatementId="a")[1] == 404
    with story.when("everybody may read the layer") as granted:
        granted.value = first = add(**grant, StatementId="a", RevisionId="ignored-while-there-is-no-policy")
    with story.then("the statement is returned"):
        assert first["ResponseMetadata"]["HTTPStatusCode"] == 201
        assert json.loads(first["Statement"]) == {
            "Sid": "a", "Effect": "Allow", "Principal": "*", "Action": "lambda:GetLayerVersion",
            "Resource": "arn:aws:lambda:ap-southeast-1:123456789012:layer:lib:1"}
    with story.then("the same statement id is a conflict, and an old revision id a failed precondition"):
        code, status, message = refused(add, **grant, StatementId="a")
        assert (code, status) == ("ResourceConflictException", 409)
        assert message.startswith("The statement id (a) provided already exists.")
        code, status, message = refused(add, **grant, StatementId="b", RevisionId="stale")
        assert (code, status) == ("PreconditionFailedException", 412)
        assert message.startswith("The Revision Id provided does not match")
    with story.when("an organization is added, with the current revision id") as org:
        org.value = second = add(**grant, StatementId="org", OrganizationId="o-abc123", RevisionId=first["RevisionId"])
    with story.then("its statement has the organization as condition"):
        assert json.loads(second["Statement"])["Condition"] == {"StringEquals": {"aws:PrincipalOrgID": "o-abc123"}}
    with story.then("the policy has both, under a new revision id"):
        policy = lam.get_layer_version_policy(**layer)
        document = json.loads(policy["Policy"])
        assert policy["RevisionId"] == second["RevisionId"] != first["RevisionId"]
        assert (document["Version"], document["Id"], [s["Sid"] for s in document["Statement"]]) == \
            ("2012-10-17", "default", ["a", "org"])
    with story.then("removing needs the current revision id and a statement that exists"):
        assert refused(remove, **layer, StatementId="a", RevisionId="stale")[:2] == ("PreconditionFailedException", 412)
        assert refused(remove, **layer, StatementId="unknown") == ("ResourceNotFoundException", 404, NO_POLICY)
    with story.when("the first statement is removed") as removed:
        removed.value = remove(**layer, StatementId="a")["ResponseMetadata"]["HTTPStatusCode"]
    with story.then("the other is left"):
        assert removed.value == 204
        assert [s["Sid"] for s in json.loads(lam.get_layer_version_policy(**layer)["Policy"])["Statement"]] == ["org"]
    with story.when("that is removed too"):
        remove(**layer, StatementId="org")
    with story.then("there is no policy any more"):
        assert refused(lam.get_layer_version_policy, **layer) == ("ResourceNotFoundException", 404, NO_POLICY)
        assert refused(remove, **layer, StatementId="org")[1] == 404


def test_list_layers_gives_the_newest_version_that_fits(story, lam):
    """A list for a runtime or an architecture shows the newest version made for it."""
    story.given("a layer a for python3.12, then for python3.13 on arm64, and a layer b for anything")
    lam.publish_layer_version(LayerName="a", Content={"ZipFile": zipped()}, CompatibleRuntimes=["python3.12"],
                              Description="first")
    lam.publish_layer_version(LayerName="a", Content={"ZipFile": zipped()}, CompatibleRuntimes=["python3.13"],
                              CompatibleArchitectures=["arm64"])
    lam.publish_layer_version(LayerName="b", Content={"ZipFile": zipped()})

    def latest(**kw) -> dict:
        return {row["LayerName"]: row["LatestMatchingVersion"]["Version"] for row in lam.list_layers(**kw)["Layers"]}

    with story.then("without a filter both show their newest version"):
        assert latest() == {"a": 2, "b": 1}
    with story.then("python3.12 finds version 1 of a, arm64 version 2, and both together nothing"):
        assert latest(CompatibleRuntime="python3.12") == {"a": 1}
        assert latest(CompatibleArchitecture="arm64") == {"a": 2}
        assert latest(CompatibleRuntime="python3.12", CompatibleArchitecture="arm64") == {}
    with story.then("the row describes the version that fits"):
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


def test_function_code_is_read_from_s3(story, lam):
    """Code can come from a bucket, also a certain version of the object."""
    story.given("a bucket with the code of a function")
    bucket = lam.simulator.engine.s3 = Bucket(zipped("def handler(event, context):\n    return 'from s3'\n"))
    with story.when("the function is created from it"):
        create(lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})
    with story.then("that code runs"):
        assert lam.invoke(FunctionName="fn")["Payload"].read() == b'"from s3"'
    with story.when("it is updated from version v2 of the object"):
        bucket.body = zipped("def handler(event, context):\n    return 'second'\n")
        lam.update_function_code(FunctionName="fn", S3Bucket="code", S3Key="fn.zip", S3ObjectVersion="v2")
    with story.then("the new code runs, and that version was read"):
        assert lam.invoke(FunctionName="fn")["Payload"].read() == b'"second"'
        assert bucket.reads == [{"Bucket": "code", "Key": "fn.zip"}, {"Bucket": "code", "Key": "fn.zip", "VersionId": "v2"}]


def test_code_from_s3_uses_a_boto3_client_when_none_is_given(story, lam, monkeypatch):
    """With aws-s3-simulator running, or moto, the bucket is found without a setting."""
    story.given("a simulator without an S3 client")
    bucket = Bucket(zipped())
    asked = []
    monkeypatch.setattr(boto3, "client", lambda name, **kw: asked.append(name) or bucket)
    with story.when("a function is created from a bucket"):
        create(lam, Code={"S3Bucket": "code", "S3Key": "fn.zip"})
    with story.then("the object was read through boto3.client('s3')"):
        assert asked == ["s3"] and bucket.reads == [{"Bucket": "code", "Key": "fn.zip"}]


def test_code_from_s3_errors(story, lam):
    """What goes wrong while the code is read is Lambda's error, and nothing is created or changed."""
    story.given("a simulator")
    with story.then("bucket and key are both needed"):
        required = "S3 Bucket and Key are required for uploading with S3 parameters."
        assert refused(create, lam=lam, Code={"S3Bucket": "code"}) == ("InvalidParameterValueException", 400, required)
        assert refused(create, lam=lam, Code={"S3Key": "fn.zip"}) == ("InvalidParameterValueException", 400, required)
    source = {"S3Bucket": "code", "S3Key": "fn.zip"}
    with story.when("the object does not exist") as missing:
        lam.simulator.engine.s3 = Bucket(error=botocore.exceptions.ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}}, "GetObject"))
        missing.value = refused(create, lam=lam, Code=source)[2]
    with story.then("the message repeats S3's error"):
        assert missing.value == ("Error occurred while GetObject. S3 Error Code: NoSuchKey. "
                                 "S3 Error Message: The specified key does not exist.")
    with story.when("S3 cannot be reached") as unreachable:
        lam.simulator.engine.s3 = Bucket(error=ConnectionError("no route"))
        unreachable.value = refused(create, lam=lam, Code=source)[2]
    with story.then("the message says InternalError with the reason"):
        assert unreachable.value == "Error occurred while GetObject. S3 Error Code: InternalError. S3 Error Message: no route"
    with story.then("no function was created"):
        assert lam.list_functions()["Functions"] == []
    with story.when("an existing function is updated from there") as update:
        create(lam)
        update.value = refused(lam.update_function_code, FunctionName="fn", **source)[0]
    with story.then("that fails and the function is as it was"):
        assert update.value == "InvalidParameterValueException"
        assert lam.invoke(FunctionName="fn", Payload=b"1")["Payload"].read() == b"1"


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


def test_tempfile_works_in_the_function(story, lam):
    """tempfile gives paths in the local folder behind /tmp, which on Linux is itself under /tmp."""
    story.given("a function that uses temporary files and folders")
    create(lam, TEMPFILES)
    with story.when("it is invoked") as call:
        call.value = lam.invoke(FunctionName="fn")
    with story.then("what it wrote could be read, and is listed in /tmp"):
        assert (call.value.get("FunctionError"), json.loads(call.value["Payload"].read())) == (None, ["kept", True, ["sub"]])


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


def test_environment_starts_again_after_a_timeout(story, lam):
    """After a timeout the next invocation gets a new process with the same /tmp."""
    story.given("a function with a timeout of 1 second that was invoked once")
    create(lam, STATEFUL, Timeout=1)
    assert ask(lam, "go") == (None, [1, 1])
    with story.when("it sleeps too long") as call:
        call.value = ask(lam, "sleep")
    with story.then("the answer is Lambda's timeout error"):
        error, body = call.value
        assert error == "Unhandled" and body["errorType"] == "Sandbox.Timedout"
        assert body["errorMessage"].endswith("Error: Task timed out after 1.00 seconds")
    with story.then("the count in memory starts again, and /tmp goes on"):
        assert ask(lam, "go") == (None, [1, 3]) and ask(lam, "go") == (None, [2, 4])


@pytest.mark.parametrize("event,reason", [("exit", "Runtime exited without providing a reason"),
                                          ("status", "Runtime exited with error: exit status 3"),
                                          ("kill", "Runtime exited with error: signal: killed")])
def test_environment_starts_again_after_its_process_ended(story, lam, event, reason):
    """A handler that ends its process gets Lambda's error, and the next invocation works."""
    story.given("a function that was invoked once")
    create(lam, STATEFUL)
    assert ask(lam, "go") == (None, [1, 1])
    with story.when(f"its process ends ({event})") as call:
        call.value = ask(lam, event)
    with story.then(f"the error says {reason!r}"):
        error, body = call.value
        assert error == "Unhandled" and body["errorType"] == "Runtime.ExitError"
        assert body["errorMessage"].endswith("Error: " + reason)
    with story.then("the next invocation has a new process with the same /tmp"):
        assert ask(lam, "go") == (None, [1, 3])


def test_a_process_that_does_not_answer_is_stopped(story, tmp_path):
    """A child process that hangs does not hang the test."""
    story.given("a process that never answers")
    silent = tmp_path / "silent.py"
    silent.write_text("import time\ntime.sleep(60)\n")
    box = Sandbox()
    try:
        box.start(sys.executable, str(silent), str(tmp_path), "handler.handler", dict(os.environ))
        with story.when("it is called with a limit of 0.3 seconds") as call:
            call.value = box.call({"payload": ""}, 0.3)
        with story.then("there is no answer, and it was stopped"):
            assert call.value == (None, "") and box.proc.returncode == "hung" and box.proc.poll() == "hung"
    finally:
        box.close()
    with story.then("its folders are gone"):
        assert not os.path.exists(box.tmp) and not os.path.exists(box.work) and box.done is None
