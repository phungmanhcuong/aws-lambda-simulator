# Recipes

Each block runs in the test suite.

```python
import io
import json
import zipfile

import boto3
from lambda_simulator import Simulator

ROLE = "arn:aws:iam::123456789012:role/any"

def zipped(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()

def client():
    return boto3.client("lambda", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
```

## A version, an alias, and a rollback

```python
with Simulator():
    lam = client()
    lam.create_function(FunctionName="api", Runtime="python3.12", Role=ROLE, Handler="app.handler",
                        Code={"ZipFile": zipped({"app.py": "def handler(e, c):\n    return 1\n"})})
    v1 = lam.publish_version(FunctionName="api")["Version"]
    lam.update_function_code(FunctionName="api", ZipFile=zipped({"app.py": "def handler(e, c):\n    return 2\n"}))
    v2 = lam.publish_version(FunctionName="api")["Version"]
    lam.create_alias(FunctionName="api", Name="live", FunctionVersion=v2)
    assert json.loads(lam.invoke(FunctionName="api:live")["Payload"].read()) == 2
    lam.update_alias(FunctionName="api", Name="live", FunctionVersion=v1)            # roll back
    assert json.loads(lam.invoke(FunctionName="api:live")["Payload"].read()) == 1
```

## A layer shared by functions

```python
with Simulator():
    lam = client()
    layer = lam.publish_layer_version(LayerName="shared", CompatibleRuntimes=["python3.12"],
                                      Content={"ZipFile": zipped({"python/rates.py": "VAT = 0.2\n"})})
    lam.create_function(FunctionName="tax", Runtime="python3.12", Role=ROLE, Handler="app.handler",
                        Layers=[layer["LayerVersionArn"]],
                        Code={"ZipFile": zipped({"app.py": "import rates\ndef handler(e, c):\n    return e['net'] * (1 + rates.VAT)\n"})})
    assert json.loads(lam.invoke(FunctionName="tax", Payload=b'{"net": 10}')["Payload"].read()) == 12.0
    assert lam.get_layer_version_by_arn(Arn=layer["LayerVersionArn"])["Version"] == 1
```

## An asynchronous invocation and its destination

```python
with Simulator() as sim:
    lam = client()
    lam.create_function(FunctionName="job", Runtime="python3.12", Role=ROLE, Handler="app.handler",
                        Code={"ZipFile": zipped({"app.py": "def handler(e, c):\n    return {'done': e['id']}\n"})})
    got = []
    sim.add_destination("arn:aws:sqs:us-east-1:123456789012:done", got.append)
    lam.put_function_event_invoke_config(FunctionName="job", DestinationConfig={
        "OnSuccess": {"Destination": "arn:aws:sqs:us-east-1:123456789012:done"}})
    assert lam.invoke(FunctionName="job", InvocationType="Event", Payload=b'{"id": 7}')["StatusCode"] == 202
    assert got and got[0]["responsePayload"] == {"done": 7}
```

## A handler that times out

```python
with Simulator():
    lam = client()
    lam.create_function(FunctionName="slow", Runtime="python3.12", Role=ROLE, Handler="app.handler", Timeout=1,
                        Code={"ZipFile": zipped({"app.py": "import time\ndef handler(e, c):\n    time.sleep(3)\n"})})
    out = lam.invoke(FunctionName="slow")
    assert out["FunctionError"] == "Unhandled" and "Sandbox.Timedout" in out["Payload"].read().decode()
```
