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

## A pipeline: upload, queue, function, table

A file arrives in S3, S3 tells a queue, the queue invokes a function, and the function writes to a table. All of it runs in the
test, with the simulators of
[S3](https://github.com/phungmanhcuong/aws-s3-simulator), [SQS](https://github.com/phungmanhcuong/aws-sqs-simulator) and
[DynamoDB](https://github.com/phungmanhcuong/aws-dynamodb-simulator).

```python
import dynamodb_simulator
import s3_simulator
import sqs_simulator

COUNT_WORDS = """
import json
import boto3
from urllib.parse import unquote_plus

s3 = boto3.client("s3")
table = boto3.resource("dynamodb").Table("files")

def handler(event, context):
    for message in event["Records"]:
        for record in json.loads(message["body"]).get("Records", []):       # S3's test message has none
            key = unquote_plus(record["s3"]["object"]["key"])
            text = s3.get_object(Bucket=record["s3"]["bucket"]["name"], Key=key)["Body"].read().decode()
            table.put_item(Item={"key": key, "words": len(text.split())})
"""
QUEUE = "arn:aws:sqs:us-east-1:123456789012:uploads"

def aws(service):
    return boto3.client(service, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")

with sqs_simulator.Simulator() as queues, dynamodb_simulator.Simulator() as tables, \
        s3_simulator.Simulator(sqs=queues), Simulator(sqs=queues, handler_services=["s3", "dynamodb"]) as sim:
    aws("sqs").create_queue(QueueName="uploads")
    aws("dynamodb").create_table(TableName="files", BillingMode="PAY_PER_REQUEST",
                                 AttributeDefinitions=[{"AttributeName": "key", "AttributeType": "S"}],
                                 KeySchema=[{"AttributeName": "key", "KeyType": "HASH"}])
    aws("s3").create_bucket(Bucket="docs")
    aws("s3").put_bucket_notification_configuration(Bucket="docs", NotificationConfiguration={
        "QueueConfigurations": [{"QueueArn": QUEUE, "Events": ["s3:ObjectCreated:*"]}]})
    client().create_function(FunctionName="count", Runtime="python3.12", Role=ROLE, Handler="app.handler",
                             Code={"ZipFile": zipped({"app.py": COUNT_WORDS})})
    client().create_event_source_mapping(FunctionName="count", EventSourceArn=QUEUE)

    aws("s3").put_object(Bucket="docs", Key="my notes.txt", Body=b"one two three")
    sim.poll()                                                               # the queue invokes the function
    assert tables.items("files") == [{"key": "my notes.txt", "words": 3}]
```

`sim.poll()` says when the queue is read, so the test runs the same way every time. When the function fails, the message stays in
the queue: `queues.clock.advance(31)` ends its visibility timeout, and the next `poll()` delivers it again.
