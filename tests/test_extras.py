"""0.4.0 helpers: reset, the pytest fixtures."""
import io
import zipfile

import boto3

from lambda_simulator import Simulator


def zipped(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("app.py", text)
    return buf.getvalue()


def test_reset_drops_functions_and_calls():
    with Simulator() as sim:
        lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="t", aws_secret_access_key="t")
        lam.create_function(FunctionName="f", Runtime="python3.12", Handler="app.handler",
                            Role="arn:aws:iam::123456789012:role/r", Code={"ZipFile": zipped("def handler(e, c):\n    return 1\n")})
        sim.reset()
        assert sim.calls == [] and lam.list_functions()["Functions"] == []


def test_fixtures(lambda_client, lambda_simulator):
    lambda_client.create_function(FunctionName="f", Runtime="python3.12", Handler="app.handler",
                                  Role="arn:aws:iam::123456789012:role/r",
                                  Code={"ZipFile": zipped("def handler(e, c):\n    return 2\n")})
    assert lambda_client.invoke(FunctionName="f")["Payload"].read() == b"2"
    assert lambda_simulator.calls[0][0] == "CreateFunction"
