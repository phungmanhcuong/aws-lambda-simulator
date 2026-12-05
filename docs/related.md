# Related projects

Read through the GitHub API on 2026-12-05 before version 0.2.0: what each project is, and what this one took from
its issue tracker. Ideas only; no code was copied.

| Project | Licence | What it is | Fit for a Python unit test |
|---|---|---|---|
| [getmoto/moto](https://github.com/getmoto/moto) | Apache-2.0 | Mocks of many AWS services for boto3, Lambda among them | In process for the API; running a function needs Docker, see the [comparison](comparison.md) |
| [aws/aws-lambda-runtime-interface-emulator](https://github.com/aws/aws-lambda-runtime-interface-emulator) | Apache-2.0 | Amazon's runtime emulator: runs one function image behind an HTTP endpoint | Runs a handler as Lambda would; no management API (versions, aliases, configuration) |
| [aws/aws-sam-cli](https://github.com/aws/aws-sam-cli) | Apache-2.0 | `sam local invoke` and `sam local start-api` over the emulator above | Docker and a SAM template |
| [localstack/localstack](https://github.com/localstack/localstack) | Apache-2.0 (community image) | A local AWS in a container, Lambda among its services | Docker, and Docker inside it for functions |
| [lambci/docker-lambda](https://github.com/lambci/docker-lambda) | MIT | Images of the Lambda environment | Archived; moto #5886 and #8236 record its end |

When Docker can run where the tests run, the runtime emulator gives the closest handler environment. This package is
for the case where nothing may be installed or started: the Lambda API and a Python handler run in a subprocess of the
test, with a list of what it does not cover.

## What the issue trackers showed

The issues users discussed most name what an emulator gets wrong first. Each was checked here against real Lambda:

| Issue (comments) | Here in 0.2.0 |
|---|---|
| moto #8236, #5886, #5636: running a function needs Docker and images that went away | no Docker: a Python subprocess per execution environment |
| moto #4638: environment variables that identify the Lambda environment (31) | `AWS_LAMBDA_FUNCTION_NAME`, `_VERSION`, `_MEMORY_SIZE`, the log group and stream, `AWS_EXECUTION_ENV`, `LAMBDA_TASK_ROOT`, `_HANDLER` and the others real Lambda sets, as recorded |
| moto #3779: layers to provide dependencies (12) | layer versions with their content under `/opt`, `/opt/python` on the import path (new in 0.2.0) |
| moto #1142, #1249: `add_permission` and `get_function_policy` | permissions and the resource policy, recorded (new in 0.2.0) |
| moto #4266: DynamoDB stream to Lambda not working (14) | event source mappings: create, read, delete and their states; delivery from the SQS simulator is a stated limit |
| runtime emulator #128: "Unable to unmarshal" on a simple test | payloads checked first, with the JSON parser messages of real Lambda; text after the first value is `Runtime.UnmarshalError` |
| runtime emulator #74: custom client context | `ClientContext` reaches `context.client_context` as on Lambda |

## Taken for 0.2.0

From the list above and a Gemini research round, each recorded on real Lambda before it was written: execution
environments that keep module state and `/tmp` between invocations, async invocation with retries and destinations,
event invoke configuration, function URLs, permissions, layers, `InvokeWithResponseStream`, and provisioned
concurrency settings.
