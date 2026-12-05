"""aws-lambda-simulator: AWS Lambda for boto3 on your machine. Functions, versions and aliases are kept in memory
with the responses and errors real Lambda gives; Invoke runs your Python handler in a child process.

    import boto3
    from lambda_simulator import Simulator

    with Simulator():
        lam = boto3.client("lambda", region_name="us-east-1")
        lam.create_function(FunctionName="hello", Runtime="python3.12", Role="arn:aws:iam::123456789012:role/r",
                            Handler="handler.handler", Code={"ZipFile": zip_bytes})
        print(lam.invoke(FunctionName="hello", Payload=b"{}")["Payload"].read())
"""
from .engine import Engine, LambdaError, NotSimulated
from .hook import Simulator

__version__ = "0.1.0"
__all__ = ["Simulator", "Engine", "LambdaError", "NotSimulated"]
