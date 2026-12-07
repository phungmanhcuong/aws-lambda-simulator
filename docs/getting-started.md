# Getting started

The pytest block on this page runs in the test suite (`tests/test_docs.py`).

## 1. Install

```bash
pip install "aws-lambda-simulator @ git+https://github.com/phungmanhcuong/aws-lambda-simulator"
```

## 2. Turn it on around your code

```python
import io, zipfile
import boto3
from lambda_simulator import Simulator

package = io.BytesIO()
with zipfile.ZipFile(package, "w") as z:
    z.write("src/handler.py", "handler.py")          # the files of your function

with Simulator():
    lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    lam.create_function(FunctionName="hello", Runtime="python3.12", Handler="handler.handler",
                        Role="arn:aws:iam::123456789012:role/any", Code={"ZipFile": package.getvalue()})
    print(lam.invoke(FunctionName="hello", Payload=b'{"name": "Ann"}')["Payload"].read())
```

Inside the block every boto3 and botocore Lambda client in the process is answered locally, including clients
created before the block. Outside it, clients talk to AWS again. A function is usable at once: `CreateFunction`
answers `Pending` as real Lambda does, and the next call already finds it `Active`, so waiters return immediately.

## 3. pytest

Installing the package registers two fixtures: `lambda_simulator` (a started `Simulator`; dummy AWS credentials and
region us-east-1 in the environment for the test) and `lambda_client`.

```python
import io
import json
import zipfile


def build_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("orders.py", "def handler(event, context):\n"
                                "    if event['qty'] <= 0:\n        raise ValueError('qty must be positive')\n"
                                "    return {'total': event['qty'] * 7}\n")
    return buf.getvalue()


def price(client, qty):
    """The code under test: None when the function fails."""
    out = client.invoke(FunctionName="price", Payload=json.dumps({"qty": qty}).encode())
    return None if "FunctionError" in out else json.loads(out["Payload"].read())["total"]


def test_caller_handles_a_function_error(lambda_client):
    lambda_client.create_function(FunctionName="price", Runtime="python3.12", Handler="orders.handler",
                                  Role="arn:aws:iam::123456789012:role/any", Code={"ZipFile": build_zip()})
    assert price(lambda_client, 3) == 21
    assert price(lambda_client, 0) is None
```

Each `Simulator()` starts empty, so tests do not see each other's functions; `sim.reset()` starts over within a test.

## 4. What the handler sees

| | |
|---|---|
| The event | the JSON of `Payload`; `{}` when there is none |
| The context | `function_name`, `function_version`, `invoked_function_arn`, `memory_limit_in_mb`, `aws_request_id`, `log_group_name`, `log_stream_name`, `get_remaining_time_in_millis()` |
| The environment | the function's variables, `AWS_REGION`, `AWS_LAMBDA_FUNCTION_NAME`, `AWS_LAMBDA_FUNCTION_VERSION`, `AWS_LAMBDA_FUNCTION_MEMORY_SIZE`, `_HANDLER`; AWS credentials of your shell are removed |
| The interpreter | the Python of the function's `Runtime` when it is installed (python3.11 to 3.14: found on the path, in pyenv or uv), otherwise the Python of your tests; the packages of the interpreter that runs it can be imported |
| The time limit | the function's `Timeout`; a handler that runs longer is stopped and the response is Lambda's `Sandbox.Timedout` error |

Each invocation is a new process: nothing is kept between invocations.

## 5. Inspection

```python
with Simulator() as sim:
    ...
    sim.calls                          # [(operation name, parameters), ...] in order
    sim.engine.invocations             # every invocation, also InvocationType="Event": payload, error, log
```

`InvocationType="Event"` runs the handler before the call returns, so its effect can be asserted right after.

## Next

- The operations and options: [reference](reference.md).
- How close it is to real Lambda: [comparison](comparison.md).
- What is not simulated: [limits](limits.md).
