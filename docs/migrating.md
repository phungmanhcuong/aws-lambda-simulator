# Migrating from moto, LocalStack or SAM local

| Before | aws-lambda-simulator |
|---|---|
| moto's `mock_aws` with Docker running the handler | `with Simulator():` runs the handler in a local Python process, no Docker |
| LocalStack (`endpoint_url`), a container per invocation | nothing to start; drop `endpoint_url` |
| `sam local invoke` | `client.invoke(...)` inside a `Simulator` in your test |
| asserting on CloudWatch logs | `LogType="Tail"` returns the log tail, as on Lambda |

The handler runs on the Python of its runtime when installed (python3.11 to 3.14), with the function's environment
variables, a Lambda-shaped context, the time limit and the layers on the import path. AWS calls made inside the
handler are not intercepted: they go wherever boto3 in that process sends them ([FAQ](faq.md)).
