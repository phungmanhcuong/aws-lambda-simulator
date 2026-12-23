<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="aws-lambda-simulator" src="docs/assets/logo-light.svg" width="400">
  </picture>
</p>

<p align="center"><em>AWS Lambda on your machine for boto3: your Python handlers run locally, with the responses and errors of real Lambda, checked against recordings of the real service.</em></p>

<p align="center">
  <a href="https://github.com/phungmanhcuong/aws-lambda-simulator/actions/workflows/tests.yml"><img src="https://github.com/phungmanhcuong/aws-lambda-simulator/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3.10%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.10 | 3.13 | 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
</p>

---

aws-lambda-simulator answers the boto3 Lambda calls your code already makes. Functions, versions and aliases are
kept in memory; `Invoke` unpacks the zip you uploaded and runs the Python handler in a child process, with the event,
the context object, the environment variables and the timeout of the function. No Docker, no server, no network.
What it returns was not written from the documentation: each response field, error code, message and error payload
was copied from what real AWS Lambda returned for the same calls, and those recordings are the test suite.

## Highlights

| | |
|---|---|
| 🐍 **Python 3.11, 3.12 and 3.13** | Each function runs as its `Runtime` says, recorded on real Lambda with each runtime ([runtimes](docs/versions.md)) |
| ⚡ **boto3 unchanged** | `create_function`, `invoke`, versions, aliases, configuration updates, modeled exceptions |
| 🎯 **Recorded from real Lambda** | Scenarios run on real AWS Lambda, kept as fixtures; the tests replay every one |
| 🐍 **Your handler really runs** | In a child process: return values, exceptions with Lambda's `errorType` and `stackTrace`, timeouts, log tail |
| 🏷️ **Versions and aliases** | `$LATEST`, published versions, aliases, qualified names and ARNs, `ExecutedVersion` |
| 🔗 **Works with the other simulators** | Queues and table streams invoke functions, and boto3 inside a handler reaches the simulated S3, SQS, DynamoDB ([a whole pipeline](docs/recipes.md#a-pipeline-upload-queue-function-table)) |
| 🚫 **No silent guesses** | Other runtimes, container images and options without an effect here raise `NotSimulated` with their name |

## Installation

```bash
pip install "aws-lambda-simulator @ git+https://github.com/phungmanhcuong/aws-lambda-simulator@v0.6.0"
```

Python 3.10+. The only dependency is `boto3`.

## A 30-second example

<!-- file: examples/quickstart.py -->
```python
import io
import json
import zipfile

import boto3

from lambda_simulator import Simulator

SOURCE = '''
def handler(event, context):
    if event["qty"] <= 0:
        raise ValueError("qty must be positive")
    return {"total": event["qty"] * event["price"], "by": context.function_name + ":" + context.function_version}
'''
package = io.BytesIO()
with zipfile.ZipFile(package, "w") as z:
    z.writestr("orders.py", SOURCE)

with Simulator():                                  # every boto3 Lambda client in the process now runs locally
    lam = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    lam.create_function(FunctionName="price", Runtime="python3.12", Handler="orders.handler",
                        Role="arn:aws:iam::123456789012:role/lambda-basic", Code={"ZipFile": package.getvalue()})
    version = lam.publish_version(FunctionName="price")["Version"]
    lam.create_alias(FunctionName="price", Name="live", FunctionVersion=version)

    ok = lam.invoke(FunctionName="price:live", Payload=json.dumps({"qty": 3, "price": 4}))
    print(ok["StatusCode"], ok["ExecutedVersion"], json.loads(ok["Payload"].read()))

    bad = lam.invoke(FunctionName="price", Payload=json.dumps({"qty": 0, "price": 4}))
    error = json.loads(bad["Payload"].read())
    print(bad["StatusCode"], bad["FunctionError"], error["errorType"], "-", error["errorMessage"])
    print(error["stackTrace"][0].strip().splitlines()[0])
    try:
        lam.invoke(FunctionName="price:beta", Payload=b"{}")
    except lam.exceptions.ResourceNotFoundException as e:
        print(e.response["Error"]["Message"])
```

<!-- output: examples/quickstart.py -->
```text
200 1 {'total': 12, 'by': 'price:1'}
200 Unhandled ValueError - qty must be positive
File "/var/task/orders.py", line 4, in handler
Function not found: arn:aws:lambda:us-east-1:123456789012:function:price:beta
```

In pytest:

```python
import boto3, pytest
from lambda_simulator import Simulator

@pytest.fixture()
def lam():
    with Simulator():
        yield boto3.client("lambda", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
```

## How it works

```mermaid
flowchart LR
    C["your code"] -->|"boto3 call"| B["botocore<br/>validates and serializes"]
    B -->|"before-call event"| H{{"simulator hook"}}
    H --> E[("engine<br/>functions · versions · aliases")]
    E --> P["child process<br/>your handler"]
    E -->|"status + parsed response"| B
    B -->|"response or modeled exception"| C
    R[("recordings of real Lambda<br/>tests/fixtures/real")] -. "replayed by the tests" .-> E
```

botocore still validates parameters and raises modeled exceptions; the simulator only supplies what Lambda would
have answered. Details: [how it works](docs/how-it-works.md).

## How close is it to real Lambda?

The same scenarios, run on real Lambda and on each emulator ([method and every number](docs/comparison.md)):

<!-- scores -->
Held-out scenarios (39 scenarios, 230 calls; the engine was frozen before they were written and not changed after):

| | aws-lambda-simulator |
|---|---|
| Scenarios that agree with real Lambda | 31 of 39 |
| Calls with the same outcome (success, or the same error) | 100.0% |
| Calls with the same response fields and values | 94.8% |
<!-- /scores -->

> [!NOTE]
> The held-out numbers are the ones to expect on calls nobody has recorded yet. The numbers on the scenarios the
> engine was developed and corrected on, and every difference, are in the [comparison](docs/comparison.md). moto was
> run without Docker, so it could not execute the handlers; handlers here run in your own Python, not in Lambda's
> runtime ([limits](docs/limits.md)).

## Documentation

| Guide | What is in it |
|---|---|
| [Getting started](docs/getting-started.md) | Install, pytest fixture, packaging a handler, what the handler sees |
| [Recipes](docs/recipes.md) | Versions and aliases, layers, asynchronous invocation with a destination, timeouts |
| [Migrating](docs/migrating.md) | From moto, LocalStack or SAM local |
| [FAQ](docs/faq.md) | AWS calls inside handlers, other runtimes, which Python runs, aioboto3 |
| [Reference](docs/reference.md) | The operations simulated, and `Simulator` |
| [How it works](docs/how-it-works.md) | The botocore hook, the engine, how recordings become tests |
| [Comparison](docs/comparison.md) | Agreement with real Lambda, next to moto |
| [Real Lambda findings](docs/real-lambda-findings.md) | Behaviours of real Lambda that surprised the first version of the engine |
| [Limits](docs/limits.md) | What is not simulated |
| [Stories](docs/stories.md) | Tests as Given / When / Then: what the simulator is checked to do |

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the setup, the tests and how a new
behaviour gets recorded. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[Apache-2.0](LICENSE). Not affiliated with Amazon Web Services. "AWS Lambda" is a trademark of Amazon.com, Inc. or its
affiliates; see [NOTICE](NOTICE).
