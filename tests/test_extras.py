"""The helpers for tests: reset and the pytest fixtures.

Written as stories (mockkit): Given / When / Then."""
import io
import zipfile

import boto3
from mockkit.story import feature

from lambda_simulator import Simulator

pytestmark = feature("Fixtures and reset")


def add(lam, source: str):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("app.py", source)
    lam.create_function(FunctionName="f", Runtime="python3.12", Handler="app.handler", Role="arn:aws:iam::123456789012:role/r",
                        Code={"ZipFile": buf.getvalue()})


def test_reset_drops_functions_and_calls(story):
    """reset() empties the simulator between two parts of a test."""
    with Simulator() as sim:
        story.given("a simulator with a function")
        lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="t", aws_secret_access_key="t")
        add(lam, "def handler(e, c):\n    return 1\n")
        with story.when("it is reset"):
            sim.reset()
        with story.then("neither calls nor functions are left"):
            assert sim.calls == [] and lam.list_functions()["Functions"] == []


def test_fixtures(story, lambda_client, lambda_simulator):
    """The fixtures lambda_client and lambda_simulator belong together."""
    story.given("a function created through lambda_client")
    add(lambda_client, "def handler(e, c):\n    return 2\n")
    with story.when("it is invoked") as call:
        call.value = lambda_client.invoke(FunctionName="f")["Payload"].read()
    with story.then("it answers, and lambda_simulator has seen the calls"):
        assert call.value == b"2" and lambda_simulator.calls[0][0] == "CreateFunction"


def test_lambda_client_has_the_dummy_credentials_of_the_environment(story, monkeypatch, request):
    """A test never uses the credentials of the developer's shell."""
    story.given("a shell with credentials")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "of-the-shell")
    with story.when("a test asks for lambda_client") as asked:
        asked.value = request.getfixturevalue("lambda_client")._get_credentials()
    with story.then("the client has dummy ones"):
        assert (asked.value.access_key, asked.value.secret_key, asked.value.token) == ("testing", "testing", None)
