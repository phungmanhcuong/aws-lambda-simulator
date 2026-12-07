"""pytest fixtures, registered through the `pytest11` entry point when aws-lambda-simulator is installed.

    def test_handler(lambda_client, lambda_simulator):
        lambda_client.create_function(FunctionName="f", Runtime="python3.12", Handler="app.handler",
                                      Role="arn:aws:iam::123456789012:role/r", Code={"ZipFile": zipped_code})
        lambda_client.invoke(FunctionName="f", Payload=b"{}")

`lambda_simulator` is a started Simulator, stopped after the test. `lambda_client` is a boto3 Lambda client in us-east-1 with
dummy credentials, answered by that simulator. AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_DEFAULT_REGION and AWS_REGION are set to
dummy values for the test (AWS_PROFILE, AWS_DEFAULT_PROFILE, AWS_SESSION_TOKEN, AWS_ENDPOINT_URL removed), so code that
makes its own client does not look for real credentials.
"""
import pytest


@pytest.fixture()
def lambda_simulator(monkeypatch):
    from .hook import Simulator
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"),
                        ("AWS_DEFAULT_REGION", "us-east-1"), ("AWS_REGION", "us-east-1")):   # AWS_REGION wins if set
        monkeypatch.setenv(name, value)
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    with Simulator() as sim:
        yield sim


@pytest.fixture()
def lambda_client(lambda_simulator):
    import boto3
    return boto3.client("lambda", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
